"""Explicit, durable finish orchestration. No merge or push operations."""
import copy
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import time

import awo_audit as audit
from awo_repair import digest
from awo_identity import identity_matches
from awo_state import event, now, pending

ROOT = Path(__file__).resolve().parents[1]


def git(path, *args):
    return audit.git(path, *args)


def snapshot(path, preservation=False):
    """Content evidence for tracked/nonignored files, independent of build-cache mtimes."""
    names = set()
    for flags in (('--cached',), ('--others', '--exclude-standard')):
        names.update(n for n in git(path, 'ls-files', '-z', *flags).split('\0') if n)
    files = {}
    for name in sorted(names):
        file = Path(path) / name
        try:
            info = file.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            content = os.readlink(file).encode()
        elif stat.S_ISREG(info.st_mode):
            h = hashlib.sha256()
            with file.open('rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    h.update(block)
            content = h.digest()
        else:
            raise RuntimeError('디렉터리/submodule/특수 파일은 수동 검증이 필요합니다: ' + name)
        files[name] = [stat.S_IMODE(info.st_mode), hashlib.sha256(content).hexdigest()]
    from awo_request import identity
    result = {'head': git(path, 'rev-parse', 'HEAD'), 'identity': identity(path),
              'branch': git(path, 'symbolic-ref', 'HEAD'), 'files': digest(files),
              'index': digest(git(path, 'ls-files', '--stage', '-z')),
              'flags': digest([f for f in git(path, 'ls-files', '-v', '-z').split('\0') if f and (f[0].islower() or f[0] == 'S')]),
              'status': git(path, 'status', '--porcelain=v1', '-z', '--untracked-files=all')}
    if preservation:
        ignored = {}
        for name in git(path, 'ls-files', '--others', '--ignored', '--exclude-standard', '-z').split('\0'):
            if name:
                st = (Path(path) / name).lstat()
                ignored[name] = [st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
        result['ignored_inventory'] = digest(ignored)
    return result


def snapshots_match(left, right):
    """Compare complete evidence, allowing only the recorded device number to differ."""
    if not isinstance(left, dict) or not isinstance(right, dict) or left.keys() != right.keys():
        return left == right
    return all(identity_matches(left[k], right[k]) if k == 'identity' else left[k] == right[k]
               for k in left)


def fields_match(left, right, fields):
    return all(k in left and k in right and
               (identity_matches(left[k], right[k]) if k == 'identity' else left[k] == right[k])
               for k in fields)


def validation_current(task, current):
    evidence = task.get('finish', {}).get('validation', {})
    return evidence.get('state') == 'passed' and snapshots_match(evidence.get('snapshot'), current)


def removed_confirmed(repo, task):
    return (task.get('finish', {}).get('cleanup', {}).get('state') == 'removed'
            and not Path(task['path']).exists()
            and all(r['worktree'] != task['path'] for r in audit.records(repo)))


def processes_absent(path):
    """Fail closed when the OS cannot inspect open files and working directories."""
    try:
        result = subprocess.run(['lsof', '-nP', '+D', path], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=30)
        return result.returncode == 1 and not result.stdout and not result.stderr
    except (OSError, subprocess.SubprocessError):
        return False


def local_candidate(key, repo, path, reviewed=False):
    from awo_lifecycle import cleanup_preview
    base = 'refs/heads/main'
    rows = audit.records(repo)
    ordinary = cleanup_preview(key, repo, base, rows).get(path)
    record = next((r for r in rows if r['worktree'] == path), None)
    if ordinary is None or record is None:
        return None
    thresholds = tuple(float(audit.config(key, k, str(v))) for k, v in
                       [('active_hours', 24), ('recent_hours', 72), ('stale_hours', 168)])
    return audit.inspect(path, base, record, rows[0]['worktree'], ordinary['metadata'],
                         time.time(), thresholds, local_completed=True, reviewed_completed=reviewed)


def finish_preview(args, repo, task, sessions=None, cleanup_rows=None):
    from awo_lifecycle import verify, projects, cleanup_preview, task_session_snapshot, sessions_at
    report = {'mode': 'PREVIEW', 'task_id': task['id'], 'path': task.get('path'),
              'result': copy.deepcopy(task.get('finish', {}).get('result', {'state': 'pending'})),
              'validation': {'state': 'required', 'source': 'executed evidence required'},
              'commit': copy.deepcopy(task.get('finish', {}).get('commit', {'state': 'not_requested'})),
              'integration': {'state': 'unknown'}, 'session': {'state': 'unknown'},
              'cleanup': {'state': 'pending'}, 'remaining': [],
              'user_validation': copy.deepcopy(task.get('finish', {}).get('user_validation')),
              'requested': {k: getattr(args, k, None) for k in
                            ('validate', 'file', 'message', 'close', 'cleanup', 'reviewed_cleanup', 'processes_checked')}}
    if task.get('path') and removed_confirmed(repo, task):
        report.update(cleanup=copy.deepcopy(task['finish']['cleanup']),
                      validation=copy.deepcopy(task['finish'].get('validation', {})),
                      integration=copy.deepcopy(task['finish'].get('integration', {})))
        report['session'] = sessions_at(task_session_snapshot(task,sessions), task['path'])
        report['label'] = '완료·정리됨'
        return report
    try:
        verify(repo, task)
        current = snapshot(task['path'])
        report['snapshot'] = current
        report['validation'] = copy.deepcopy(task.get('finish', {}).get('validation', report['validation']))
        if not validation_current(task, current):
            report['validation']['state'] = 'required'
            report['remaining'].append('검증 필요: --apply --validate COMMAND (사용자 제공 결과는 실행 증거가 아님)')
            report['result']['state'] = 'pending'
        base = projects()[args.project][1]
        base_head = git(repo, 'rev-parse', '--verify', base + '^{commit}')
        proc = subprocess.run(['git', '-C', task['path'], 'merge-base', '--is-ancestor', current['head'], base_head], capture_output=True)
        if proc.returncode not in (0, 1):
            raise RuntimeError('통합 상태 조회 실패')
        report['integration'] = {'state': 'contained' if proc.returncode == 0 else 'merge_pending',
                                 'base_ref': base, 'base_head': base_head, 'head': current['head'],
                                 'source': 'local refs; read-only; no fetch/merge/push'}
        if proc.returncode:
            report['remaining'].append('완료 후 병합대기: configured base의 수동 통합/검토 필요')
        if current['status']:
            report['remaining'].append('미커밋 변경 보존: 명시 파일 커밋 또는 수동 보관 확인 필요')
        report['session'] = sessions_at(task_session_snapshot(task,sessions), task['path'])
        report['session']['finish_action'] = copy.deepcopy(task.get('finish', {}).get('session', {}))
        if report['session']['state'] != 'absent':
            report['remaining'].append('세션 종료 대기: --close --next TEXT --processes-checked 및 idle/draft/identity 검사 필요')
        # The board supplies its one optional project-wide inspection. An empty
        # mapping preserves the default board's no-detailed-cleanup contract.
        rows = cleanup_rows if cleanup_rows is not None else cleanup_preview(args.project, repo, base, audit.records(repo))
        row = rows.get(task['path'])
        if row is None:
            row = {'classification': 'UNKNOWN', 'reasons': ['미검사: board --cleanup 또는 task finish로 정리 조건을 확인하세요.']}
        reasons = row['reasons'] or [{
            'ACTIVE': '최근 생성/활동 24h 보호: 폴더 정리대기',
            'ACTIVE_IDLE': '최근 생성/활동 72h 보호: 폴더 정리대기',
            'SAFE_CLEANUP': '정리 후보: 독립 검토 확인과 --apply --cleanup --reviewed-cleanup --processes-checked에서 재검사',
        }.get(row['classification'], row['classification'])]
        report['cleanup'] = {'state': 'pending', 'inspection': row, 'reasons': reasons,
                             'command': ['awo', 'task', 'finish', args.project, task['id'], '--apply', '--cleanup',
                                         '--reviewed-cleanup', '--processes-checked']}
        report['remaining'].append('폴더 정리 대기: ' + '; '.join(reasons))
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        report['remaining'].append(str(exc))
        report['result']['state'] = 'pending'
    report['label'] = ('완료·병합대기' if report['result'].get('state') == 'complete'
                       and report['integration']['state'] == 'merge_pending' else
                       '완료·정리대기' if report['result'].get('state') == 'complete' else '마무리 대기')
    return report


def selected_files(args, path, task):
    """Ledger is corroboration, never authorization or a proof of exclusive ownership."""
    if not args.message or not args.ownership_checked:
        raise RuntimeError('커밋은 --message, --ownership-checked가 필요합니다.')
    chosen = sorted(set(args.file))
    if len(chosen) != len(args.file):
        raise RuntimeError('중복 파일 선택')
    for name in chosen:
        p = Path(name)
        if (not name or p.is_absolute() or '..' in p.parts or str(p) != name or name == '.'
                or '.git' in p.parts or (Path(path) / name).is_dir()
                or (Path(path) / name).is_symlink()
                or not (Path(path) / name).resolve().is_relative_to(Path(path))):
            raise RuntimeError('개별 상대 파일만 선택하세요 (폴더/pathspec/symlink 불가): ' + name)
    flags = git(path, 'ls-files', '-v', '-z').split('\0')
    if any(f and (f[0].islower() or f[0] == 'S') for f in flags):
        raise RuntimeError('숨긴 index flags: 커밋 차단')
    changed = set(n for n in git(path, 'diff', 'HEAD', '--name-only', '-z', '--no-renames').split('\0') if n)
    changed.update(n for n in git(path, 'ls-files', '--others', '--exclude-standard', '-z').split('\0') if n)
    if changed != set(chosen):
        raise RuntimeError('선택 밖 변경 또는 변경 없는 파일: 기존 파일을 보존하고 커밋을 거부합니다.')
    staged = git(path, 'diff', '--cached', '--name-only', '-z')
    receipt = task.get('finish', {}).get('commit', {})
    if staged and not (receipt.get('state') == 'staged' and receipt.get('files') == chosen
                       and receipt.get('owner_session') == args.owner_session
                       and receipt.get('message') == args.message
                       and snapshots_match(receipt.get('snapshot'), snapshot(path))):
        raise RuntimeError('기존 staged 변경 보존: 자동 커밋하지 않습니다.')
    return chosen


def finish(args, repo, file, tasks, task):
    from awo_lifecycle import verify, handoff, park_close, task_session_snapshot, sessions_at
    if args.timeout <= 0:
        raise RuntimeError('--timeout은 양수여야 합니다.')
    if removed_confirmed(repo, task):
        return dict(finish_preview(args, repo, task), mode='APPLY')
    if task.get('finish', {}).get('cleanup', {}).get('state') == 'attempting':
        # The previous remove may have succeeded. Never retry an uncertain operation.
        return dict(finish_preview(args, repo, task), mode='APPLY',
                    blocked='이전 정리 결과 미확인: worktree 등록과 경로를 수동 대조하세요.')
    verify(repo, task)
    if pending(repo):
        raise RuntimeError('미확인 실행 기록: task reconcile 필요')
    state = task.setdefault('finish', {})
    def record(stage, value):
        state[stage] = value
        event(task, 'finish-' + stage, evidence=copy.deepcopy(value))
        audit.save(file, tasks)
    def blocked(reason):
        record('result', {'state': 'pending', 'reason': reason, 'at': now()})
        report = finish_preview(args, repo, task)
        report.update(mode='APPLY', blocked=reason)
        return report
    if args.validation:
        record('user_validation', {'source': '사용자 제공', 'result': args.validation, 'at': now()})
    path = task['path']
    current = snapshot(path)
    # A possibly successful commit interrupted before receipt persistence needs review.
    if state.get('commit', {}).get('state') == 'attempting':
        receipt = state['commit']
        if not args.reconcile_commit:
            return blocked('이전 커밋 결과 미확인: HEAD/index 검토 후 --reconcile-commit. 자동 재커밋하지 않습니다.')
        staged = receipt.get('snapshot', {})
        parents = git(path, 'rev-list', '--parents', '-n', '1', 'HEAD').split()
        if (parents[1:] == [receipt.get('before_head')]
                and git(path, 'rev-parse', 'HEAD^{tree}') == receipt.get('expected_tree')
                and fields_match(current, staged, ('identity', 'branch', 'files', 'flags'))
                and not current['status']):
            record('commit', dict(receipt, state='committed', head=current['head'], snapshot=current, reconciled_at=now()))
        elif snapshots_match(current, staged):
            record('commit', dict(receipt, state='staged', reconciled_at=now()))
        else:
            return blocked('커밋 결과가 보존된 HEAD/tree/파일과 다릅니다. 수동 검토 필요')
        # Reconciliation never commits or closes in this invocation.
        return blocked('커밋 결과 대조 완료. 다음 호출에서 --validate로 현재 HEAD를 검증하세요.')
    if (state.get('validation', {}).get('state') == 'failed'
            and any(r.get('error', '').startswith('timeout') for r in state['validation'].get('runs', []))
            and not args.processes_checked):
        return blocked('이전 검증 timeout: 남은 프로세스 확인 후 --processes-checked 필요')
    if args.validate and not (validation_current(task, current)
                              and state['validation'].get('commands') == args.validate):
        evidence = {'state': 'running', 'source': 'executed', 'commands': args.validate,
                    'runs': [], 'snapshot': current, 'at': now()}
        record('validation', evidence)
        for command in args.validate:
            before = snapshot(path)
            if not snapshots_match(before, current):
                evidence['state'] = 'stale'
                record('validation', evidence)
                return blocked('검증 시작 전 작업폴더 변경: 새 검증 필요')
            run = {'command': command, 'cwd': path, 'head': current['head'], 'started_at': now()}
            evidence['runs'].append(run)
            record('validation', evidence)  # persist attempted command before execution
            started = time.monotonic()
            try:
                # Commands are explicitly supplied by the caller. Never persist output/secrets.
                proc = subprocess.run(command, shell=True, cwd=path, timeout=args.timeout,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
                run['exit_code'] = proc.returncode
            except subprocess.TimeoutExpired:
                run.update(exit_code=None, error='timeout; check child processes before retry')
            except OSError:
                run.update(exit_code=None, error='execution failed')
            run.update(finished_at=now(), duration_seconds=round(time.monotonic() - started, 3))
            verify(repo, task)
            after = snapshot(path)
            evidence['state'] = 'failed' if run['exit_code'] != 0 else 'stale' if not snapshots_match(after, before) else 'running'
            record('validation', evidence)
            if evidence['state'] != 'running':
                return blocked('검증 실패 또는 검증 중 파일 변경: commit/close/cleanup 차단')
        evidence.update(state='passed', snapshot=snapshot(path))
        record('validation', evidence)
    current = snapshot(path)
    if not validation_current(task, current):
        return blocked('현재 HEAD/파일의 실행 검증 필요: --validate COMMAND')
    if args.file:
        prior = state.get('commit', {})
        if not (prior.get('state') == 'committed' and prior.get('head') == current['head']
                and not current['status'] and prior.get('files') == sorted(set(args.file))
                and prior.get('message') == args.message and prior.get('owner_session') == args.owner_session):
            try:
                chosen = selected_files(args, path, task)
                verify(repo, task)
                if not snapshots_match(snapshot(path), current):
                    raise RuntimeError('커밋 전 snapshot 변경')
                receipt = {'state': 'preparing', 'files': chosen, 'message': args.message,
                           'owner_session': args.owner_session, 'ownership_checked': True,
                           'ledger_notice': 'historical observation is not ownership proof; caller confirmed current selected changes',
                           'before_head': current['head'], 'at': now()}
                record('commit', receipt)
                specs = [':(literal)' + n for n in chosen]
                git(path, 'add', '--', *specs)
                staged = snapshot(path)
                receipt.update(state='staged', snapshot=staged)
                record('commit', receipt)
                # Staging is expected; all actual content, HEAD and binding must remain identical.
                if not fields_match(staged, current, ('head', 'identity', 'branch', 'files', 'flags')):
                    raise RuntimeError('staging 중 파일 변경: staged 보존, 새 검증 필요')
                expected_tree = git(path, 'write-tree')
                verify(repo, task)
                if not snapshots_match(snapshot(path), staged):
                    raise RuntimeError('커밋 직전 snapshot 변경')
                receipt.update(state='attempting', expected_tree=expected_tree)
                record('commit', receipt)
                git(path, 'commit', '-m', args.message)
                after = snapshot(path)
                parents = git(path, 'rev-list', '--parents', '-n', '1', 'HEAD').split()
                if (parents[1:] != [current['head']] or git(path, 'rev-parse', 'HEAD^{tree}') != expected_tree
                        or not fields_match(after, current, ('identity', 'branch', 'files', 'flags'))):
                    raise RuntimeError('커밋 결과/후크 변경 확인 필요: 재검증 전 종료/정리 차단')
                receipt.update(state='committed', head=after['head'], snapshot=after)
                record('commit', receipt)
                # Evidence records the tested pre-commit HEAD and exact resulting commit tree.
                evidence = copy.deepcopy(state['validation'])
                evidence.update(snapshot=after, committed_head=after['head'], committed_tree=expected_tree)
                record('validation', evidence)
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                return blocked(str(exc))
    verify(repo, task)
    current = snapshot(path)
    if not validation_current(task, current):
        return blocked('마무리 직전 변경: 새 검증 필요')
    if current['status']:
        return blocked('미커밋 파일 보존: 커밋 또는 보관 처리 후 다시 finish 하세요.')
    record('result', {'state': 'complete', 'head': current['head'], 'at': now()})
    task['state'] = '완료'  # execution environment is recorded separately
    task['next'] = args.next or task.get('next') or '수동 통합 검토 후 정리 미리보기'
    task['validation'] = {'source': 'executed', 'result': 'passed', 'head': current['head'], 'at': now()}
    handoff(repo, task, 'finish')
    audit.save(file, tasks)
    if args.close:
        if sessions_at(task_session_snapshot(task), path)['state'] == 'absent':
            record('session', {'state': 'absent', 'at': now()})
        else:
            try:
                if task.get('execution_manager')=='herdr':
                    raise RuntimeError('Herdr 세션은 총괄이 별도로 확인하고 닫아야 합니다.')
                close_args = copy.copy(args)
                close_args.validation = '실행 검증 통과: ' + current['head']
                park_close(close_args, repo, file, tasks, task, completed=True)
                record('session', copy.deepcopy(task['close']))
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                record('session', {'state': 'pending', 'reason': str(exc), 'at': now()})
    report = finish_preview(args, repo, task)
    record('integration', report['integration'])
    if args.cleanup:
        reviewed = bool(getattr(args, 'reviewed_cleanup', False))
        cleanup = {'state': 'pending', 'base_ref': 'refs/heads/main', 'at': now(),
                   'review': 'caller asserted independent review' if reviewed else 'not asserted'}
        remove_invoked = False
        try:
            if not reviewed:
                raise RuntimeError('완료 작업 정리에는 호출자의 독립 검토 확인 --reviewed-cleanup이 필요합니다.')
            # This is deliberately a separate, task-bound local-main check. The
            # normal audit/cleanup path retains its configured-base semantics.
            base = 'refs/heads/main'
            base_head = git(repo, 'rev-parse', '--verify', base + '^{commit}')
            candidate = local_candidate(args.project, repo, path, reviewed=reviewed)
            cleanup.update(base_head=base_head, inspection=candidate)
            if candidate:
                record('integration', {'state': 'contained' if candidate.get('head_contained') else 'merge_pending',
                                       'base_ref': base, 'base_head': base_head, 'head': current['head'],
                                       'source': 'local main; no fetch/merge/push'})
            if (not candidate or candidate.get('classification') != 'SAFE_CLEANUP'
                    or not args.processes_checked
                    or sessions_at(task_session_snapshot(task), path)['state'] != 'absent'
                    or not processes_absent(path)):
                raise RuntimeError('local main/기존 보존·시간 보호/세션·프로세스 확인 필요')
            verify(repo, task)
            if not snapshots_match(snapshot(path), current):
                raise RuntimeError('정리 직전 파일 변경: 보존합니다.')
            handoff(repo, task, 'finish-cleanup')
            record('cleanup', dict(cleanup, state='attempting', head=current['head'], identity=current['identity']))
            def guard():
                verify(repo, task)
                if (git(repo, 'rev-parse', '--verify', base + '^{commit}') != base_head
                        or not snapshots_match(snapshot(path), current)
                        or sessions_at(task_session_snapshot(task), path)['state'] != 'absent'
                        or not processes_absent(path)):
                    raise RuntimeError('정리 직전 상태가 바뀌었거나 확인 불가')
            thresholds = tuple(float(audit.config(args.project, k, str(v))) for k, v in
                               [('active_hours', 24), ('recent_hours', 72), ('stale_hours', 168)])
            remove_invoked = True
            audit.remove_checked(repo, base, candidate, audit.records(repo)[0]['worktree'],
                                 candidate['metadata'], thresholds, local_completed=True,
                                 reviewed_completed=reviewed, guard=guard)
            record('cleanup', dict(cleanup, state='removed', head=current['head'], at=now()))
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            # Preserve the attempt marker when the remove may have run.
            attempted = remove_invoked and state.get('cleanup', {}).get('state') == 'attempting'
            record('cleanup', dict(state['cleanup'] if attempted else cleanup,
                                   state='attempting' if attempted else 'pending', reason=str(exc), at=now()))
    report = finish_preview(args, repo, task)
    if args.cleanup and not removed_confirmed(repo, task):
        report['cleanup']['last_attempt'] = copy.deepcopy(state.get('cleanup', {}))
    report['mode'] = 'APPLY'
    return report
