#!/usr/bin/env python3
"""Run-scoped, local capacity overlay; never edits the project registry."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import uuid

from awo_audit import config, records
from awo_state import folder, pending, project_lock

ROOT = Path(__file__).resolve().parents[1]


def registry_path():
    return Path(os.environ.get('AWO_PROJECTS_FILE', ROOT / 'projects.yaml')).expanduser().resolve(strict=True)


def fingerprint():
    path = registry_path()
    return str(path), hashlib.sha256(path.read_bytes()).hexdigest()


def configured_limit(project):
    from awo_request import registry
    values = registry()
    if project not in values:
        raise RuntimeError('project no longer exists in registry')
    limit = int(values[project]['max_worktrees'])
    if limit < 1:
        raise RuntimeError('invalid configured worktree limit')
    return limit


def owner():
    handle = os.environ.get('ORCA_TERMINAL_HANDLE')
    if not handle:
        raise RuntimeError('capacity requires the coordinating Orca terminal identity')
    p = subprocess.run(['orca', 'orchestration', 'run-current', '--json'], capture_output=True, text=True, timeout=15)
    if p.returncode:
        raise RuntimeError('cannot verify the current Orca Run')
    try:
        result = json.loads(p.stdout)
        run = result['result']['run']
        runtime = result['_meta']['runtimeId']
        if (result.get('ok') is not True or not isinstance(run, dict)
                or not isinstance(run.get('id'), str) or not run['id'].startswith('run_')
                or run.get('coordinator_handle') != handle or not isinstance(runtime, str) or not runtime):
            raise ValueError()
        return {'run': run['id'], 'coordinator': handle, 'runtime': runtime,
                'host': socket.gethostname(), 'host_id': hex(uuid.getnode())}
    except (ValueError, TypeError, KeyError):
        raise RuntimeError('current Orca Run and coordinator identity cannot be verified')


def state_file(repo):
    return folder(repo) / 'capacity.json'


def read(repo):
    file = state_file(repo)
    if not file.exists():
        return None
    try:
        state = json.loads(file.read_text())
        if (not isinstance(state, dict) or state.get('version') != 1
                or state.get('status') not in ('active', 'released')
                or not isinstance(state.get('owner'), dict)
                or any(not isinstance(state['owner'].get(k), str) or not state['owner'][k]
                       for k in ('run', 'coordinator', 'runtime', 'host', 'host_id'))
                or not isinstance(state.get('limit'), int) or state['limit'] < 1
                or not isinstance(state.get('base_limit'), int)
                or not isinstance(state.get('config'), list) or len(state['config']) != 2
                or not isinstance(state.get('project'), str)
                or not isinstance(state.get('repo'), str)
                or not isinstance(state.get('expires'), str)
                or (state.get('reservation') is not None and not isinstance(state['reservation'], dict))):
            raise ValueError()
        if datetime.fromisoformat(state['expires']).utcoffset() is None:
            raise ValueError()
        return state
    except (ValueError, TypeError, OSError):
        raise RuntimeError('capacity record is invalid; preserve it for inspection')


def save(repo, state):
    file = state_file(repo)
    file.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=file.parent, prefix='.capacity-')
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(state, out, indent=2, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, file)
        directory = os.open(file.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def active_limit(project, repo, base_limit, count):
    """Caller holds project_lock for authoritative decisions; previews are advisory."""
    if count < base_limit:
        return base_limit
    state = read(repo)
    if not state or state['status'] != 'active':
        return base_limit
    if state.get('reservation') is not None:
        raise RuntimeError('capacity reservation outcome unverified; reconcile before retry')
    if (state['project'] != project or state['repo'] != str(Path(repo).resolve())
            or state['base_limit'] != base_limit or state['config'] != list(fingerprint())
            or datetime.fromisoformat(state['expires']) <= datetime.now(timezone.utc)):
        return base_limit
    try:
        caller = owner()
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return base_limit
    return state['limit'] if caller == state['owner'] else base_limit


def require_clear(repo):
    state = read(repo)
    if state and state.get('reservation') is not None:
        raise RuntimeError('capacity reservation outcome unverified; reconcile before retry')


def reserve(project, repo, base_limit, rows, task):
    """Journal before the external call; a crash preserves an uncertain slot."""
    require_clear(repo)
    if len(rows) < base_limit:
        return None
    if len(rows) >= active_limit(project, repo, base_limit, len(rows)):
        raise RuntimeError('Worktree limit reached')
    state = read(repo)
    token = uuid.uuid4().hex
    state['reservation'] = {'id': token, 'task': task, 'before': [r['worktree'] for r in rows],
                            'at': datetime.now(timezone.utc).isoformat()}
    save(repo, state)
    return token


def complete(repo, token, path):
    if token is None:
        return
    state = read(repo)
    if not state or not state.get('reservation') or state['reservation'].get('id') != token:
        raise RuntimeError('capacity reservation changed; inspect before retry')
    state.setdefault('completed', []).append({'reservation': state['reservation'], 'path': str(path)})
    state['reservation'] = None
    save(repo, state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    grant = sub.add_parser('grant')
    grant.add_argument('project')
    grant.add_argument('--extra', type=int, required=True)
    grant.add_argument('--hours', type=float, required=True)
    grant.add_argument('--goal', required=True)
    grant.add_argument('--reason', required=True)
    grant.add_argument('--checkpoint', required=True)
    release = sub.add_parser('release')
    release.add_argument('project')
    reconcile = sub.add_parser('reconcile')
    reconcile.add_argument('project')
    rebind = sub.add_parser('rebind')
    rebind.add_argument('project')
    status = sub.add_parser('status')
    status.add_argument('project')
    args = parser.parse_args()
    repo = Path(config(args.project, 'path')).expanduser().resolve()
    from awo_audit import git
    if Path(git(repo, 'rev-parse', '--show-toplevel')).resolve() != repo:
        raise RuntimeError('configured project must be a Git checkout root')
    repo = Path(records(repo)[0]['worktree'])
    if args.action == 'status':
        print(json.dumps(read(repo), ensure_ascii=False, indent=2))
        return
    with project_lock(repo):
        caller = owner()
        state = read(repo)
        if args.action == 'grant':
            if (args.extra < 1 or not 0 < args.hours <= 24 or not args.goal.strip()
                    or not args.reason.strip() or not args.checkpoint.strip()):
                raise RuntimeError('grant requires positive extra, goal, reason, checkpoint, and 0 < hours <= 24')
            if state and state['status'] == 'active':
                raise RuntimeError('an active capacity lease already exists; inspect and release it first')
            if pending(repo):
                raise RuntimeError('unverified dispatch must be reconciled before granting capacity')
            base = configured_limit(args.project)
            state = {'version': 1, 'status': 'active', 'project': args.project, 'repo': str(repo),
                     'config': list(fingerprint()), 'base_limit': base, 'limit': base + args.extra,
                     'owner': caller, 'goal': args.goal, 'reason': args.reason,
                     'checkpoint': args.checkpoint, 'created': datetime.now(timezone.utc).isoformat(),
                     'expires': (datetime.now(timezone.utc) + timedelta(hours=args.hours)).isoformat(),
                     'reservation': None, 'completed': [], 'previous': state}
        elif args.action == 'rebind':
            if (not state or state['status'] != 'active' or state['project'] != args.project
                    or any(state['owner'].get(k) != caller.get(k) for k in ('run', 'host', 'host_id'))):
                raise RuntimeError('only the same Run on the same host may rebind its lease')
            state.setdefault('owner_history', []).append(state['owner'])
            state['owner'] = caller
        elif args.action == 'reconcile':
            if not state or state['status'] != 'active' or state['project'] != args.project or state['owner'] != caller:
                raise RuntimeError('only the owning Run may reconcile its lease')
            reservation = state.get('reservation')
            if not reservation:
                raise RuntimeError('no capacity reservation requires reconciliation')
            intent_file = folder(repo) / 'dispatch.json'
            try:
                intent = json.loads(intent_file.read_text())
            except (OSError, ValueError):
                raise RuntimeError('dispatch evidence unavailable; preserve the reservation')
            path = intent.get('path')
            if (intent.get('state') != 'reconciled' or intent.get('task') != reservation.get('task')
                    or not isinstance(path, str) or path in reservation.get('before', [])):
                raise RuntimeError('first reconcile the exact creation with task reconcile')
            from awo_start import validate_worktree
            branch = validate_worktree(repo, Path(path))
            if branch.split('/')[-1] != reservation['task']:
                raise RuntimeError('reconciled branch does not match the reservation')
            complete(repo, reservation['id'], path)
            state = read(repo)
        else:
            if not state or state['status'] != 'active' or state['project'] != args.project or state['owner'] != caller:
                raise RuntimeError('only the owning Run may release its active lease')
            if state.get('reservation') is not None or pending(repo):
                raise RuntimeError('unverified creation must be reconciled before release')
            state['status'] = 'released'
            state['released'] = datetime.now(timezone.utc).isoformat()
            state['config_at_release'] = list(fingerprint())
            state['remaining_worktrees'] = len(records(repo))
        save(repo, state)
        print(json.dumps(state, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print('ERROR: ' + str(exc), file=sys.stderr)
        sys.exit(1)
