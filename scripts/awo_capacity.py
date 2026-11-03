#!/usr/bin/env python3
"""Run-scoped, local capacity overlay; never edits the project registry."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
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


def durable_save(file, state):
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


def save(repo, state):
    durable_save(state_file(repo), state)


def emit(event):
    p = subprocess.run(['orca', 'orchestration', 'send', '--to', 'run:' + event['run'],
                        '--type', 'status', '--subject', 'AWO capacity ' + event['action'],
                        '--body', json.dumps(event, ensure_ascii=False, sort_keys=True),
                        '--retry-request', event['id'], '--json'], capture_output=True, text=True, timeout=20)
    if p.returncode:
        raise RuntimeError('Run audit delivery failed; use capacity sync to retry')
    try:
        response = json.loads(p.stdout)
        if response.get('ok') is not True:
            raise ValueError()
    except (ValueError, TypeError):
        raise RuntimeError('Run audit delivery unverified; use capacity sync to retry')


def stage_decision(repo, state, caller, action, details):
    event = {'id': str(uuid.uuid4()), 'run': caller['run'], 'actor': caller,
             'project': state['project'], 'action': action,
             'at': datetime.now(timezone.utc).isoformat(), 'details': details, 'delivered': False}
    state.setdefault('audit', []).append(event)
    save(repo, state)
    return event


def deliver_event(repo, state, event):
    try:
        emit(event)
        event['delivered'] = True
        save(repo, state)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        raise RuntimeError('capacity state was saved but Run audit delivery is pending; use capacity sync')


def record_decision(repo, state, caller, action, details):
    deliver_event(repo, state, stage_decision(repo, state, caller, action, details))


def flush_audit(repo, state):
    failed = False
    for event in state.get('audit', []):
        if not event.get('delivered'):
            try:
                emit(event)
                event['delivered'] = True
                save(repo, state)
            except (RuntimeError, OSError, subprocess.SubprocessError):
                failed = True
    if failed:
        raise RuntimeError('capacity state was saved but Run audit delivery is pending; use capacity sync')


def worker_evidence(run_id):
    """Enumerate the full Run; unverifiable liveness is not inactivity."""
    p = subprocess.run(['orca', 'orchestration', 'run-show', '--id', run_id, '--json'],
                       capture_output=True, text=True, timeout=30)
    try:
        show = json.loads(p.stdout)
        result = show['result']
        run, removed = result['run'], result['removedWork']
        if (p.returncode or show.get('ok') is not True or run['id'] != run_id
                or removed['coverage'] != 'complete' or removed['activeWorkersAtRemoval'] != 0
                or datetime.fromisoformat(removed['recordedSince'].replace('Z', '+00:00'))
                > datetime.fromisoformat(run['created_at'].replace('Z', '+00:00'))):
            raise ValueError()
    except (ValueError, TypeError, KeyError):
        raise RuntimeError('prior Run cannot be verified; preserve capacity state')
    items, cursor, seen = [], None, set()
    while True:
        argv = ['orca', 'orchestration', 'worker-list', '--run', run_id, '--include-remote', '--json']
        if cursor:
            argv += ['--cursor', cursor]
        p = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        if p.returncode:
            raise RuntimeError('worker listing unavailable; preserve capacity state')
        try:
            data = json.loads(p.stdout)
            result = data['result']
            page, scope, workers = result['page'], result['scope'], result['workers']
            if (data.get('ok') is not True or scope.get('run') != run_id
                    or not isinstance(workers, list) or not isinstance(page.get('hasMore'), bool)
                    or not isinstance(page.get('total'), int)):
                raise ValueError()
            for worker in workers:
                verdict = worker['projection']['liveness']['verdict']
                workspace = worker['projection']['workspace']['id']
                dispatch = worker['dispatchId']
                if (verdict not in ('live', 'exited') or worker.get('runId') != run_id
                        or not isinstance(workspace, str) or not workspace
                        or not isinstance(dispatch, str) or not dispatch
                        or any(row['dispatch'] == dispatch for row in items)
                        or (verdict == 'live' and worker['projection']['evidence']['liveStatus'] != 'fresh')):
                    raise ValueError()
                items.append({'dispatch': dispatch, 'verdict': verdict, 'workspace': workspace})
            if not page['hasMore']:
                if len(items) != page['total']:
                    raise ValueError()
                return items
            cursor = page.get('nextCursor')
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise ValueError()
            seen.add(cursor)
        except (ValueError, TypeError, KeyError):
            raise RuntimeError('worker listing incomplete or liveness unverifiable; preserve capacity state')


def reconcile_absent(repo, state, workers):
    reservation = state.get('reservation')
    if not reservation or reservation.get('phase') != 'prepared':
        raise RuntimeError('creation may have been submitted; absence is not proof of completion')
    file = folder(repo) / 'dispatch.json'
    try:
        intent = json.loads(file.read_text())
        before = reservation['before']
        if (not isinstance(before, list) or not before or not all(isinstance(p, str) for p in before)
                or len(set(before)) != len(before) or not all(Path(p).is_absolute() for p in before)
                or intent.get('schema_version') != 1
                or intent.get('task') != reservation['task'] or intent.get('path') is not None
                or not isinstance(intent.get('receipt', {}), dict)
                or intent.get('receipt', {}).get('path') is not None
                or intent.get('state') not in ('pending', 'unverified', 'reconciled')):
            raise ValueError()
        rows = records(repo)
        if sorted(r['worktree'] for r in rows) != sorted(before):
            raise ValueError()
        if any(r.get('branch', '').split('/')[-1] == reservation['task'] for r in rows):
            raise ValueError()
        if any(str(w['workspace']).split('::')[-1].rstrip('/').split('/')[-1] == reservation['task'] for w in workers):
            raise ValueError()
    except (OSError, ValueError, TypeError, KeyError):
        raise RuntimeError('creation absence cannot be established; preserve the reservation')
    evidence = {'reservation': reservation, 'worktrees': before, 'workers': workers,
                'checked_at': datetime.now(timezone.utc).isoformat(), 'result': 'not_submitted'}
    intent.update(state='reconciled', registration_pending=False, path=None, capacity_absence=evidence)
    durable_save(file, intent)
    state.setdefault('absent', []).append(evidence)
    state['reservation'] = None
    return evidence


def manual_evidence(repo, state, caller, args):
    """Record an operator's checked facts; do not pretend Orca proved them."""
    if (not args.manual_evidence or len(args.manual_evidence.strip()) < 20
            or not args.confirm_stopped or not args.confirm_absent or not args.confirm_workers):
        raise RuntimeError('manual recovery requires detailed evidence and all three explicit confirmations')
    try:
        workers = worker_evidence(state['owner']['run'])
        worker_check = {'state': 'observed', 'workers': workers}
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        workers = []
        worker_check = {'state': 'unverifiable', 'reason': str(exc)}
    reservation = state.get('reservation')
    file = folder(repo) / 'dispatch.json'
    current = pending(repo)
    intent = None
    digest = None
    prior = None
    if reservation or current:
        try:
            raw = file.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            if not args.dispatch_sha256 or args.dispatch_sha256 != digest:
                raise RuntimeError('provide the SHA-256 of the exact reviewed dispatch.json')
            intent = json.loads(raw)
            if (intent.get('schema_version') != 1 or intent.get('state') not in ('pending', 'unverified', 'reconciled')
                    or not isinstance(intent.get('task'), str) or not intent['task']
                    or not isinstance(intent.get('receipt', {}), dict)):
                raise ValueError()
            if reservation and (args.reservation_id != reservation.get('id')
                                or reservation.get('task') != intent['task']):
                raise RuntimeError('provide the exact reviewed reservation ID')
            if not reservation:
                prior = next((e for e in reversed(state.get('manual_recoveries', []))
                              if e.get('dispatch_sha256') == digest
                              and (e.get('reservation') or {}).get('id') == args.reservation_id
                              and e.get('by') == caller), None)
                if args.reservation_id and not prior:
                    raise RuntimeError('reservation ID does not match a staged recovery')
                if prior and prior.get('text') != args.manual_evidence.strip():
                    raise RuntimeError('staged recovery evidence does not match')
            rows = records(repo)
            task = intent['task']
            matches = lambda value: bool(re.fullmatch(re.escape(task) + r'(?:-\d+)?', value))
            if any(matches(r.get('branch', '').split('/')[-1]) for r in rows):
                raise RuntimeError('matching worktree exists; preserve it and use task reconcile')
            paths = [intent.get('path'), intent.get('receipt', {}).get('path')]
            for path in paths:
                if path is not None and (not isinstance(path, str) or not Path(path).is_absolute()
                                         or os.path.lexists(path) or any(r['worktree'] == path for r in rows)):
                    raise RuntimeError('reported worktree exists or has invalid identity; preserve it')
            if any(matches(str(w['workspace']).split('::')[-1].rstrip('/').split('/')[-1]) for w in workers):
                raise RuntimeError('matching worker exists; preserve it and inspect its status')
        except (OSError, ValueError, TypeError, KeyError):
            raise RuntimeError('dispatch or worktree evidence is incomplete; preserve it')
    else:
        rows = records(repo)
        if args.dispatch_sha256 or args.reservation_id:
            try:
                completed = json.loads(file.read_text())
                prior = next((e for e in state.get('manual_recoveries', [])
                              if e == completed.get('capacity_manual_recovery')
                              and e.get('dispatch_sha256') == args.dispatch_sha256
                              and (e.get('reservation') or {}).get('id') == args.reservation_id
                              and e.get('by') == caller), None)
                if (not prior or completed.get('state') != 'reconciled'
                        or not isinstance(completed.get('receipt', {}), dict)
                        or completed.get('capacity_manual_recovery') != prior
                        or prior.get('text') != args.manual_evidence.strip()
                        or rows != prior.get('worktrees')):
                    raise ValueError()
                for path in (completed.get('path'), completed.get('receipt', {}).get('path')):
                    if path is not None and (not isinstance(path, str) or not Path(path).is_absolute()
                                             or os.path.lexists(path) or any(r['worktree'] == path for r in rows)):
                        raise ValueError()
                task = completed.get('task')
                if not isinstance(task, str) or any(re.fullmatch(re.escape(task) + r'(?:-\d+)?',
                        str(w['workspace']).split('::')[-1].rstrip('/').split('/')[-1]) for w in workers):
                    raise ValueError()
            except (OSError, ValueError, TypeError, KeyError):
                raise RuntimeError('no pending or matching previously verified recovery identity')
            return prior
        staged = [e for e in state.get('manual_recoveries', [])
                  if e.get('dispatch_sha256') is None and e.get('reservation') is None
                  and e.get('by') == caller]
        if state.get('status') == 'released':
            recorded = state.get('recovery', {}).get('absence')
            prior = next((e for e in staged if e == recorded), None)
            if not prior:
                raise RuntimeError('no matching previously verified recovery')
        elif staged:
            prior = next((e for e in staged if e.get('text') == args.manual_evidence.strip()), None)
            if not prior:
                raise RuntimeError('staged recovery evidence does not match')
        if prior and prior.get('text') != args.manual_evidence.strip():
            raise RuntimeError('staged recovery evidence does not match')
    evidence = prior or {'kind': 'operator_attested', 'by': caller, 'text': args.manual_evidence.strip(),
                'confirm_stopped': True, 'confirm_absent': True, 'confirm_workers': True,
                'worker_check': worker_check, 'worktrees': rows, 'dispatch_sha256': digest,
                'reservation': reservation, 'checked_at': datetime.now(timezone.utc).isoformat(),
                'limitation': 'Operator assertions are not independent Orca proof; external creation may race.'}
    if prior:
        if rows != prior.get('worktrees'):
            raise RuntimeError('worktrees changed since the staged recovery; inspect before retry')
        event = next((e for e in state.get('audit', []) if e.get('action') == 'manual-recovery-evidence'
                      and e.get('details') == prior), None)
        if event is None:
            raise RuntimeError('staged recovery audit missing; preserve the dispatch')
    else:
        state.setdefault('manual_recoveries', []).append(evidence)
        state['reservation'] = None
        event = stage_decision(repo, state, caller, 'manual-recovery-evidence', evidence)
    if intent is not None:
        intent.update(state='reconciled', registration_pending=False, capacity_manual_recovery=evidence)
        durable_save(file, intent)
    try:
        if not event.get('delivered'):
            deliver_event(repo, state, event)
    except RuntimeError:
        pass  # The durable outbox retains the decision for a later sync.
    return evidence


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
    state['reservation'] = {'id': token, 'task': task, 'before': [r['worktree'] for r in rows], 'phase': 'prepared',
                            'at': datetime.now(timezone.utc).isoformat()}
    save(repo, state)
    return token


