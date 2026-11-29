#!/usr/bin/env python3
"""My Book TCC-safe vault mirror, cold-data offload, and log rotation; stdlib only."""
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from xml.parsers.expat import ExpatError

HOME = Path.home()
STATE = HOME / '.local/state/worktree-keeper'

MYBOOK_MOUNT = Path('/Volumes/My Book')
MYBOOK_UUID = '5AD9F7FD-0CC2-31D8-BE17-221D9C5686AE'
VAULT_DIR = 'Studio-Vault/git-mirrors'
ARCHIVE_DIR = 'Studio-Archive'
TCC_TIMEOUT = 20

HF_CACHE_DIR = HOME / '.cache/huggingface'
GIB = 1024 ** 3
_HASH_CHUNK = 1024 * 1024

DEFAULT_OFFLOAD_SOURCES: dict[str, Path] = {
    'codex-sessions': HOME / '.codex/sessions',
    'codex-images': HOME / '.codex/generated_images',
    'gemini-brain': HOME / '.gemini/antigravity-cli/brain',
    'claude-projects': HOME / '.claude/projects',
    'hyperframes-cache': HOME / '.cache/hyperframes',
}

_ISMOUNT_SCRIPT = (
    'import os, sys; '
    'p = sys.argv[1]; '
    'sys.exit(0 if os.path.ismount(p) else 1)'
)

_PROBE_SCRIPT = """
import os, sys
from pathlib import Path

mount = Path(sys.argv[1])
if mount.is_symlink() or not mount.is_dir():
    sys.stderr.write('mount path missing or not a directory\\n')
    sys.exit(2)

vault = mount / 'Studio-Vault'
vault.mkdir(parents=True, exist_ok=True)
probe = mount / f'.keeper-probe-{os.getpid()}'
try:
    probe.write_text('ok\\n', encoding='utf-8')
    data = probe.read_text(encoding='utf-8')
    if data != 'ok\\n':
        sys.stderr.write('probe readback mismatch\\n')
        sys.exit(3)
finally:
    try:
        probe.unlink()
    except FileNotFoundError:
        pass
""".strip()


def _iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.tmp-', suffix='.json', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, sort_keys=True) + '\n'
    with path.open('a', encoding='utf-8') as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


