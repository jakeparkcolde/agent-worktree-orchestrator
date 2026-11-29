from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mybook_lifecycle as ml


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ['git', '-C', str(repo), *args],
        check=True,
        capture_output=True,
    )
    return proc.stdout.decode('utf-8').strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, 'init', '-q', '-b', 'main')
    _git(repo, 'config', 'user.name', 'Test User')
    _git(repo, 'config', 'user.email', 'test@example.invalid')
    (repo / 'README.md').write_text('hello\n', encoding='utf-8')
    _git(repo, 'add', 'README.md')
    _git(repo, 'commit', '-qm', 'initial commit')
    return _git(repo, 'rev-parse', 'HEAD')


def _set_old(path: Path, days_ago: float) -> float:
    ts = time.time() - days_ago * 86400.0
    os.utime(path, (ts, ts))
    return ts


class VerifyMybookReadyTests(unittest.TestCase):
    def test_rejects_unmounted_path_without_creating_dir(self):
        with tempfile.TemporaryDirectory(prefix='keeper-mybook-unmounted-') as tmp:
            fake_mount = Path(tmp) / 'My Book'
            ok, reason = ml.verify_mybook_ready(mount=fake_mount, require_mount=True)
            self.assertFalse(ok)
            self.assertIn('not mounted', reason)
            self.assertFalse(fake_mount.exists())

    def test_rejects_uuid_mismatch(self):
        with tempfile.TemporaryDirectory(prefix='keeper-mybook-uuid-') as tmp:
            fake_mount = Path(tmp) / 'My Book'
            fake_mount.mkdir()
            plist_bytes = plistlib.dumps({
                'VolumeUUID': '00000000-1111-2222-3333-444444444444',
                'MountPoint': str(fake_mount),
            })

            def fake_run(argv, **kwargs):
                if argv[0] == sys.executable and 'ismount' in argv[2]:
                    return 0, b'', '', False
                if argv[0] == 'diskutil':
                    return 0, plist_bytes, '', False
                self.fail(f'probe should not run on UUID mismatch: {argv}')

            with mock.patch.object(ml, '_run_subprocess', side_effect=fake_run):
                ok, reason = ml.verify_mybook_ready(
                    mount=fake_mount,
                    expected_uuid=ml.MYBOOK_UUID,
                    require_mount=True,
                )
            self.assertFalse(ok)
            self.assertIn('UUID mismatch', reason)
            self.assertFalse((fake_mount / 'Studio-Vault').exists())

    def test_rejects_mountpoint_mismatch(self):
        with tempfile.TemporaryDirectory(prefix='keeper-mybook-mp-') as tmp:
            fake_mount = Path(tmp) / 'My Book'
            fake_mount.mkdir()
            plist_bytes = plistlib.dumps({
                'VolumeUUID': ml.MYBOOK_UUID,
                'MountPoint': '/Volumes/OtherDisk',
            })

            def fake_run(argv, **kwargs):
                if argv[0] == sys.executable and 'ismount' in argv[2]:
                    return 0, b'', '', False
                if argv[0] == 'diskutil':
                    return 0, plist_bytes, '', False
                self.fail(f'probe should not run on MountPoint mismatch: {argv}')

            with mock.patch.object(ml, '_run_subprocess', side_effect=fake_run):
                ok, reason = ml.verify_mybook_ready(
                    mount=fake_mount,
                    expected_uuid=ml.MYBOOK_UUID,
                    require_mount=True,
                )
            self.assertFalse(ok)
            self.assertIn('MountPoint mismatch', reason)

    def test_handles_diskutil_timeout_gracefully(self):
        with tempfile.TemporaryDirectory(prefix='keeper-mybook-timeout-') as tmp:
            fake_mount = Path(tmp) / 'My Book'
            fake_mount.mkdir()

            def fake_run(argv, **kwargs):
                if argv[0] == sys.executable and 'ismount' in argv[2]:
                    return 0, b'', '', False
                if argv[0] == 'diskutil':
                    return 124, b'', 'timed out', True
                return 0, b'', '', False

            with mock.patch.object(ml, '_run_subprocess', side_effect=fake_run):
                ok, reason = ml.verify_mybook_ready(mount=fake_mount, timeout=1, require_mount=True)
            self.assertFalse(ok)
            self.assertIn('timed out', reason)

    def test_handles_real_probe_subprocess_timeout_without_hanging(self):
        with tempfile.TemporaryDirectory(prefix='keeper-mybook-probe-to-') as tmp:
            fake_mount = Path(tmp) / 'My Book'
            fake_mount.mkdir()
            start = time.monotonic()
            with mock.patch.object(ml, '_PROBE_SCRIPT', 'import time; time.sleep(5)'):
                ok, reason = ml.verify_mybook_ready(mount=fake_mount, timeout=0.15, require_mount=False)
            elapsed = time.monotonic() - start
            self.assertFalse(ok)
            self.assertIn('timed out', reason)
            self.assertLess(elapsed, 2.0)

    def test_ready_with_matching_diskutil_and_clean_probe(self):
        with tempfile.TemporaryDirectory(prefix='keeper-mybook-ok-') as tmp:
            fake_mount = Path(tmp) / 'My Book'
            fake_mount.mkdir()
            plist_bytes = plistlib.dumps({
                'VolumeUUID': ml.MYBOOK_UUID.lower(),
                'MountPoint': str(fake_mount),
            })
            real_run = ml._run_subprocess

            def selective_run(argv, **kwargs):
                if argv[0] == sys.executable and 'ismount' in argv[2]:
                    return 0, b'', '', False
                if argv[0] == 'diskutil':
                    return 0, plist_bytes, '', False
                return real_run(argv, **kwargs)

            with mock.patch.object(ml, '_run_subprocess', side_effect=selective_run):
                ok, reason = ml.verify_mybook_ready(mount=fake_mount, require_mount=True)
            self.assertTrue(ok, reason)
            self.assertTrue((fake_mount / 'Studio-Vault').is_dir())
            leftovers = list(fake_mount.glob('.keeper-probe-*'))
            self.assertEqual(leftovers, [])