def mark_submitted(repo, token):
    if token is None:
        return
    state = read(repo)
    reservation = state.get('reservation') if state else None
    if not reservation or reservation.get('id') != token or reservation.get('phase') != 'prepared':
        raise RuntimeError('capacity reservation changed; inspect before retry')
    reservation['phase'] = 'submitted'
    save(repo, state)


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
    reconcile.add_argument('--absent', action='store_true', help='recover a durably unsubmitted creation')
    rebind = sub.add_parser('rebind')
    rebind.add_argument('project')
    recover = sub.add_parser('recover')
    recover.add_argument('project')
    for command in (reconcile, recover):
        command.description = ('Manual recovery records the coordinator’s assertions, not independent proof; '
                               'external creation may race and all affected workers must be checked.')
    for command in (reconcile, recover):
        command.add_argument('--manual-evidence', help='specific operator-verified facts; not independent proof')
        command.add_argument('--confirm-stopped', action='store_true', help='operator verified no creation remains in flight')
        command.add_argument('--confirm-absent', action='store_true', help='operator verified the target worktree is absent')
        command.add_argument('--confirm-workers', action='store_true', help='operator checked affected worker states')
        command.add_argument('--dispatch-sha256', help='SHA-256 of the exact reviewed dispatch.json')
        command.add_argument('--reservation-id', help='exact reviewed reservation ID, when present')
    sync = sub.add_parser('sync')
    sync.add_argument('project')
    status = sub.add_parser('status')
    status.add_argument('project')
    args = parser.parse_args()
    repo = Path(config(args.project, 'path')).expanduser().resolve()
    from awo_audit import git
    if Path(git(repo, 'rev-parse', '--show-toplevel')).resolve() != repo:
        raise RuntimeError('configured project must be a Git checkout root')
    repo = Path(records(repo)[0]['worktree'])
    if args.action == 'status':
        state = read(repo)
        file = folder(repo) / 'dispatch.json'
        result = dict(state) if state else {}
        result['inspection'] = {'dispatch_path': str(file),
                                'dispatch_sha256': hashlib.sha256(file.read_bytes()).hexdigest() if file.exists() else None,
                                'worktrees': records(repo)}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    with project_lock(repo):
        caller = owner()
        state = read(repo)
        details = {}
        if args.action == 'sync':
            if not state:
                raise RuntimeError('no capacity record to sync')
            flush_audit(repo, state)
            print(json.dumps(state, ensure_ascii=False, indent=2))
            return
        if args.action == 'grant':
            if (args.extra < 1 or not 0 < args.hours <= 24 or not args.goal.strip()
                    or not args.reason.strip() or not args.checkpoint.strip()):
                raise RuntimeError('grant requires positive extra, goal, reason, checkpoint, and 0 < hours <= 24')
            if state and state['status'] == 'active':
                raise RuntimeError('an active capacity lease already exists; inspect and release it first')
            if pending(repo):
                raise RuntimeError('unverified dispatch must be reconciled before granting capacity')
            base = configured_limit(args.project)
            previous = state
            old_pending = [dict(event) for event in (previous or {}).get('audit', []) if not event.get('delivered')]
            state = {'version': 1, 'status': 'active', 'project': args.project, 'repo': str(repo),
                     'config': list(fingerprint()), 'base_limit': base, 'limit': base + args.extra,
                     'owner': caller, 'goal': args.goal, 'reason': args.reason,
                     'checkpoint': args.checkpoint, 'created': datetime.now(timezone.utc).isoformat(),
                     'expires': (datetime.now(timezone.utc) + timedelta(hours=args.hours)).isoformat(),
                     'reservation': None, 'completed': [], 'audit': old_pending, 'previous': previous}
            details = {'goal': args.goal, 'reason': args.reason, 'checkpoint': args.checkpoint,
                       'base_limit': base, 'limit': state['limit'], 'expires': state['expires']}
        elif args.action == 'rebind':
            if (not state or state['status'] != 'active' or state['project'] != args.project
                    or any(state['owner'].get(k) != caller.get(k) for k in ('run', 'host', 'host_id'))):
                raise RuntimeError('only the same Run on the same host may rebind its lease')
            state.setdefault('owner_history', []).append(state['owner'])
            state['owner'] = caller
            details = {'previous_owner': state['owner_history'][-1]}
        elif args.action == 'recover':
            if (state and state['status'] == 'released' and state['project'] == args.project
                    and args.manual_evidence and state.get('recovery', {}).get('by') == caller):
                prior = manual_evidence(repo, state, caller, args)
                recovery = state['recovery']
                if recovery.get('absence') != prior:
                    raise RuntimeError('previous recovery evidence does not match')
                existing = next((e for e in state.get('audit', []) if e.get('action') == 'recover'
                                 and e.get('actor') == caller and e.get('details', {}).get('absence') == prior), None)
                if not existing:
                    raise RuntimeError('previous recovery audit missing; inspect before retry')
                if not existing.get('delivered'):
                    deliver_event(repo, state, existing)
                print(json.dumps(state, ensure_ascii=False, indent=2))
                return
            if (not state or state['status'] != 'active' or state['project'] != args.project
                    or state['owner']['run'] == caller['run']
                    or any(state['owner'].get(k) != caller.get(k) for k in ('host', 'host_id'))
                    or datetime.fromisoformat(state['expires']) > datetime.now(timezone.utc)):
                raise RuntimeError('recovery requires an expired lease from a different Run on the same host')
            if args.manual_evidence:
                evidence = manual_evidence(repo, state, caller, args)
                workers = evidence['worker_check']
            else:
                workers = worker_evidence(state['owner']['run'])
                if state.get('reservation'):
                    evidence = reconcile_absent(repo, state, workers)
                else:
                    if pending(repo):
                        raise RuntimeError('unverified dispatch must be reconciled before recovery')
                    evidence = None
            state['status'] = 'released'
            state['released'] = datetime.now(timezone.utc).isoformat()
            state['config_at_release'] = list(fingerprint())
            state['remaining_worktrees'] = len(records(repo))
            details = {'previous_owner': state['owner'], 'workers': workers, 'absence': evidence,
                       'remaining_worktrees': state['remaining_worktrees']}
            state['recovery'] = {'by': caller, 'at': state['released'], **details}
        elif args.action == 'reconcile':
            if not state or state['status'] != 'active' or state['project'] != args.project or state['owner'] != caller:
                raise RuntimeError('only the owning Run may reconcile its lease')
            reservation = state.get('reservation')
            if args.manual_evidence:
                if not reservation and not pending(repo) and not args.dispatch_sha256:
                    raise RuntimeError('no pending dispatch or reservation to reconcile')
                details = {'manual_evidence': manual_evidence(repo, state, caller, args)}
                existing = next((e for e in state.get('audit', []) if e.get('action') == 'reconcile'
                                 and e.get('actor') == caller and e.get('details') == details), None)
                if existing:
                    if not existing.get('delivered'):
                        deliver_event(repo, state, existing)
                else:
                    record_decision(repo, state, caller, 'reconcile', details)
                print(json.dumps(state, ensure_ascii=False, indent=2))
                return
            if not reservation:
                raise RuntimeError('no capacity reservation requires reconciliation')
            if args.absent:
                workers = worker_evidence(state['owner']['run'])
                details = {'absence': reconcile_absent(repo, state, workers)}
            else:
                details = None
            if details is not None:
                record_decision(repo, state, caller, 'reconcile', details)
                print(json.dumps(state, ensure_ascii=False, indent=2))
                return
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
            state.setdefault('completed', []).append({'reservation': reservation, 'path': path})
            state['reservation'] = None
            details = {'path': path, 'reservation': reservation}
        else:
            if not state or state['status'] != 'active' or state['project'] != args.project or state['owner'] != caller:
                raise RuntimeError('only the owning Run may release its active lease')
            if state.get('reservation') is not None or pending(repo):
                raise RuntimeError('unverified creation must be reconciled before release')
            state['status'] = 'released'
            state['released'] = datetime.now(timezone.utc).isoformat()
            state['config_at_release'] = list(fingerprint())
            state['remaining_worktrees'] = len(records(repo))
            details = {'remaining_worktrees': state['remaining_worktrees'],
                       'config_at_release': state['config_at_release']}
        record_decision(repo, state, caller, args.action, details)
        print(json.dumps(state, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print('ERROR: ' + str(exc), file=sys.stderr)
        sys.exit(1)