def _run_subprocess(
    argv: list[str],
    *,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    timeout: float = TCC_TIMEOUT,
) -> tuple[int, bytes, str, bool]:
    """Run subprocess with bounded timeout. Returns (rc, stdout, stderr, timed_out)."""
    try:
        proc = subprocess.run(
            [str(a) for a in argv],
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr.decode('utf-8', 'replace').strip(), False
    except subprocess.TimeoutExpired as exc:
        return 124, b'', f'timed out after {timeout}s: {exc}', True
    except OSError as exc:
        return 125, b'', str(exc), False


def _git(repo: Path | str, *args: str, timeout: float = 180) -> tuple[int, bytes, str, bool]:
    env = os.environ.copy()
    env['GIT_OPTIONAL_LOCKS'] = '0'
    return _run_subprocess(
        ['git', '--no-optional-locks', '-C', str(repo), *args],
        env=env,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# A. TCC-Safe My Book Guard
# ---------------------------------------------------------------------------

def verify_mybook_ready(
    mount: Path | str = MYBOOK_MOUNT,
    expected_uuid: str = MYBOOK_UUID,
    timeout: float = TCC_TIMEOUT,
    require_mount: bool = True,
) -> tuple[bool, str]:
    """Verify My Book mount, VolumeUUID, and bounded writeability without TCC hangs."""
    mount_path = Path(mount)
    mount_str = str(mount_path)

    if require_mount:
        rc, _, err, timed_out = _run_subprocess(
            [sys.executable, '-c', _ISMOUNT_SCRIPT, mount_str],
            timeout=timeout,
        )
        if timed_out:
            return False, f'mount check timed out after {timeout}s: {mount_str}'
        if rc != 0:
            detail = f' ({err})' if err else ''
            return False, f'not mounted: {mount_str}{detail}'

        rc, out, err, timed_out = _run_subprocess(
            ['diskutil', 'info', '-plist', mount_str],
            timeout=timeout,
        )
        if timed_out:
            return False, f'diskutil info timed out after {timeout}s'
        if rc != 0:
            return False, f'diskutil info failed (rc={rc}): {err or "unknown error"}'

        try:
            info = plistlib.loads(out)
        except (plistlib.InvalidFileException, ValueError, ExpatError) as exc:
            return False, f'invalid diskutil plist output: {exc}'

        if not isinstance(info, dict):
            return False, 'unexpected diskutil plist structure'

        vol_uuid = str(info.get('VolumeUUID', '')).strip()
        mount_point = str(info.get('MountPoint', '')).strip()

        if expected_uuid and vol_uuid.upper() != str(expected_uuid).upper():
            return (
                False,
                f'VolumeUUID mismatch: expected {expected_uuid}, got {vol_uuid or "<missing>"}',
            )
        if os.path.normpath(mount_point) != os.path.normpath(mount_str):
            return (
                False,
                f'MountPoint mismatch: expected {mount_str}, got {mount_point or "<missing>"}',
            )

    rc, _, err, timed_out = _run_subprocess(
        [sys.executable, '-c', _PROBE_SCRIPT, mount_str],
        timeout=timeout,
    )
    if timed_out:
        return False, f'writeability probe timed out after {timeout}s (possible TCC hang)'
    if rc != 0:
        return False, f'writeability probe failed (rc={rc}): {err or "unknown error"}'

    return True, 'ok'


# ---------------------------------------------------------------------------
# B. Incremental Git Vault Mirror
# ---------------------------------------------------------------------------

def mirror_target_for(repo: Path | str, mount: Path | str = MYBOOK_MOUNT) -> Path:
    resolved = Path(repo).resolve()
    sha8 = hashlib.sha256(str(resolved).encode('utf-8')).hexdigest()[:8]
    return Path(mount) / VAULT_DIR / f'{resolved.name}-{sha8}.git'


def _inspect_source_repo(repo_path: Path, timeout: float = 60) -> dict:
    info: dict = {
        'source': str(repo_path),
        'ok': False,
        'head': None,
        'ref_counts': {'heads': 0, 'tags': 0, 'wip': 0},
        'ref_count': 0,
        'error': None,
    }
    if repo_path.is_symlink():
        info['error'] = 'source repo is a symlink'
        return info
    if not repo_path.is_dir():
        info['error'] = 'source repo directory does not exist'
        return info

    resolved = repo_path.resolve()
    info['resolved_source'] = str(resolved)

    rc, _, err, timed_out = _git(resolved, 'rev-parse', '--git-dir', timeout=timeout)
    if timed_out or rc != 0:
        info['error'] = err or f'not a git repository (rc={rc})'
        return info

    rc_head, out_head, _, _ = _git(resolved, 'rev-parse', '--verify', 'HEAD', timeout=timeout)
    if rc_head == 0:
        info['head'] = out_head.decode('utf-8', 'replace').strip() or None

    rc_refs, out_refs, err_refs, timed_out_refs = _git(
        resolved,
        'for-each-ref',
        '--format=%(refname)',
        'refs/heads',
        'refs/tags',
        'refs/wip',
        timeout=timeout,
    )
    if timed_out_refs or rc_refs != 0:
        info['error'] = err_refs or f'failed to list refs (rc={rc_refs})'
        return info

    heads = tags = wip = 0
    for line in out_refs.decode('utf-8', 'replace').splitlines():
        if line.startswith('refs/heads/'):
            heads += 1
        elif line.startswith('refs/tags/'):
            tags += 1
        elif line.startswith('refs/wip/'):
            wip += 1

    info['ref_counts'] = {'heads': heads, 'tags': tags, 'wip': wip}
    info['ref_count'] = heads + tags + wip
    info['ok'] = True
    return info


def run_mirror(
    repos: list[Path | str] | tuple[Path | str, ...],
    mount: Path | str = MYBOOK_MOUNT,
    state_dir: Path | str = STATE,
    expected_uuid: str = MYBOOK_UUID,
    dry_run: bool = True,
    verify: bool = False,
    require_mount: bool = True,
    timeout: float = 180,
) -> dict:
    """Incrementally mirror git repositories into bare mirrors on My Book."""
    mount_path = Path(mount)
    state_path = Path(state_dir)
    vault_path = mount_path / VAULT_DIR

    result: dict = {
        'ok': True,
        'timestamp': _iso_now(),
        'dry_run': bool(dry_run),
        'verify': bool(verify),
        'mount': str(mount_path),
        'vault_dir': str(vault_path),
        'reason': None,
        'repos': [],
        'total_repos': len(repos),
        'succeeded': 0,
        'failed': 0,
    }

    if not dry_run:
        ready, reason = verify_mybook_ready(
            mount=mount_path,
            expected_uuid=expected_uuid,
            timeout=min(TCC_TIMEOUT, timeout),
            require_mount=require_mount,
        )
        if not ready:
            result['ok'] = False
            result['reason'] = reason
            _atomic_json(state_path / 'mirror-latest.json', result)
            return result
        vault_path.mkdir(parents=True, exist_ok=True)

    refspecs = [
        '+refs/heads/*:refs/heads/*',
        '+refs/tags/*:refs/tags/*',
        '+refs/wip/*:refs/wip/*',
    ]

    for raw_repo in repos:
        repo_path = Path(raw_repo)
        inspected = _inspect_source_repo(repo_path, timeout=min(60, timeout))
        if not inspected['ok']:
            entry = {
                'source': str(repo_path),
                'mirror_dir': None,
                'head': None,
                'ref_counts': inspected['ref_counts'],
                'ref_count': 0,
                'action': 'error',
                'ok': False,
                'error': inspected['error'],
                'verify': None,
            }
            result['repos'].append(entry)
            result['failed'] += 1
            result['ok'] = False
            continue

        resolved_src = Path(inspected['resolved_source'])
        target = mirror_target_for(resolved_src, mount=mount_path)
        entry = {
            'source': str(resolved_src),
            'mirror_dir': str(target),
            'head': inspected['head'],
            'ref_counts': inspected['ref_counts'],
            'ref_count': inspected['ref_count'],
            'action': 'planned' if dry_run else ('updated' if target.exists() else 'created'),
            'ok': True,
            'error': None,
            'verify': None,
        }

        if dry_run:
            result['repos'].append(entry)
            result['succeeded'] += 1
            continue

        if not target.exists():
            rc_init, _, err_init, timed_out_init = _run_subprocess(
                ['git', 'init', '--bare', str(target)],
                timeout=timeout,
            )
            if timed_out_init or rc_init != 0:
                entry['ok'] = False
                entry['action'] = 'error'
                entry['error'] = f'git init --bare failed (rc={rc_init}): {err_init}'
                result['repos'].append(entry)
                result['failed'] += 1
                result['ok'] = False
                continue

        rc_fetch, _, err_fetch, timed_out_fetch = _git(
            target,
            'fetch',
            '--prune',
            str(resolved_src),
            *refspecs,
            timeout=timeout,
        )
        if timed_out_fetch or rc_fetch != 0:
            entry['ok'] = False
            entry['action'] = 'error'
            entry['error'] = f'git fetch --prune failed (rc={rc_fetch}): {err_fetch}'
            result['repos'].append(entry)
            result['failed'] += 1
            result['ok'] = False
            continue

        if verify:
            rc_fsck, _, err_fsck, timed_out_fsck = _git(
                target,
                'fsck',
                '--connectivity-only',
                '--no-dangling',
                timeout=timeout,
            )
            fsck_ok = (not timed_out_fsck) and (rc_fsck == 0)
            entry['verify'] = {
                'ok': fsck_ok,
                'returncode': rc_fsck,
                'stderr': err_fsck,
            }
            if not fsck_ok:
                entry['ok'] = False
                entry['error'] = f'git fsck failed (rc={rc_fsck}): {err_fsck}'
                result['repos'].append(entry)
                result['failed'] += 1
                result['ok'] = False
                continue

        result['repos'].append(entry)
        result['succeeded'] += 1

    _atomic_json(state_path / 'mirror-latest.json', result)
    if not dry_run:
        _atomic_json(mount_path / 'Studio-Vault' / 'MIRROR-STATUS.json', result)

    return result


# ---------------------------------------------------------------------------
# C. Cold-Data Offload Engine (Jake Option 2-A)
# ---------------------------------------------------------------------------

def _sha256_file(path: Path) -> tuple[int, str]:
    """Return (byte_size, sha256_hexdigest) for a regular file."""
    h = hashlib.sha256()
    total = 0
    with path.open('rb') as f:
        while True:
            chunk = f.read(_HASH_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            h.update(chunk)
    return total, h.hexdigest()


def _check_lsof(path: Path, is_dir: bool, timeout: float = TCC_TIMEOUT) -> tuple[bool, str]:
    """Return (is_safe_not_in_use, reason). Safe only if lsof exits 1 with empty stdout/stderr."""
    cmd = ['lsof', '+D', str(path)] if is_dir else ['lsof', '--', str(path)]
    rc, out, err, timed_out = _run_subprocess(cmd, timeout=timeout)
    if timed_out:
        return False, 'in_use_or_lsof_error'
    if rc == 1 and not out.strip() and not err.strip():
        return True, 'ok'
    return False, 'in_use_or_lsof_error'


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _dir_is_non_empty(path: Path) -> bool:
    try:
        next(path.iterdir())
        return True
    except StopIteration:
        return False


def _scan_item_stats(item: Path) -> tuple[float, int, int, list[str], list[str]]:
    """Return (newest_mtime, file_count, total_bytes, skipped_symlinks, special_entries) without following symlinks."""
    st = os.lstat(item)
    if stat.S_ISLNK(st.st_mode):
        return st.st_mtime, 0, 0, [item.name], []
    if not stat.S_ISDIR(st.st_mode):
        if stat.S_ISREG(st.st_mode):
            return st.st_mtime, 1, st.st_size, [], []
        return st.st_mtime, 0, 0, [], [item.name]

    newest: float | None = None
    file_count = 0
    total_bytes = 0
    skipped_symlinks: list[str] = []
    special_entries: list[str] = []

    for dirpath, dirnames, filenames in os.walk(item, followlinks=False, onerror=_raise_walk_error):
        dp = Path(dirpath)
        keep_dirs: list[str] = []
        for dname in dirnames:
            dpath = dp / dname
            dst = os.lstat(dpath)
            if stat.S_ISLNK(dst.st_mode):
                skipped_symlinks.append(str(dpath.relative_to(item)))
            elif stat.S_ISDIR(dst.st_mode):
                keep_dirs.append(dname)
            else:
                special_entries.append(str(dpath.relative_to(item)))
        dirnames[:] = keep_dirs

        for fname in filenames:
            fpath = dp / fname
            fst = os.lstat(fpath)
            if stat.S_ISLNK(fst.st_mode):
                skipped_symlinks.append(str(fpath.relative_to(item)))
                continue
            if not stat.S_ISREG(fst.st_mode):
                special_entries.append(str(fpath.relative_to(item)))
                continue
            file_count += 1
            total_bytes += fst.st_size
            if newest is None or fst.st_mtime > newest:
                newest = fst.st_mtime

    if newest is None:
        newest = st.st_mtime
    return newest, file_count, total_bytes, skipped_symlinks, special_entries


def _discover_category_items(category: str, root: Path) -> tuple[list[tuple[Path, Path]], list[dict]]:
    """Return ([(item_path, rel_path), ...], skipped_list) without following symlinks."""
    items: list[tuple[Path, Path]] = []
    skipped: list[dict] = []

    if root.is_symlink():
        skipped.append({'path': str(root), 'skipped_reason': 'symlink_root'})
        return items, skipped
    if not root.is_dir():
        return items, skipped

    if category == 'claude-projects':
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dp = Path(dirpath)
            keep_dirs: list[str] = []
            for dname in sorted(dirnames):
                dpath = dp / dname
                if dpath.is_symlink():
                    skipped.append({'path': str(dpath), 'skipped_reason': 'symlink'})
                else:
                    keep_dirs.append(dname)
            dirnames[:] = keep_dirs

            # Only target .jsonl files inside project subdirs (not directly in root unless inside a subdir)
            if dp == root:
                continue
            for fname in sorted(filenames):
                fpath = dp / fname
                if fpath.is_symlink():
                    skipped.append({'path': str(fpath), 'skipped_reason': 'symlink'})
                    continue
                if fname.endswith('.jsonl') and fpath.is_file():
                    items.append((fpath, fpath.relative_to(root)))
        return items, skipped

    if category == 'codex-sessions':
        for entry in sorted(root.iterdir(), key=lambda p: p.name):
            if entry.is_symlink():
                skipped.append({'path': str(entry), 'skipped_reason': 'symlink'})
                continue
            if entry.is_dir() and re.fullmatch(r'\d{4}', entry.name):
                try:
                    month_entries = sorted(entry.iterdir(), key=lambda p: p.name)
                except OSError as exc:
                    skipped.append({'path': str(entry), 'skipped_reason': 'scan_error', 'error': str(exc)})
                    continue
                for month_entry in month_entries:
                    if month_entry.is_symlink():
                        skipped.append({'path': str(month_entry), 'skipped_reason': 'symlink'})
                        continue
                    if month_entry.is_dir() and re.fullmatch(r'\d{2}', month_entry.name):
                        try:
                            day_entries = sorted(month_entry.iterdir(), key=lambda p: p.name)
                        except OSError as exc:
                            skipped.append({'path': str(month_entry), 'skipped_reason': 'scan_error', 'error': str(exc)})
                            continue
                        for day_entry in day_entries:
                            if day_entry.is_symlink():
                                skipped.append({'path': str(day_entry), 'skipped_reason': 'symlink'})
                                continue
                            if day_entry.is_dir() or day_entry.is_file():
                                items.append((day_entry, day_entry.relative_to(root)))
                    elif month_entry.is_dir() or month_entry.is_file():
                        items.append((month_entry, month_entry.relative_to(root)))
                continue
            if entry.is_dir() or entry.is_file():
                items.append((entry, Path(entry.name)))
        return items, skipped

    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.is_symlink():
            skipped.append({'path': str(entry), 'skipped_reason': 'symlink'})
            continue
        if category == 'gemini-brain':
            if entry.is_dir():
                items.append((entry, Path(entry.name)))
            continue
        if entry.is_dir() or entry.is_file():
            items.append((entry, Path(entry.name)))

    return items, skipped


def _is_active_item(item: Path, rel_path: Path, active_set: set[str]) -> bool:
    if not active_set:
        return False
    if item.name in active_set or item.stem in active_set:
        return True
    for part in rel_path.parts:
        if part in active_set or Path(part).stem in active_set:
            return True
    return False


def _dest_exists_non_empty(dest: Path) -> bool:
    if dest.is_symlink():
        return True
    if not dest.exists():
        return False
    if dest.is_file():
        return True
    if dest.is_dir():
        try:
            next(dest.iterdir())
            return True
        except StopIteration:
            return False
    return True


def _copy_item_preserving_metadata(src: Path, dst: Path) -> list[str]:
    """Copy file or directory tree preserving metadata; refuse symlinks or special files."""
    st = os.lstat(src)
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f'contains_symlink_or_special: {src}')
    if not stat.S_ISDIR(st.st_mode):
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f'contains_symlink_or_special: {src}')
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst, follow_symlinks=False)
        return []

    dst.mkdir(parents=True, exist_ok=True)
    dir_pairs: list[tuple[Path, Path]] = [(src, dst)]

    for dirpath, dirnames, filenames in os.walk(src, followlinks=False, onerror=_raise_walk_error):
        sp = Path(dirpath)
        rel = sp.relative_to(src)
        dp = dst if rel == Path('.') else dst / rel
        dp.mkdir(parents=True, exist_ok=True)

        keep_dirs: list[str] = []
        for dname in dirnames:
            child_s = sp / dname
            cst = os.lstat(child_s)
            if stat.S_ISLNK(cst.st_mode) or not stat.S_ISDIR(cst.st_mode):
                raise ValueError(f'contains_symlink_or_special: {child_s.relative_to(src)}')
            keep_dirs.append(dname)
            child_d = dp / dname
            child_d.mkdir(parents=True, exist_ok=True)
            dir_pairs.append((child_s, child_d))
        dirnames[:] = keep_dirs

        for fname in filenames:
            sf = sp / fname
            fst = os.lstat(sf)
            if stat.S_ISLNK(fst.st_mode) or not stat.S_ISREG(fst.st_mode):
                raise ValueError(f'contains_symlink_or_special: {sf.relative_to(src)}')
            shutil.copy2(sf, dp / fname, follow_symlinks=False)

    # Restore directory timestamps bottom-up while keeping directories writable for SHA256SUMS.
    for sp, dp in reversed(dir_pairs):
        try:
            st = os.lstat(sp)
            os.utime(dp, (st.st_atime, st.st_mtime))
        except OSError:
            pass

    return []