class RunMirrorTests(unittest.TestCase):
    def test_dry_run_makes_zero_writes_to_mount(self):
        with tempfile.TemporaryDirectory(prefix='keeper-mirror-dry-') as tmp:
            root = Path(tmp)
            repo = root / 'alpha'
            head = _init_repo(repo)
            _git(repo, 'checkout', '-qb', 'feat/demo')
            (repo / 'f.txt').write_text('feat\n', encoding='utf-8')
            _git(repo, 'add', 'f.txt')
            _git(repo, 'commit', '-qm', 'feat commit')
            _git(repo, 'checkout', '-q', 'main')
            _git(repo, 'tag', 'v1.0', head)
            _git(repo, 'update-ref', 'refs/wip/snap-1', head)

            mount = root / 'fake-mybook'
            mount.mkdir()
            state = root / 'state'

            res = ml.run_mirror([repo], mount=mount, state_dir=state, dry_run=True)
            self.assertTrue(res['ok'])
            self.assertTrue(res['dry_run'])
            self.assertEqual(res['succeeded'], 1)
            self.assertEqual(list(mount.iterdir()), [])
            entry = res['repos'][0]
            self.assertEqual(entry['head'], head)
            self.assertEqual(entry['ref_counts'], {'heads': 2, 'tags': 1, 'wip': 1})
            self.assertEqual(entry['ref_count'], 4)
            self.assertEqual(entry['action'], 'planned')
            self.assertTrue((state / 'mirror-latest.json').is_file())

    def test_apply_creates_incremental_mirror_with_wip_refs_and_fsck(self):
        with tempfile.TemporaryDirectory(prefix='keeper-mirror-apply-') as tmp:
            root = Path(tmp)
            repo = root / 'beta'
            head1 = _init_repo(repo)
            _git(repo, 'checkout', '-qb', 'feat/work')
            (repo / 'w.txt').write_text('work\n', encoding='utf-8')
            _git(repo, 'add', 'w.txt')
            _git(repo, 'commit', '-qm', 'work commit')
            feat_sha = _git(repo, 'rev-parse', 'HEAD')
            _git(repo, 'checkout', '-q', 'main')
            _git(repo, 'tag', 'v0.1', head1)
            _git(repo, 'update-ref', 'refs/wip/slot-a', feat_sha)

            mount = root / 'fake-mybook'
            mount.mkdir()
            state = root / 'state'

            res1 = ml.run_mirror(
                [repo],
                mount=mount,
                state_dir=state,
                dry_run=False,
                verify=True,
                require_mount=False,
            )
            self.assertTrue(res1['ok'], res1)
            self.assertEqual(res1['repos'][0]['action'], 'created')
            self.assertTrue(res1['repos'][0]['verify']['ok'])

            mirror_dir = Path(res1['repos'][0]['mirror_dir'])
            self.assertTrue(mirror_dir.is_dir())
            self.assertEqual(_git(mirror_dir, 'rev-parse', 'refs/heads/main'), head1)
            self.assertEqual(_git(mirror_dir, 'rev-parse', 'refs/heads/feat/work'), feat_sha)
            self.assertEqual(_git(mirror_dir, 'rev-parse', 'refs/tags/v0.1'), head1)
            self.assertEqual(_git(mirror_dir, 'rev-parse', 'refs/wip/slot-a'), feat_sha)
            self.assertTrue((mount / 'Studio-Vault' / 'MIRROR-STATUS.json').is_file())
            self.assertTrue((state / 'mirror-latest.json').is_file())
            self.assertEqual(_git(repo, 'status', '--porcelain'), '')

            # Incremental update: new commit on main, new wip ref, deleted feature branch
            (repo / 'README.md').write_text('hello v2\n', encoding='utf-8')
            _git(repo, 'add', 'README.md')
            _git(repo, 'commit', '-qm', 'second commit')
            head2 = _git(repo, 'rev-parse', 'HEAD')
            _git(repo, 'update-ref', 'refs/wip/slot-b', head2)
            _git(repo, 'branch', '-D', 'feat/work')

            res2 = ml.run_mirror(
                [repo],
                mount=mount,
                state_dir=state,
                dry_run=False,
                verify=True,
                require_mount=False,
            )
            self.assertTrue(res2['ok'], res2)
            self.assertEqual(res2['repos'][0]['action'], 'updated')
            self.assertTrue(res2['repos'][0]['verify']['ok'])
            self.assertEqual(_git(mirror_dir, 'rev-parse', 'refs/heads/main'), head2)
            self.assertEqual(_git(mirror_dir, 'rev-parse', 'refs/wip/slot-b'), head2)
            pruned_rc = subprocess.run(
                ['git', '-C', str(mirror_dir), 'show-ref', '--verify', '--quiet', 'refs/heads/feat/work']
            ).returncode
            self.assertNotEqual(pruned_rc, 0)
            self.assertEqual(_git(repo, 'rev-parse', 'HEAD'), head2)

    def test_apply_aborts_cleanly_when_mybook_not_ready(self):
        with tempfile.TemporaryDirectory(prefix='keeper-mirror-abort-') as tmp:
            root = Path(tmp)
            repo = root / 'gamma'
            _init_repo(repo)
            unmounted = root / 'unmounted-mybook'
            state = root / 'state'

            res = ml.run_mirror([repo], mount=unmounted, state_dir=state, dry_run=False, require_mount=True)
            self.assertFalse(res['ok'])
            self.assertIn('not mounted', res['reason'])
            self.assertFalse(unmounted.exists())


