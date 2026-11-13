#!/usr/bin/env python3
"""Conservative worktree discovery and task-bound cleanup."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from awo_identity import audit_identity_matches

SCRIPT = Path(__file__).resolve().parent


def run(argv, ok=(0,)):
    p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}, timeout=15)
    if p.returncode not in ok:
        raise RuntimeError('command failed: ' + ' '.join(argv[:3]))
    return p.stdout.decode('utf-8', 'surrogateescape').rstrip('\n')


def git(path, *args, ok=(0,)):
    return run(['git', '-C', str(path), *args], ok)


def config(project, field, default=None):
    try:
        return run([str(SCRIPT / 'project-value.sh'), project, field])
    except RuntimeError:
        if default is None:
            raise
        return default


def category(name):
    parts = set(Path(name.lower()).parts)
    if parts & {'runtime', '.runtime', 'logs', 'log', 'sessions', '.sessions', '.orca'} or name.lower().endswith(('.log', '.pid', '.sqlite', '.sqlite3', '.db', '.jsonl')):
        return 'runtime'
    if parts & {'artifacts', 'artifact', 'outputs', 'archive', 'archives', 'reports', 'exports', 'backups'} or name.lower().endswith(('.png', '.jpg', '.jpeg', '.webp', '.gif', '.svg', '.pdf', '.zip', '.tar', '.gz', '.mp4', '.mp3', '.wav', '.docx', '.xlsx', '.pptx')):
        return 'artifacts'
    if parts & {'tmp', 'temp', 'scratch', '.scratch', '.cache', 'cache'}:
        return 'scratch'
    return 'source'


def records(path):
    result = []
    # -z avoids Git's quoting and newline ambiguities in filenames.
    for block in git(path, 'worktree', 'list', '--porcelain', '-z').split('\0\0'):
        row = {}
        for line in block.split('\0'):
            key, _, value = line.partition(' ')
            row[key] = value
        if 'worktree' in row:
            row['worktree'] = str(Path(row['worktree']).resolve())
            result.append(row)
    return result


def save(state_path, state):
    state_path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=state_path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(state, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, state_path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def inspect(path, base, record, primary, meta, now, thresholds, local_completed=False, reviewed_completed=False):
    row = {'path': path, 'branch': record.get('branch', ''), 'classification': 'BLOCKED', 'reasons': [], 'metadata': meta}
    try:
        if path == primary:
            row['reasons'] = ['primary checkout']
            return row
        if 'locked' in record or 'prunable' in record or not Path(path).is_dir():
            row['reasons'] = ['locked, missing, or prunable worktree']
            return row
        head = git(path, 'rev-parse', 'HEAD')
        git_identity = Path(git(path, 'rev-parse', '--absolute-git-dir')).stat()
        link_stat = (Path(path) / '.git').stat()
        identity = [git_identity.st_dev, git_identity.st_ino, getattr(git_identity, 'st_birthtime', 0), link_stat.st_ino, link_stat.st_mtime_ns, link_stat.st_ctime_ns]
        if not audit_identity_matches(meta.get('gitdir_identity'), identity):
            meta.update(first_seen_at=now, last_activity_at=now, gitdir_identity=identity)
        status = git(path, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignored=matching')
        gitdir = Path(git(path, 'rev-parse', '--absolute-git-dir'))
        in_progress = any((gitdir / n).exists() for n in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply', 'BISECT_LOG'))
        tracked = git(path, 'ls-files', '-z').split('\0')
        flags = git(path, 'ls-files', '-v', '-z').split('\0')
        hidden = any(item and (item[0].islower() or item[0] == 'S') for item in flags)
        kinds = {k: sum(category(n) == k for n in tracked if n) for k in ('runtime', 'artifacts', 'scratch', 'source')}
        topology = int(git(path, 'rev-list', '--count', base + '..HEAD'))
        cherry = git(path, 'cherry', base, 'HEAD').splitlines()
        patch_unique = sum(x.startswith('+') for x in cherry)
        equivalent = sum(x.startswith('-') for x in cherry)
        diff = git(path, 'diff', '--no-ext-diff', '--no-textconv', '--name-only', '-z', base, 'HEAD')
        tree_count = len([n for n in diff.split('\0') if n])
        ancestor = subprocess.run(['git', '-C', path, 'merge-base', '--is-ancestor', head, base], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15).returncode == 0
        upstream = git(path, 'rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{upstream}', ok=(0, 128))
        unpushed = int(git(path, 'rev-list', '--count', upstream + '..HEAD')) if upstream else None
        fingerprint = hashlib.sha256((head + '\0' + status).encode('utf-8', 'surrogateescape')).hexdigest()
        activity = float(meta.get('last_activity_at', now))
        evidence = max((f.stat().st_mtime for f in (gitdir / 'HEAD', gitdir / 'index', gitdir / 'logs' / 'HEAD') if f.exists()), default=0)
        activity = max(activity, evidence)
        if meta.get('fingerprint') != fingerprint:
            activity = now
        meta.update(last_activity_at=activity, last_seen_at=now, fingerprint=fingerprint, branch=row['branch'], base_ref=base)
        age = max(0, now - float(meta['first_seen_at'])) / 3600
        idle = max(0, now - activity) / 3600
        row.update(head=head, topology_unique=topology, patch_unique=patch_unique, patch_equivalent=equivalent, tree_diff_files=tree_count, head_contained=ancestor, unpushed=unpushed, tracked_categories=kinds, age_hours=age, idle_hours=idle)
        reasons = row['reasons']
        # In the explicitly selected local-main completion path, commits already
        # contained in main are preserved there even when not pushed upstream.
        unpushed_unique = unpushed is not None and unpushed > 0 and not (local_completed and ancestor)
        if hidden or status or in_progress or unpushed_unique:
            reasons.append('hidden index flags, dirty/ignored/untracked data, in-progress Git operation, or unpushed commits')
        # On the reviewed local-main completion path, an identical committed
        # tree is already preserved by main. Untracked/ignored/dirty data were
        # rejected above; do not misclassify main's own assets as local output.
        elif (kinds['runtime'] or kinds['artifacts'] or kinds['scratch']) and not (local_completed and ancestor and tree_count == 0):
            row['classification'] = 'ARCHIVE' if kinds['artifacts'] and not kinds['runtime'] else 'REVIEW'
            reasons.append('tracked runtime/artifacts/scratch require manual preservation review')
        elif not (local_completed and reviewed_completed) and (age < thresholds[0] or idle < thresholds[0]):
            row['classification'] = 'ACTIVE'
        elif not (local_completed and reviewed_completed) and (age < thresholds[1] or idle < thresholds[1]):
            row['classification'] = 'ACTIVE_IDLE'
        elif patch_unique == 0 and tree_count == 0 and ancestor:
            row['classification'] = 'SAFE_CLEANUP'
        elif patch_unique == 0 and tree_count == 0:
            row['classification'] = 'SYNCED'
            reasons.append('equivalent content, but HEAD is not contained in base; manual review')
        elif idle >= thresholds[2]:
            row['classification'] = 'STALE'
        elif patch_unique or tree_count:
            row['classification'] = 'MERGE'
        else:
            row['classification'] = 'REVIEW'
        if not upstream and not ancestor:
            row['classification'] = 'BLOCKED'
            reasons.append('no upstream and HEAD is not contained in base')
    except (RuntimeError, ValueError, OSError, KeyError, subprocess.SubprocessError):
        row['classification'] = 'BLOCKED'
        row['reasons'] = ['inspection failed; no cleanup permitted']
    return row


def remove_checked(repo, base, row, primary, meta, thresholds, *, local_completed=False, reviewed_completed=False, guard=None):
    """Shared non-force removal path; every caller must pass fresh audit gates."""
    if local_completed and not reviewed_completed:
        raise RuntimeError('completed-worktree cleanup requires caller-confirmed independent review')
    path = row['path']
    current = {r['worktree']: r for r in records(repo)}
    fresh = inspect(path, base, current.get(path, {'prunable': ''}), primary,
                    meta, time.time(), thresholds, local_completed=local_completed,
                    reviewed_completed=reviewed_completed)
    if fresh['classification'] != 'SAFE_CLEANUP' or fresh.get('head') != row.get('head'):
        raise RuntimeError('revalidation refused cleanup')
    if guard:
        guard()
    git(repo, 'worktree', 'remove', '--', path)
    if Path(path).exists() or any(r['worktree'] == path for r in records(repo)):
        raise RuntimeError('removal outcome unverified')


def cleanup_completed(project, repo, primary, selected, *, reviewed=False, processes_checked=False):
    """Apply selected cleanup through the task's locked completion safeguards."""
    if reviewed is not True or processes_checked is not True:
        raise RuntimeError('caller review and process checks are required')
    from awo_completion import finish, removed_confirmed
    from awo_request import load_tasks, task_lock
    from awo_state import folder, project_lock

    file = folder(repo) / 'tasks.json'
    with project_lock(repo), task_lock(file):
        tasks = load_tasks(file)
        for row in selected:
            if row['path'] == primary:
                continue
            matches = [t for t in tasks if t.get('path') == row['path']]
            if (len(matches) != 1 or matches[0].get('project') != project
                    or matches[0].get('state') != '완료'
                    or matches[0].get('finish', {}).get('result', {}).get('state') != 'complete'
                    or matches[0].get('finish', {}).get('validation', {}).get('state') != 'passed'):
                row['git_classification'] = row['classification']
                row['classification'] = 'BLOCKED'
                row['reasons'].append('unique completed task and executed validation required')
                row['cleanup_failed'] = True
                continue
            task = matches[0]
            finish_args = argparse.Namespace(project=project, id=task['id'], action='finish', apply=True,
                validate=[], validation=None, timeout=300, file=[], message=None, owner_session=None,
                ownership_checked=False, close=False, cleanup=True, reviewed_cleanup=True,
                next=None, input_checked=False, processes_checked=True, reconcile_commit=False)
            try:
                finish(finish_args, repo, file, tasks, task)
                if removed_confirmed(repo, task):
                    row['configured_base_classification'] = row['classification']
                    row['configured_base_reasons'] = row['reasons']
                    row['classification'] = 'SAFE_CLEANUP'
                    row['reasons'] = ['completed task and local main safety checks passed']
                    row['removal_base'] = 'refs/heads/main'
                    row['removed'] = True
                else:
                    row['git_classification'] = row['classification']
                    row['classification'] = 'BLOCKED'
                    row['reasons'].append('task completion safety checks refused removal')
                    row['cleanup_failed'] = True
            except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError):
                row['git_classification'] = row['classification']
                row['classification'] = 'BLOCKED'
                row['reasons'].append('task completion verification failed; preserve and inspect')
                row['cleanup_failed'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['audit', 'watch', 'cleanup'])
    parser.add_argument('project')
    parser.add_argument('--json', action='store_true')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--worktree')
    group.add_argument('--all-safe', action='store_true')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--reviewed-cleanup', action='store_true', help='caller confirms independent review for every selected completed task')
    parser.add_argument('--processes-checked', action='store_true', help='caller has checked relevant processes; live checks still required')
    parser.add_argument('--sessions', action='store_true')
    parser.add_argument('--notify', action='store_true')
    args = parser.parse_args()
    if (args.sessions or args.notify) and args.command != 'watch':
        parser.error('--sessions and --notify are watch options')
    if args.apply and (args.command != 'cleanup' or not (args.worktree or args.all_safe)):
        parser.error('--apply requires cleanup and explicit --worktree PATH or --all-safe')
    if (args.reviewed_cleanup or args.processes_checked) and args.command != 'cleanup':
        parser.error('--reviewed-cleanup and --processes-checked are cleanup options')
    if args.apply and not (args.reviewed_cleanup and args.processes_checked):
        parser.error('cleanup --apply requires --reviewed-cleanup and --processes-checked')
    path = str(Path(config(args.project, 'path')).expanduser().resolve())
    configured_base = config(args.project, 'base_ref', 'origin/main')
    # Completion cleanup is evaluated against the local integration branch.
    # Audit/watch retain the configured base and its existing semantics.
    base = 'refs/heads/main' if args.command == 'cleanup' else configured_base
    thresholds = tuple(float(config(args.project, k, str(v))) for k, v in [('active_hours', 24), ('recent_hours', 72), ('stale_hours', 168)])
    limit = int(config(args.project, 'max_worktrees', '3'))
    if limit < 1 or not all(math.isfinite(v) for v in thresholds):
        raise RuntimeError('invalid thresholds or max_worktrees')
    if not (24 <= thresholds[0] <= thresholds[1] and 72 <= thresholds[1] <= thresholds[2]):
        raise RuntimeError('thresholds must be ordered and preserve minimum 24h/72h protection')
    if args.apply:
        local_ref = base if base.startswith('refs/heads/') else 'refs/heads/' + base
        is_local_branch = subprocess.run(['git', '-C', path, 'show-ref', '--verify', '--quiet', local_ref],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15).returncode == 0
        if base.startswith(('origin/', 'refs/remotes/')) or not is_local_branch:
            git(path, 'fetch', '--prune', 'origin')
    git(path, 'rev-parse', '--verify', base + '^{commit}')
    worktrees = records(path)
    if not worktrees:
        raise RuntimeError('no registered worktrees')
    primary = worktrees[0]['worktree']
    common = Path(git(path, 'rev-parse', '--git-common-dir'))
    if not common.is_absolute():
        common = Path(path) / common
    state_path = common.resolve() / 'awo' / 'worktrees.json'
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    if not isinstance(state, dict):
        raise RuntimeError('invalid metadata')
    now = time.time()
    for value in state.values():
        if not isinstance(value, dict) or any(not isinstance(value.get(k), (int, float)) or not math.isfinite(value[k]) or value[k] > now or value[k] < 0 for k in ('first_seen_at', 'last_activity_at')):
            raise RuntimeError('invalid or future-dated metadata; refusing cleanup')
    rows = []
    for record in worktrees:
        wt = record['worktree']
        meta = state.setdefault(wt, {'project': args.project, 'path': wt, 'created_at': None, 'first_seen_at': now, 'last_activity_at': now, 'source': 'orca-inferred' if 'orca' in Path(wt).parts or '.orca' in Path(wt).parts else 'git-discovery', 'agent': None})
        rows.append(inspect(wt, base, record, primary, meta, now, thresholds,
                            local_completed=args.command == 'cleanup'))
    save(state_path, state)
    selected = rows
    if args.worktree:
        target = str(Path(args.worktree).expanduser().resolve())
        selected = [r for r in rows if r['path'] == target]
        if not selected:
            raise RuntimeError('--worktree must identify a registered exact path')
    failed = False
    if args.apply:
        cleanup_completed(args.project, path, primary, selected, reviewed=args.reviewed_cleanup,
                          processes_checked=args.processes_checked)
        failed = any(row.get('cleanup_failed') or (args.worktree and not row.get('removed')) for row in selected)
    elif args.command == 'cleanup':
        for row in selected:
            if row['path'] != primary:
                if row['classification'] == 'SAFE_CLEANUP':
                    row['git_classification'] = row['classification']
                    row['classification'] = 'REVIEW_REQUIRED'
                row['reasons'].append('apply requires an independently reviewed completed task and process/session checks')
    alerts = []
    if len(rows) >= limit:
        alerts.append('max-worktrees threshold reached: %s/%s' % (len(rows), limit))
    for row in rows:
        if row.get('idle_hours', 0) >= thresholds[2]:
            alerts.append('ACTION_REQUIRED (168h threshold): ' + row['path'])
        elif row.get('age_hours', 0) >= thresholds[1]:
            alerts.append('STALE (72h threshold): ' + row['path'])
        elif row.get('age_hours', 0) >= thresholds[0]:
            alerts.append('NOTICE (24h threshold): ' + row['path'])
    report = {'project': args.project, 'base_ref': base, 'configured_base_ref': configured_base,
              'mode': 'APPLY' if args.apply else 'DRY-RUN', 'worktrees': selected, 'alerts': alerts}
    if args.sessions:
        from awo_sessions import inspect_sessions
        report['sessions'] = inspect_sessions()
    if args.notify and alerts:
        if sys.platform != 'darwin':
            raise RuntimeError('notifications require macOS')
        subprocess.run(['osascript', '-e', 'on run argv\ndisplay notification (item 1 of argv) with title \"AWO watch\"\nend run', str(len(alerts)) + ' worktree alerts; run awo watch for details'], check=True)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print('%s %s (base %s)' % (args.command, report['mode'], base))
        for row in selected:
            print('%-13s %s topology=%s patch-unique=%s equivalent=%s tree-files=%s%s' % (row['classification'], row['path'], row.get('topology_unique', '?'), row.get('patch_unique', '?'), row.get('patch_equivalent', '?'), row.get('tree_diff_files', '?'), ' REMOVED' if row.get('removed') else ''))
            for reason in row['reasons']:
                print('  ' + reason)
        for session in report.get('sessions', []):
            print('SESSION %s pid=%s elapsed=%ss%s' % (session['executable'], session['pid'], session['elapsed_seconds'], ' STALE' if session['stale'] else ''))
        if args.command == 'watch':
            for alert in alerts:
                print('ALERT ' + alert)
    return 1 if failed else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (RuntimeError, OSError, ValueError, TypeError, subprocess.CalledProcessError) as exc:
        print('ERROR: ' + str(exc), file=sys.stderr)
        sys.exit(1)