def _hash_tree(root: Path, is_dir: bool, exclude_root_name: str | None = None) -> dict[str, tuple[int, str]]:
    """Compute {rel_posix: (bytes, sha256)} for all regular files; fail on symlinks, special files, or walk errors."""
    if not is_dir:
        st = os.lstat(root)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f'contains_symlink_or_special: {root.name}')
        return {root.name: _sha256_file(root)}

    hashes: dict[str, tuple[int, str]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        dp = Path(dirpath)
        keep_dirs: list[str] = []
        for dname in sorted(dirnames):
            dpath = dp / dname
            dst = os.lstat(dpath)
            if stat.S_ISLNK(dst.st_mode) or not stat.S_ISDIR(dst.st_mode):
                raise ValueError(f'contains_symlink_or_special: {dpath.relative_to(root).as_posix()}')
            keep_dirs.append(dname)
        dirnames[:] = keep_dirs
        for fname in sorted(filenames):
            fpath = dp / fname
            fst = os.lstat(fpath)
            if stat.S_ISLNK(fst.st_mode) or not stat.S_ISREG(fst.st_mode):
                raise ValueError(f'contains_symlink_or_special: {fpath.relative_to(root).as_posix()}')
            rel_posix = fpath.relative_to(root).as_posix()
            if exclude_root_name and rel_posix == exclude_root_name:
                continue
            hashes[rel_posix] = _sha256_file(fpath)
    return hashes


def _write_sha256sums(sha_path: Path, entries: dict[str, tuple[int, str]], merge_existing: bool = False) -> None:
    sha_path.parent.mkdir(parents=True, exist_ok=True)
    merged: dict[str, str] = {}
    if merge_existing and sha_path.is_file() and not sha_path.is_symlink():
        for line in sha_path.read_text(encoding='utf-8').splitlines():
            parts = line.split('  ', 1)
            if len(parts) == 2:
                merged[parts[1]] = parts[0]
    for rel_posix, (_, digest) in entries.items():
        merged[rel_posix] = digest

    fd, tmp_name = tempfile.mkstemp(prefix='.tmp-sha-', dir=str(sha_path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            for rel_posix in sorted(merged):
                f.write(f'{merged[rel_posix]}  {rel_posix}\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, sha_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _inspect_hf_link_plan(hf_path: Path, mount: Path) -> dict:
    """Read-only inspection of ~/.cache/huggingface with migration recommendation."""
    plan: dict = {
        'action': 'read_only_plan',
        'source': str(hf_path),
        'recommended_target': str(mount / ARCHIVE_DIR / 'hf-cache'),
        'exists': False,
        'is_symlink': False,
        'symlink_target': None,
        'files': 0,
        'bytes': 0,
        'gib': 0.0,
        'steps': [
            'Verify My Book mount and UUID via verify_mybook_ready().',
            f'Copy {hf_path} to {mount / ARCHIVE_DIR / "hf-cache"} with checksum verification.',
            'Switch via HF_HOME env var or atomic symlink swap only when no ML job is running.',
        ],
    }
    if hf_path.is_symlink():
        plan['exists'] = True
        plan['is_symlink'] = True
        try:
            plan['symlink_target'] = str(os.readlink(hf_path))
        except OSError:
            plan['symlink_target'] = None
        return plan
    if not hf_path.exists():
        return plan

    plan['exists'] = True
    _, file_count, total_bytes, _, _ = _scan_item_stats(hf_path)
    plan['files'] = file_count
    plan['bytes'] = total_bytes
    plan['gib'] = round(total_bytes / GIB, 4)
    return plan


def _remove_verified_source(item: Path, allowed_root: Path) -> None:
    if item.is_symlink():
        raise ValueError(f'refusing to remove symlink: {item}')
    resolved_root = allowed_root.resolve()
    resolved_item = item.resolve()
    if resolved_item == resolved_root or not resolved_item.is_relative_to(resolved_root):
        raise ValueError(f'source path escapes allowed root: {resolved_item} not inside {resolved_root}')
    if item.is_dir():
        shutil.rmtree(item)
    else:
        item.unlink()


def run_offload(
    sources: dict[str, Path | str] | None = None,
    mount: Path | str = MYBOOK_MOUNT,
    state_dir: Path | str = STATE,
    expected_uuid: str = MYBOOK_UUID,
    days: int = 14,
    dry_run: bool = True,
    apply: bool = False,
    hf_link_plan: bool = False,
    active_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    require_mount: bool = True,
    lsof_check: bool = True,
) -> dict:
    """Plan or execute zero-data-loss cold-data offload to My Book Studio-Archive."""
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        raise ValueError(f'days must be >= 1, got {days!r}')
    mount_path = Path(mount)
    state_path = Path(state_dir)
    effective_apply = bool(apply and not dry_run)
    source_map = {
        cat: Path(p)
        for cat, p in (DEFAULT_OFFLOAD_SOURCES if sources is None else sources).items()
    }

    active_set: set[str] = {str(x) for x in (active_ids or ()) if x}
    env_conv = os.environ.get('ANTIGRAVITY_CONVERSATION_ID')
    if env_conv:
        active_set.add(env_conv)

    now_ts = time.time()
    result: dict = {
        'ok': True,
        'timestamp': _iso_now(),
        'dry_run': not effective_apply,
        'apply': effective_apply,
        'days': days,
        'mount': str(mount_path),
        'archive_root': str(mount_path / ARCHIVE_DIR / 'agent-cold'),
        'reason': None,
        'categories': {},
        'total_candidates': 0,
        'total_files': 0,
        'total_bytes': 0,
        'total_gib': 0.0,
        'total_offloaded': 0,
        'total_skipped': 0,
        'total_failed': 0,
    }

    if hf_link_plan:
        result['hf_link_plan'] = _inspect_hf_link_plan(HF_CACHE_DIR, mount_path)

    if effective_apply:
        ready, reason = verify_mybook_ready(
            mount=mount_path,
            expected_uuid=expected_uuid,
            timeout=TCC_TIMEOUT,
            require_mount=require_mount,
        )
        if not ready:
            result['ok'] = False
            result['reason'] = reason
            _atomic_json(state_path / 'offload-latest.json', result)
            return result

    archive_manifest = mount_path / ARCHIVE_DIR / 'OFFLOAD-MANIFEST.jsonl'
    state_manifest = state_path / 'offload-manifest.jsonl'

    for category, root in source_map.items():
        cat_info: dict = {
            'root': str(root),
            'exists': root.is_dir() and not root.is_symlink(),
            'candidates': [],
            'candidate_count': 0,
            'eligible_files': 0,
            'eligible_bytes': 0,
            'eligible_gib': 0.0,
            'skipped': [],
            'offloaded': [],
            'failed': [],
        }

        discovered, pre_skipped = _discover_category_items(category, root)
        cat_info['skipped'].extend(pre_skipped)

        for item, rel_path in discovered:
            if item.is_symlink():
                cat_info['skipped'].append({'path': str(item), 'skipped_reason': 'symlink'})
                continue

            if _is_active_item(item, rel_path, active_set):
                cat_info['skipped'].append({'path': str(item), 'skipped_reason': 'active_id'})
                continue

            try:
                is_dir = item.is_dir()
                newest_mtime, file_count, total_bytes, skipped_symlinks, special_entries = _scan_item_stats(item)
            except OSError as exc:
                cat_info['skipped'].append({
                    'path': str(item),
                    'skipped_reason': 'scan_error',
                    'error': str(exc),
                })
                continue

            if skipped_symlinks or special_entries:
                cat_info['skipped'].append({
                    'path': str(item),
                    'skipped_reason': 'contains_symlink_or_special',
                    'skipped_symlinks': skipped_symlinks,
                    'special_entries': special_entries,
                })
                continue

            age_days = (now_ts - newest_mtime) / 86400.0
            if age_days < days:
                cat_info['skipped'].append({
                    'path': str(item),
                    'skipped_reason': 'recent',
                    'age_days': round(age_days, 2),
                })
                continue

            if lsof_check:
                safe, lsof_reason = _check_lsof(item, is_dir=is_dir)
                if not safe:
                    cat_info['skipped'].append({
                        'path': str(item),
                        'skipped_reason': lsof_reason,
                    })
                    continue

            ym = dt.datetime.fromtimestamp(newest_mtime, tz=dt.timezone.utc).strftime('%Y-%m')
            dest = mount_path / ARCHIVE_DIR / 'agent-cold' / category / ym / rel_path

            candidate_rec: dict = {
                'source': str(item),
                'rel_path': rel_path.as_posix(),
                'destination': str(dest),
                'is_dir': is_dir,
                'files': file_count,
                'bytes': total_bytes,
                'gib': round(total_bytes / GIB, 6),
                'age_days': round(age_days, 2),
                'skipped_symlinks': skipped_symlinks,
            }

            if not effective_apply:
                cat_info['candidates'].append(candidate_rec)
                cat_info['candidate_count'] += 1
                cat_info['eligible_files'] += file_count
                cat_info['eligible_bytes'] += total_bytes
                continue

            # Apply path
            if _dest_exists_non_empty(dest):
                cat_info['skipped'].append({
                    'path': str(item),
                    'destination': str(dest),
                    'skipped_reason': 'dest_exists',
                })
                continue

            cat_info['candidates'].append(candidate_rec)
            cat_info['candidate_count'] += 1
            cat_info['eligible_files'] += file_count
            cat_info['eligible_bytes'] += total_bytes

            try:
                if is_dir and file_count == 0 and _dir_is_non_empty(item):
                    cat_info['failed'].append({
                        **candidate_rec,
                        'error': 'empty_hash_for_non_empty_dir',
                        'source_removed': False,
                    })
                    result['ok'] = False
                    continue

                _copy_item_preserving_metadata(item, dest)
                src_hashes = _hash_tree(item, is_dir=is_dir)
                dst_hashes = _hash_tree(dest, is_dir=is_dir)

                if is_dir and (file_count == 0 or not src_hashes) and _dir_is_non_empty(item):
                    cat_info['failed'].append({
                        **candidate_rec,
                        'error': 'empty_hash_for_non_empty_dir',
                        'source_removed': False,
                    })
                    result['ok'] = False
                    continue

                src_bytes = sum(sz for sz, _ in src_hashes.values())
                dst_bytes = sum(sz for sz, _ in dst_hashes.values())
                match = (
                    len(src_hashes) == len(dst_hashes)
                    and src_bytes == dst_bytes
                    and src_hashes == dst_hashes
                )
                if not match:
                    cat_info['failed'].append({
                        **candidate_rec,
                        'error': 'sha256_mismatch',
                        'source_removed': False,
                    })
                    result['ok'] = False
                    continue

                if is_dir:
                    sha_path = dest / 'SHA256SUMS'
                    _write_sha256sums(sha_path, dst_hashes, merge_existing=False)
                    try:
                        st_item = os.lstat(item)
                        os.utime(dest, (st_item.st_atime, st_item.st_mtime))
                    except OSError:
                        pass
                else:
                    sha_path = dest.parent / 'SHA256SUMS'
                    _write_sha256sums(sha_path, dst_hashes, merge_existing=True)

                manifest_entry = {
                    'timestamp': _iso_now(),
                    'category': category,
                    'source': str(item),
                    'destination': str(dest),
                    'files': len(dst_hashes),
                    'bytes': dst_bytes,
                    'sha256_manifest': str(sha_path),
                }
                _append_jsonl(archive_manifest, manifest_entry)
                _append_jsonl(state_manifest, manifest_entry)

                _remove_verified_source(item, root)

                cat_info['offloaded'].append({
                    **candidate_rec,
                    'files': len(dst_hashes),
                    'bytes': dst_bytes,
                    'sha256_manifest': str(sha_path),
                    'source_removed': True,
                })
            except Exception as exc:
                cat_info['failed'].append({
                    **candidate_rec,
                    'error': str(exc),
                    'source_removed': False,
                })
                result['ok'] = False

        cat_info['eligible_gib'] = round(cat_info['eligible_bytes'] / GIB, 4)
        result['categories'][category] = cat_info
        result['total_candidates'] += cat_info['candidate_count']
        result['total_files'] += cat_info['eligible_files']
        result['total_bytes'] += cat_info['eligible_bytes']
        result['total_offloaded'] += len(cat_info['offloaded'])
        result['total_skipped'] += len(cat_info['skipped'])
        result['total_failed'] += len(cat_info['failed'])

    result['total_gib'] = round(result['total_bytes'] / GIB, 4)
    _atomic_json(state_path / 'offload-latest.json', result)
    return result


# ---------------------------------------------------------------------------
# D. Log Rotation Helper
# ---------------------------------------------------------------------------

def _verify_gzip_archive(gz_path: Path, expected_bytes: int) -> bool:
    total = 0
    try:
        with gzip.open(gz_path, 'rb') as gz:
            while True:
                chunk = gz.read(_HASH_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
    except (OSError, EOFError, zlib.error):
        return False
    return total == expected_bytes


def rotate_log(
    log_path: Path | str,
    max_bytes: int = 20 * 1024 * 1024,
    keep: int = 14,
    now: dt.datetime | None = None,
) -> dict:
    """Compress log to .<YYYYMMDD-HHMMSS>.gz, verify, truncate in-place, and prune old archives."""
    if isinstance(keep, bool) or not isinstance(keep, int) or keep < 1:
        raise ValueError(f'keep must be >= 1, got {keep!r}')
    path = Path(log_path)
    if path.is_symlink() or not path.exists() or not path.is_file():
        return {
            'rotated': False,
            'reason': 'missing_or_not_file',
            'path': str(path),
        }

    st = path.stat()
    if st.st_size < max_bytes:
        return {
            'rotated': False,
            'reason': 'below_threshold',
            'path': str(path),
            'size_bytes': st.st_size,
            'max_bytes': max_bytes,
            'inode': st.st_ino,
        }

    ts_dt = now if now is not None else dt.datetime.now(dt.timezone.utc)
    stamp = ts_dt.strftime('%Y%m%d-%H%M%S')
    archive = path.parent / f'{path.name}.{stamp}.gz'
    suffix_idx = 1
    while archive.exists():
        archive = path.parent / f'{path.name}.{stamp}-{suffix_idx:02d}.gz'
        suffix_idx += 1

    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.gz.tmp', dir=str(path.parent))
    tmp_path = Path(tmp_name)
    copied_bytes = 0

    try:
        with os.fdopen(fd, 'wb') as raw_f, path.open('rb') as src_f:
            with gzip.GzipFile(filename='', mode='wb', fileobj=raw_f) as gz_f:
                while True:
                    chunk = src_f.read(_HASH_CHUNK)
                    if not chunk:
                        break
                    copied_bytes += len(chunk)
                    gz_f.write(chunk)
            raw_f.flush()
            os.fsync(raw_f.fileno())
        os.replace(tmp_path, archive)
    except Exception as exc:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        return {
            'rotated': False,
            'reason': f'compress_failed: {exc}',
            'path': str(path),
            'inode': st.st_ino,
        }

    if not _verify_gzip_archive(archive, copied_bytes):
        try:
            archive.unlink()
        except OSError:
            pass
        return {
            'rotated': False,
            'reason': 'gzip_verify_failed',
            'path': str(path),
            'inode': st.st_ino,
        }

    compressed_bytes = archive.stat().st_size

    # Truncate in-place to preserve inode for open launchd stdout redirection.
    with path.open('r+b') as f:
        f.truncate(0)
        f.flush()
        os.fsync(f.fileno())

    pattern = re.compile(r'^' + re.escape(path.name) + r'\.\d{8}-\d{6}(?:-\d+)?\.gz$')
    archives = sorted(
        (p for p in path.parent.iterdir() if p.is_file() and not p.is_symlink() and pattern.match(p.name)),
        key=lambda p: p.name,
    )

    pruned: list[str] = []
    if len(archives) > keep:
        to_prune = archives[:-keep]
        for old_arc in to_prune:
            old_arc.unlink()
            pruned.append(str(old_arc))
        remaining = len(archives) - len(to_prune)
    else:
        remaining = len(archives)

    new_st = path.stat()
    return {
        'rotated': True,
        'path': str(path),
        'archive': str(archive),
        'original_bytes': copied_bytes,
        'compressed_bytes': compressed_bytes,
        'inode': new_st.st_ino,
        'inode_preserved': new_st.st_ino == st.st_ino,
        'pruned': pruned,
        'kept': remaining,
    }