class RunOffloadTests(unittest.TestCase):
    def _build_fixture(self, root: Path):
        sources = {
            'codex-sessions': root / 'codex_sessions',
            'codex-images': root / 'codex_images',
            'gemini-brain': root / 'gemini_brain',
            'claude-projects': root / 'claude_projects',
            'hyperframes-cache': root / 'hf_cache',
        }
        for p in sources.values():
            p.mkdir(parents=True)

        # codex-sessions: old dir + recent dir + symlink
        cs_old = sources['codex-sessions'] / 'sess-old'
        cs_old.mkdir()
        f1 = cs_old / 'events.jsonl'
        f1.write_text('{"old":1}\n', encoding='utf-8')
        old_ts = _set_old(f1, 20)
        os.utime(cs_old, (old_ts, old_ts))

        cs_recent = sources['codex-sessions'] / 'sess-recent'
        cs_recent.mkdir()
        f2 = cs_recent / 'events.jsonl'
        f2.write_text('{"recent":1}\n', encoding='utf-8')
        _set_old(f2, 2)

        cs_link = sources['codex-sessions'] / 'sess-link'
        cs_link.symlink_to(cs_old)

        # codex-images: old file + recent file
        ci_old = sources['codex-images'] / 'old.png'
        ci_old.write_bytes(b'\x89PNG-OLD-DATA')
        _set_old(ci_old, 25)

        ci_recent = sources['codex-images'] / 'recent.png'
        ci_recent.write_bytes(b'\x89PNG-NEW-DATA')
        _set_old(ci_recent, 1)

        # gemini-brain: old conv + active conv + env-active conv + busy conv + dest-exists conv
        for name in ('conv-old', 'conv-active', 'conv-env-active', 'conv-busy', 'conv-exists'):
            d = sources['gemini-brain'] / name
            d.mkdir()
            f = d / 'artifact.md'
            f.write_text(f'# {name}\n', encoding='utf-8')
            ts = _set_old(f, 30)
            os.utime(d, (ts, ts))

        # claude-projects: old .jsonl, recent .jsonl, old settings.json, old active .jsonl
        proj = sources['claude-projects'] / 'proj-a'
        proj.mkdir()
        cp_old = proj / 'session-old.jsonl'
        cp_old.write_text('{"msg":"old"}\n', encoding='utf-8')
        _set_old(cp_old, 18)

        cp_recent = proj / 'session-recent.jsonl'
        cp_recent.write_text('{"msg":"recent"}\n', encoding='utf-8')
        _set_old(cp_recent, 3)

        cp_settings = proj / 'settings.json'
        cp_settings.write_text('{"keep":true}\n', encoding='utf-8')
        _set_old(cp_settings, 40)

        cp_active = proj / 'session-active.jsonl'
        cp_active.write_text('{"msg":"active"}\n', encoding='utf-8')
        _set_old(cp_active, 22)

        # hyperframes-cache: old dir + recent dir
        hf_old = sources['hyperframes-cache'] / 'build-old'
        hf_old.mkdir()
        hff = hf_old / 'chunk.bin'
        hff.write_bytes(b'0123456789' * 100)
        ts = _set_old(hff, 16)
        os.utime(hf_old, (ts, ts))

        hf_recent = sources['hyperframes-cache'] / 'build-recent'
        hf_recent.mkdir()
        hfr = hf_recent / 'chunk.bin'
        hfr.write_bytes(b'new-cache')
        _set_old(hfr, 5)

        return sources

    def test_dry_run_reports_eligible_vs_recent_without_moving(self):
        with tempfile.TemporaryDirectory(prefix='keeper-offload-dry-') as tmp:
            root = Path(tmp)
            sources = self._build_fixture(root)
            mount = root / 'fake-mybook'
            mount.mkdir()
            state = root / 'state'
            fake_hf = root / 'fake-huggingface'
            fake_hf.mkdir()
            (fake_hf / 'model.bin').write_bytes(b'x' * 2048)

            with mock.patch.object(ml, 'HF_CACHE_DIR', fake_hf):
                res = ml.run_offload(
                    sources=sources,
                    mount=mount,
                    state_dir=state,
                    days=14,
                    dry_run=True,
                    apply=False,
                    hf_link_plan=True,
                    active_ids={'conv-active', 'session-active'},
                    require_mount=False,
                    lsof_check=False,
                )

            self.assertTrue(res['ok'])
            self.assertTrue(res['dry_run'])
            self.assertFalse(res['apply'])
            self.assertEqual(list(mount.iterdir()), [])
            self.assertEqual(res['categories']['codex-sessions']['candidate_count'], 1)
            self.assertEqual(res['categories']['codex-images']['candidate_count'], 1)
            self.assertEqual(res['categories']['claude-projects']['candidate_count'], 1)
            self.assertEqual(res['categories']['hyperframes-cache']['candidate_count'], 1)
            self.assertEqual(res['hf_link_plan']['action'], 'read_only_plan')
            self.assertEqual(res['hf_link_plan']['bytes'], 2048)
            self.assertTrue((fake_hf / 'model.bin').is_file())
            # Nothing moved or deleted
            self.assertTrue((sources['codex-sessions'] / 'sess-old' / 'events.jsonl').is_file())
            self.assertTrue((sources['claude-projects'] / 'proj-a' / 'session-old.jsonl').is_file())
            self.assertTrue((sources['claude-projects'] / 'proj-a' / 'settings.json').is_file())

    def test_apply_verifies_sha256_writes_manifest_and_respects_guards(self):
        with tempfile.TemporaryDirectory(prefix='keeper-offload-apply-') as tmp:
            root = Path(tmp)
            sources = self._build_fixture(root)
            mount = root / 'fake-mybook'
            mount.mkdir()
            state = root / 'state'

            # Pre-populate dest_exists for gemini-brain/conv-exists
            exists_mtime = os.lstat(sources['gemini-brain'] / 'conv-exists' / 'artifact.md').st_mtime
            ym = dt.datetime.fromtimestamp(exists_mtime, tz=dt.timezone.utc).strftime('%Y-%m')
            existing_dest = mount / ml.ARCHIVE_DIR / 'agent-cold' / 'gemini-brain' / ym / 'conv-exists'
            existing_dest.mkdir(parents=True)
            sentinel = existing_dest / 'sentinel.txt'
            sentinel.write_text('DO NOT OVERWRITE\n', encoding='utf-8')

            def fake_lsof(path: Path, is_dir: bool, timeout: float = ml.TCC_TIMEOUT):
                if path.name == 'conv-busy':
                    return False, 'in_use_or_lsof_error'
                return True, 'ok'

            with mock.patch.object(ml, '_check_lsof', side_effect=fake_lsof), \
                 mock.patch.dict(os.environ, {'ANTIGRAVITY_CONVERSATION_ID': 'conv-env-active'}):
                res = ml.run_offload(
                    sources=sources,
                    mount=mount,
                    state_dir=state,
                    days=14,
                    dry_run=False,
                    apply=True,
                    active_ids={'conv-active', 'session-active'},
                    require_mount=False,
                    lsof_check=True,
                )

            self.assertTrue(res['ok'], res)
            self.assertFalse(res['dry_run'])
            self.assertTrue(res['apply'])
            self.assertEqual(res['total_offloaded'], 5)
            self.assertEqual(res['total_failed'], 0)

            # Eligible old items removed from source
            self.assertFalse((sources['codex-sessions'] / 'sess-old').exists())
            self.assertFalse((sources['codex-images'] / 'old.png').exists())
            self.assertFalse((sources['gemini-brain'] / 'conv-old').exists())
            self.assertFalse((sources['claude-projects'] / 'proj-a' / 'session-old.jsonl').exists())
            self.assertFalse((sources['hyperframes-cache'] / 'build-old').exists())

            # Recent, settings.json, active_ids, env active, lsof busy, dest_exists, symlinks ALL preserved
            self.assertTrue((sources['codex-sessions'] / 'sess-recent' / 'events.jsonl').is_file())
            self.assertTrue((sources['codex-sessions'] / 'sess-link').is_symlink())
            self.assertTrue((sources['codex-images'] / 'recent.png').is_file())
            self.assertTrue((sources['gemini-brain'] / 'conv-active' / 'artifact.md').is_file())
            self.assertTrue((sources['gemini-brain'] / 'conv-env-active' / 'artifact.md').is_file())
            self.assertTrue((sources['gemini-brain'] / 'conv-busy' / 'artifact.md').is_file())
            self.assertTrue((sources['gemini-brain'] / 'conv-exists' / 'artifact.md').is_file())
            self.assertEqual(sentinel.read_text(encoding='utf-8'), 'DO NOT OVERWRITE\n')
            self.assertTrue((sources['claude-projects'] / 'proj-a' / 'session-recent.jsonl').is_file())
            self.assertTrue((sources['claude-projects'] / 'proj-a' / 'settings.json').is_file())
            self.assertTrue((sources['claude-projects'] / 'proj-a' / 'session-active.jsonl').is_file())
            self.assertTrue((sources['hyperframes-cache'] / 'build-recent' / 'chunk.bin').is_file())

            # Verify skipped reasons recorded
            gb_skips = {Path(s['path']).name: s['skipped_reason'] for s in res['categories']['gemini-brain']['skipped']}
            self.assertEqual(gb_skips['conv-active'], 'active_id')
            self.assertEqual(gb_skips['conv-env-active'], 'active_id')
            self.assertEqual(gb_skips['conv-busy'], 'in_use_or_lsof_error')
            self.assertEqual(gb_skips['conv-exists'], 'dest_exists')

            # Verify SHA256SUMS and manifests
            archive_manifest = mount / ml.ARCHIVE_DIR / 'OFFLOAD-MANIFEST.jsonl'
            state_manifest = state / 'offload-manifest.jsonl'
            self.assertTrue(archive_manifest.is_file())
            self.assertTrue(state_manifest.is_file())

            archive_lines = [json.loads(l) for l in archive_manifest.read_text(encoding='utf-8').splitlines()]
            state_lines = [json.loads(l) for l in state_manifest.read_text(encoding='utf-8').splitlines()]
            self.assertEqual(len(archive_lines), 5)
            self.assertEqual(len(state_lines), 5)

            for rec in archive_lines:
                dest = Path(rec['destination'])
                sha_file = Path(rec['sha256_manifest'])
                self.assertTrue(dest.exists())
                self.assertTrue(sha_file.is_file())
                lines = [l for l in sha_file.read_text(encoding='utf-8').splitlines() if l.strip()]
                self.assertGreaterEqual(len(lines), 1)
                for line in lines:
                    digest, rel = line.split('  ', 1)
                    target_file = (dest / rel) if dest.is_dir() else (dest.parent / rel)
                    self.assertEqual(hashlib.sha256(target_file.read_bytes()).hexdigest(), digest)

    def test_corrupt_copy_does_not_delete_source(self):
        with tempfile.TemporaryDirectory(prefix='keeper-offload-corrupt-') as tmp:
            root = Path(tmp)
            src_root = root / 'codex_images'
            src_root.mkdir()
            old_img = src_root / 'precious.png'
            old_img.write_bytes(b'PRECIOUS-DATA')
            _set_old(old_img, 20)

            mount = root / 'fake-mybook'
            mount.mkdir()
            state = root / 'state'

            real_sha = ml._sha256_file

            def corrupt_dest_sha(path: Path):
                size, digest = real_sha(path)
                if str(mount) in str(path):
                    return size, '0' * 64
                return size, digest

            with mock.patch.object(ml, '_sha256_file', side_effect=corrupt_dest_sha):
                res = ml.run_offload(
                    sources={'codex-images': src_root},
                    mount=mount,
                    state_dir=state,
                    days=14,
                    dry_run=False,
                    apply=True,
                    require_mount=False,
                    lsof_check=False,
                )

            self.assertFalse(res['ok'])
            self.assertEqual(res['total_offloaded'], 0)
            self.assertEqual(res['total_failed'], 1)
            self.assertEqual(res['categories']['codex-images']['failed'][0]['error'], 'sha256_mismatch')
            self.assertFalse(res['categories']['codex-images']['failed'][0]['source_removed'])
            # Original source MUST remain completely intact!
            self.assertTrue(old_img.is_file())
            self.assertEqual(old_img.read_bytes(), b'PRECIOUS-DATA')
            self.assertFalse((mount / ml.ARCHIVE_DIR / 'OFFLOAD-MANIFEST.jsonl').exists())

    def test_real_lsof_skips_currently_open_file(self):
        with tempfile.TemporaryDirectory(prefix='keeper-offload-lsof-') as tmp:
            root = Path(tmp)
            src_root = root / 'codex_images'
            src_root.mkdir()
            open_file = src_root / 'open.png'
            open_file.write_bytes(b'OPEN-BY-PROCESS')
            _set_old(open_file, 20)

            mount = root / 'fake-mybook'
            mount.mkdir()
            state = root / 'state'

            with open_file.open('rb'):
                res = ml.run_offload(
                    sources={'codex-images': src_root},
                    mount=mount,
                    state_dir=state,
                    days=14,
                    dry_run=False,
                    apply=True,
                    require_mount=False,
                    lsof_check=True,
                )

            self.assertTrue(res['ok'])
            self.assertEqual(res['total_offloaded'], 0)
            self.assertEqual(
                res['categories']['codex-images']['skipped'][0]['skipped_reason'],
                'in_use_or_lsof_error',
            )
            self.assertTrue(open_file.is_file())

    def test_apply_aborts_when_mybook_not_ready(self):
        with tempfile.TemporaryDirectory(prefix='keeper-offload-abort-') as tmp:
            root = Path(tmp)
            src_root = root / 'codex_images'
            src_root.mkdir()
            old_img = src_root / 'old.png'
            old_img.write_bytes(b'KEEP')
            _set_old(old_img, 20)

            unmounted = root / 'unmounted'
            state = root / 'state'

            res = ml.run_offload(
                sources={'codex-images': src_root},
                mount=unmounted,
                state_dir=state,
                days=14,
                dry_run=False,
                apply=True,
                require_mount=True,
                lsof_check=False,
            )
            self.assertFalse(res['ok'])
            self.assertIn('not mounted', res['reason'])
            self.assertTrue(old_img.is_file())
            self.assertFalse(unmounted.exists())

    def test_apply_skips_dir_with_internal_symlink_or_fifo_without_deleting(self):
        with tempfile.TemporaryDirectory(prefix='keeper-offload-symlink-fifo-') as tmp:
            root = Path(tmp)
            src_root = root / 'codex_sessions'
            src_root.mkdir()
            target_file = root / 'outside-secret.txt'
            target_file.write_text('DO NOT LOSE\n', encoding='utf-8')

            # (a) Directory containing regular file + internal symlink
            dir_mixed = src_root / 'dir-with-symlink'
            dir_mixed.mkdir()
            reg = dir_mixed / 'data.jsonl'
            reg.write_text('{"keep":true}\n', encoding='utf-8')
            (dir_mixed / 'link.txt').symlink_to(target_file)
            old_ts = _set_old(reg, 20)
            os.utime(dir_mixed, (old_ts, old_ts))

            # (b) Directory containing ONLY a symlink
            dir_only_link = src_root / 'dir-only-symlink'
            dir_only_link.mkdir()
            (dir_only_link / 'only-link').symlink_to(target_file)
            _set_old(dir_only_link, 20)

            # (c) Directory containing a FIFO special file
            dir_fifo = src_root / 'dir-with-fifo'
            dir_fifo.mkdir()
            f_ok = dir_fifo / 'data.jsonl'
            f_ok.write_text('{"fifo":true}\n', encoding='utf-8')
            os.mkfifo(dir_fifo / 'pipe.fifo')
            ts_fifo = _set_old(f_ok, 20)
            os.utime(dir_fifo, (ts_fifo, ts_fifo))

            mount = root / 'fake-mybook'
            mount.mkdir()
            state = root / 'state'

            res = ml.run_offload(
                sources={'codex-sessions': src_root},
                mount=mount,
                state_dir=state,
                days=14,
                dry_run=False,
                apply=True,
                require_mount=False,
                lsof_check=False,
            )

            self.assertTrue(res['ok'], res)
            self.assertEqual(res['total_offloaded'], 0)
            self.assertEqual(res['total_candidates'], 0)
            skips = {Path(s['path']).name: s['skipped_reason'] for s in res['categories']['codex-sessions']['skipped']}
            self.assertEqual(skips['dir-with-symlink'], 'contains_symlink_or_special')
            self.assertEqual(skips['dir-only-symlink'], 'contains_symlink_or_special')
            self.assertEqual(skips['dir-with-fifo'], 'contains_symlink_or_special')

            # None of the sources were deleted or partially copied
            self.assertTrue(reg.is_file())
            self.assertTrue((dir_mixed / 'link.txt').is_symlink())
            self.assertTrue((dir_only_link / 'only-link').is_symlink())
            self.assertTrue(f_ok.is_file())
            self.assertFalse((mount / ml.ARCHIVE_DIR / 'agent-cold').exists())

    def test_unreadable_subdir_os_walk_error_does_not_delete_source(self):
        with tempfile.TemporaryDirectory(prefix='keeper-offload-walkerr-') as tmp:
            root = Path(tmp)
            src_root = root / 'codex_sessions'
            src_root.mkdir()
            item_dir = src_root / 'sess-unreadable'
            bad_sub = item_dir / 'locked-sub'
            bad_sub.mkdir(parents=True)
            f_ok = item_dir / 'visible.jsonl'
            f_ok.write_text('{"ok":1}\n', encoding='utf-8')
            f_hidden = bad_sub / 'secret-data.jsonl'
            f_hidden.write_text('{"must_not_lose":1}\n', encoding='utf-8')
            old_ts = _set_old(f_ok, 25)
            os.utime(f_hidden, (old_ts, old_ts))
            os.utime(bad_sub, (old_ts, old_ts))
            os.utime(item_dir, (old_ts, old_ts))

            real_walk = os.walk

            def walk_with_perm_err(top, topdown=True, onerror=None, followlinks=False):
                for dirpath, dirnames, filenames in real_walk(
                    top, topdown=topdown, onerror=onerror, followlinks=followlinks
                ):
                    if Path(dirpath) == item_dir and 'locked-sub' in dirnames:
                        dirnames.remove('locked-sub')
                        if onerror is not None:
                            onerror(PermissionError(13, 'Permission denied', str(bad_sub)))
                    yield dirpath, dirnames, filenames

            mount = root / 'fake-mybook'
            mount.mkdir()
            state = root / 'state'

            # 1. During scan in run_offload -> skipped cleanly, source untouched
            with mock.patch.object(ml.os, 'walk', side_effect=walk_with_perm_err):
                res = ml.run_offload(
                    sources={'codex-sessions': src_root},
                    mount=mount,
                    state_dir=state,
                    days=14,
                    dry_run=False,
                    apply=True,
                    require_mount=False,
                    lsof_check=False,
                )
            self.assertEqual(res['total_offloaded'], 0)
            skips = {Path(s['path']).name: s['skipped_reason'] for s in res['categories']['codex-sessions']['skipped']}
            self.assertEqual(skips['sess-unreadable'], 'scan_error')
            self.assertTrue(f_hidden.is_file())

            # 2. Directly verify _copy_item_preserving_metadata and _hash_tree also propagate walk errors
            with mock.patch.object(ml.os, 'walk', side_effect=walk_with_perm_err):
                with self.assertRaises(PermissionError):
                    ml._copy_item_preserving_metadata(item_dir, mount / 'copy-dst')
                with self.assertRaises(PermissionError):
                    ml._hash_tree(item_dir, is_dir=True)
            self.assertTrue(f_hidden.is_file())

    def test_non_empty_dir_with_zero_files_refuses_deletion(self):
        with tempfile.TemporaryDirectory(prefix='keeper-offload-emptyfiles-') as tmp:
            root = Path(tmp)
            src_root = root / 'gemini_brain'
            item_dir = src_root / 'conv-empty-subdir'
            (item_dir / 'nested-empty').mkdir(parents=True)
            old_ts = _set_old(item_dir / 'nested-empty', 25)
            os.utime(item_dir, (old_ts, old_ts))

            mount = root / 'fake-mybook'
            mount.mkdir()
            state = root / 'state'

            res = ml.run_offload(
                sources={'gemini-brain': src_root},
                mount=mount,
                state_dir=state,
                days=14,
                dry_run=False,
                apply=True,
                require_mount=False,
                lsof_check=False,
            )
            self.assertFalse(res['ok'])
            self.assertEqual(res['total_offloaded'], 0)
            self.assertEqual(res['total_failed'], 1)
            self.assertFalse(res['categories']['gemini-brain']['failed'][0]['source_removed'])
            self.assertTrue((item_dir / 'nested-empty').is_dir())

    def test_codex_sessions_nested_year_month_day_discovery_and_offload(self):
        with tempfile.TemporaryDirectory(prefix='keeper-offload-codex-ymd-') as tmp:
            root = Path(tmp)
            cs_root = root / 'codex_sessions'
            old_day = cs_root / '2026' / '11' / '01'
            new_day = cs_root / '2026' / '11' / '29'
            old_day.mkdir(parents=True)
            new_day.mkdir(parents=True)

            old_rollout = old_day / 'rollout-old.jsonl'
            old_rollout.write_text('{"day":"2026-11-01"}\n', encoding='utf-8')
            old_ts = _set_old(old_rollout, 25)
            os.utime(old_day, (old_ts, old_ts))

            new_rollout = new_day / 'rollout-new.jsonl'
            new_rollout.write_text('{"day":"2026-11-29"}\n', encoding='utf-8')
            _set_old(new_rollout, 1)

            mount = root / 'fake-mybook'
            mount.mkdir()
            state = root / 'state'

            # Dry-run discovers 2026/11/01 as eligible and 2026/11/29 as recent
            dry = ml.run_offload(
                sources={'codex-sessions': cs_root},
                mount=mount,
                state_dir=state,
                days=14,
                dry_run=True,
                apply=False,
                require_mount=False,
                lsof_check=False,
            )
            self.assertTrue(dry['ok'])
            cs_cat = dry['categories']['codex-sessions']
            self.assertEqual(cs_cat['candidate_count'], 1)
            self.assertEqual(cs_cat['candidates'][0]['rel_path'], '2026/11/01')
            recent_paths = [Path(s['path']) for s in cs_cat['skipped'] if s['skipped_reason'] == 'recent']
            self.assertEqual(recent_paths, [new_day])

            # Apply offloads 2026/11/01 preserving YYYY/MM/DD path, preserves 2026/11/29
            applied = ml.run_offload(
                sources={'codex-sessions': cs_root},
                mount=mount,
                state_dir=state,
                days=14,
                dry_run=False,
                apply=True,
                require_mount=False,
                lsof_check=False,
            )
            self.assertTrue(applied['ok'], applied)
            self.assertEqual(applied['total_offloaded'], 1)
            offloaded = applied['categories']['codex-sessions']['offloaded'][0]
            self.assertTrue(offloaded['destination'].endswith('/2026/11/01'))
            self.assertTrue((Path(offloaded['destination']) / 'rollout-old.jsonl').is_file())
            self.assertTrue((Path(offloaded['destination']) / 'SHA256SUMS').is_file())
            self.assertFalse(old_day.exists())
            self.assertTrue(new_rollout.is_file())

    def test_offload_rejects_invalid_days_and_survives_transient_disappearing_item(self):
        with tempfile.TemporaryDirectory(prefix='keeper-offload-p3-') as tmp:
            root = Path(tmp)
            src_root = root / 'codex_images'
            src_root.mkdir()
            f_gone = src_root / 'a-vanish.png'
            f_gone.write_bytes(b'vanish')
            _set_old(f_gone, 20)
            f_keep = src_root / 'b-valid.png'
            f_keep.write_bytes(b'valid-data')
            _set_old(f_keep, 20)

            mount = root / 'fake-mybook'
            mount.mkdir()
            state = root / 'state'

            for bad_days in (0, -5, True, False):
                with self.assertRaises(ValueError):
                    ml.run_offload(sources={'codex-images': src_root}, mount=mount, state_dir=state, days=bad_days)

            real_scan = ml._scan_item_stats

            def flaky_scan(item: Path):
                if item.name == 'a-vanish.png':
                    raise FileNotFoundError(2, 'No such file or directory', str(item))
                return real_scan(item)

            with mock.patch.object(ml, '_scan_item_stats', side_effect=flaky_scan):
                res = ml.run_offload(
                    sources={'codex-images': src_root},
                    mount=mount,
                    state_dir=state,
                    days=14,
                    dry_run=True,
                    apply=False,
                    require_mount=False,
                    lsof_check=False,
                )
            self.assertTrue(res['ok'])
            cat = res['categories']['codex-images']
            self.assertEqual(cat['candidate_count'], 1)
            self.assertEqual(cat['candidates'][0]['rel_path'], 'b-valid.png')
            self.assertEqual(cat['skipped'][0]['skipped_reason'], 'scan_error')


class RotateLogTests(unittest.TestCase):
    def test_below_max_bytes_is_noop(self):
        with tempfile.TemporaryDirectory(prefix='keeper-rot-noop-') as tmp:
            log = Path(tmp) / 'snapshot.log'
            log.write_text('small log\n', encoding='utf-8')
            res = ml.rotate_log(log, max_bytes=1024, keep=5)
            self.assertFalse(res['rotated'])
            self.assertEqual(res['reason'], 'below_threshold')
            self.assertEqual(log.read_text(encoding='utf-8'), 'small log\n')
            self.assertEqual(list(Path(tmp).glob('*.gz')), [])

    def test_above_max_bytes_rotates_preserves_inode_and_prunes(self):
        with tempfile.TemporaryDirectory(prefix='keeper-rot-ok-') as tmp:
            log = Path(tmp) / 'snapshot.log'
            payload = 'line-of-snapshot-log\n' * 20
            log.write_text(payload, encoding='utf-8')
            orig_ino = log.stat().st_ino

            # Keep an open file handle to verify inode preservation for launchd redirection
            with log.open('a', encoding='utf-8') as writer:
                base_time = dt.datetime(2026, 11, 30, 1, 0, 0, tzinfo=dt.timezone.utc)
                res = ml.rotate_log(log, max_bytes=100, keep=3, now=base_time)

                self.assertTrue(res['rotated'])
                self.assertTrue(res['inode_preserved'])
                self.assertEqual(log.stat().st_ino, orig_ino)
                self.assertEqual(log.stat().st_size, 0)

                arc = Path(res['archive'])
                self.assertTrue(arc.is_file())
                with gzip.open(arc, 'rt', encoding='utf-8') as gz:
                    self.assertEqual(gz.read(), payload)

                # Subsequent writes to the open handle go to the same truncated log file
                writer.write('post-rotation-entry\n')
                writer.flush()
                self.assertEqual(log.read_text(encoding='utf-8'), 'post-rotation-entry\n')

            # Rotate 4 more times with keep=3 -> only 3 newest .gz archives remain
            for i in range(1, 5):
                log.write_text(f'batch-{i}\n' * 30, encoding='utf-8')
                t = base_time + dt.timedelta(minutes=i)
                r = ml.rotate_log(log, max_bytes=100, keep=3, now=t)
                self.assertTrue(r['rotated'])
                self.assertEqual(log.stat().st_ino, orig_ino)

            remaining = sorted(p.name for p in Path(tmp).glob('snapshot.log.*.gz'))
            self.assertEqual(
                remaining,
                [
                    'snapshot.log.20261130-010200.gz',
                    'snapshot.log.20261130-010300.gz',
                    'snapshot.log.20261130-010400.gz',
                ],
            )

    def test_failed_gzip_verify_does_not_truncate_log(self):
        with tempfile.TemporaryDirectory(prefix='keeper-rot-fail-') as tmp:
            log = Path(tmp) / 'snapshot.log'
            payload = 'important-log-data\n' * 20
            log.write_text(payload, encoding='utf-8')

            with mock.patch.object(ml, '_verify_gzip_archive', return_value=False):
                res = ml.rotate_log(log, max_bytes=50, keep=3)

            self.assertFalse(res['rotated'])
            self.assertEqual(res['reason'], 'gzip_verify_failed')
            self.assertEqual(log.read_text(encoding='utf-8'), payload)
            self.assertEqual(list(Path(tmp).glob('*.gz')), [])

    def test_rotate_log_rejects_keep_less_than_one(self):
        with tempfile.TemporaryDirectory(prefix='keeper-rot-keep-') as tmp:
            log = Path(tmp) / 'snapshot.log'
            log.write_text('data\n' * 30, encoding='utf-8')
            for bad_keep in (0, -1, False, True):
                with self.assertRaises(ValueError):
                    ml.rotate_log(log, max_bytes=10, keep=bad_keep)


if __name__ == '__main__':
    unittest.main()
