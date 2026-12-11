import hashlib
import importlib.util
import io
import json
import os
import plistlib
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest import mock

spec=importlib.util.spec_from_file_location('keeper',Path(__file__).resolve().parents[1]/'keeper.py')
k=importlib.util.module_from_spec(spec); spec.loader.exec_module(k)
from gitleaks_support import requires_gitleaks
# Optional parent for test repos (e.g. a sandbox-writable folder); defaults to the system temp dir.
SCRATCH=os.environ.get('KEEPER_TEST_TMPDIR') or None

def cmd(*args,cwd=None):
    env=os.environ.copy(); env.update(GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL='/dev/null',GIT_OPTIONAL_LOCKS='0')
    p=subprocess.run(args,cwd=cwd,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if p.returncode: raise AssertionError(p.stderr.decode(errors='replace'))
    return p.stdout

def git(repo,*args): return cmd('git','-C',str(repo),*args)

class KeeperTests(unittest.TestCase):
    def setUp(self):
        if SCRATCH: Path(SCRATCH).mkdir(parents=True,exist_ok=True)
        self.tmp=tempfile.TemporaryDirectory(dir=SCRATCH); self.base=Path(self.tmp.name).resolve()
        self.repo=self.base/'repo'; self.repo.mkdir(); self.root=self.base/'workspaces'; (self.root/'repo').mkdir(parents=True)
        registry=self.base/'empty-projects.yaml'; registry.write_text('projects:\n')
        envpatch=mock.patch.dict(os.environ,{'AWO_PROJECTS_FILE':str(registry)}); envpatch.start(); self.addCleanup(envpatch.stop)
        cmd('git','init','-q','-b','main',str(self.repo)); git(self.repo,'config','user.name','Test'); git(self.repo,'config','user.email','test@example.invalid')
        (self.repo/'base.txt').write_text('base'); git(self.repo,'add','base.txt'); git(self.repo,'commit','-qm','base')
        self.ctx={'users':[],'plists':[],'complete':True}
        patcher=mock.patch.object(k,'moved_roots',return_value=[self.repo]); patcher.start(); self.addCleanup(patcher.stop)
        defaults=mock.patch.object(k,'DEFAULT_MAIN_CHECKOUTS',()); defaults.start(); self.addCleanup(defaults.stop)
        fake_home=mock.patch.object(k,'HOME',self.base); fake_home.start(); self.addCleanup(fake_home.stop)
    def tearDown(self): self.tmp.cleanup()
    def tree(self,name):
        p=self.root/'repo'/name; git(self.repo,'worktree','add','-qb','test/'+name,str(p),'main'); return p
    def test_classification_and_unsafe_structures(self):
        a=self.tree('a'); b=self.tree('b'); c=self.tree('c'); d=self.tree('d')
        (b/'new.txt').write_text('new'); (d/'.env').write_text('no print');
        (self.root/'repo'/'link').symlink_to(a,target_is_directory=True)
        broken=self.root/'repo'/'broken'; broken.mkdir(); (broken/'.git').write_text('gitdir: /nonexistent/worktree\n')
        shared=self.tree('original'); duplicate=self.root/'repo'/'duplicate'; duplicate.mkdir(); (duplicate/'.git').write_text((shared/'.git').read_text())
        self.ctx['users']=[str(c)]
        result=k.check(self.root,self.ctx); lookup={Path(i['path']).name:i for i in result['items']}
        self.assertEqual([lookup[x]['classification'] for x in 'abcd'],list('ABCD'))
        self.assertEqual(lookup['link']['kind'],'symlink'); self.assertEqual(lookup['broken']['kind'],'broken-git')
        self.assertEqual(lookup['original']['kind'],'shared-metadata'); self.assertEqual(lookup['duplicate']['kind'],'shared-metadata')
        self.assertTrue(all(p.exists() or p.is_symlink() for p in (a,b,c,d,shared,duplicate,broken)))
    def test_unmerged_behind_review_and_size(self):
        p=self.tree('unmerged'); (p/'feature').write_text('feature'); git(p,'add','feature'); git(p,'commit','-qm','feature')
        (p/'PROGRESS.md').write_text('Antigravity PASS\n'); old=time.time()-90000; os.utime(p/'PROGRESS.md',(old,old))
        for i in range(21):
            (self.repo/'base.txt').write_text(str(i)); git(self.repo,'commit','-qam',str(i))
        real=k.run
        def fake(args,*a,**kw):
            if args[0]=='du': return 0,b'21000000\tpath\n',''
            return real(args,*a,**kw)
        with mock.patch.object(k,'run',side_effect=fake): item=k.check(self.root,self.ctx)['items'][0]
        self.assertFalse(item['merged']); self.assertEqual(item['behind'],21); self.assertEqual(item['classification'],'D')
        self.assertTrue(any('review passed' in x for x in item['flags'])); self.assertTrue(any('behind' in x for x in item['flags']))
    @requires_gitleaks
    def test_snapshot_staged_and_working_and_invariants(self):
        p=self.tree('snap'); (p/'한글.txt').write_text('staged'); git(p,'add','한글.txt'); (p/'한글.txt').write_text('working')
        (p/'.env').write_text('TOPSECRET'); (p/'big.bin').write_bytes(b'x')
        with (p/'big.bin').open('r+b') as f: f.truncate(k.MAX_FILE+1)
        (p/'new.txt').write_text('new')
        index=Path(k.gout(p,'rev-parse','--absolute-git-dir'))/'index'
        before=(hashlib.sha256(index.read_bytes()).hexdigest(),git(p,'rev-parse','HEAD'),git(p,'status','--porcelain=v1','-z','--untracked-files=all'),(p/'한글.txt').read_bytes())
        result=k.snapshot(p); after=(hashlib.sha256(index.read_bytes()).hexdigest(),git(p,'rev-parse','HEAD'),git(p,'status','--porcelain=v1','-z','--untracked-files=all'),(p/'한글.txt').read_bytes())
        self.assertEqual(before,after); ref=result['ref']; self.assertEqual(git(p,'show',ref+':한글.txt'),b'working'); self.assertEqual(git(p,'show',ref+'^:한글.txt'),b'staged')
        self.assertEqual(git(p,'show',ref+':new.txt'),b'new')
        self.assertEqual({x['reason'] for x in result['skipped']},{'secret name','over 50 MB'})
        names=git(p,'ls-tree','-r','--name-only',ref); self.assertNotIn(b'.env',names); self.assertNotIn(b'big.bin',names)
        self.assertEqual(k.nfc('한글.txt'),k.nfc('한글.txt'))
    @requires_gitleaks
    def test_secret_in_either_version_excluded_from_both_trees(self):
        p=self.tree('secret-content'); f=p/'ordinary.txt'
        f.write_text('aws_access_key_id = '+'AKIA'+'ABCDEFGHIJKLMNOP'+'\n')
        git(p,'add','ordinary.txt'); f.write_text('safe working version\n')
        result=k.snapshot(p)
        self.assertEqual(result['status'],'nothing beyond HEAD')
        matches=[s for s in result['skipped'] if s['reason']=='secret scan']
        self.assertEqual([(x['path'],x['rules']) for x in matches],[('ordinary.txt',['aws-access-token'])])
    def test_missing_gitleaks_skips_snapshot_without_creating_ref(self):
        p=self.tree('no-scanner'); (p/'safe').write_text('safe')
        with mock.patch.object(k,'gitleaks_executable',side_effect=RuntimeError('secret scan unavailable')):
            with self.assertRaisesRegex(RuntimeError,'secret scan unavailable'): k.snapshot(p)
        self.assertEqual(git(p,'for-each-ref','--format=%(refname)','refs/wip/'),b'')
    @requires_gitleaks
    def test_snapshot_retries_file_changed_after_scan_once(self):
        p=self.tree('changed-once'); source=p/'busy.txt'; source.write_bytes(b'before scan')
        real=k.run; scans=[]
        def rewrite_after_scan(args,*a,**kw):
            result=real(args,*a,**kw)
            if len(args)>1 and args[1]=='dir':
                scans.append((Path(kw['cwd'])/'busy.txt').read_bytes())
                if len(scans)==1: source.write_bytes(b'stable after retry')
            return result
        output=io.StringIO()
        with mock.patch.object(k,'run',side_effect=rewrite_after_scan), mock.patch.object(k,'time') as retry_time, mock.patch('sys.stdout',output):
            code=k.main(['snapshot',str(p),'--root',str(self.root),'--state-dir',str(self.base/'state')])
        self.assertEqual(code,0); result=json.loads(output.getvalue())[0]; self.assertNotIn('error',result)
        self.assertEqual(scans,[b'before scan',b'stable after retry'])
        retry_time.sleep.assert_called_once_with(k.SNAPSHOT_CHANGE_RETRY_DELAY)
        self.assertEqual(git(p,'show',result['ref']+':busy.txt'),scans[-1])
    @requires_gitleaks
    def test_snapshot_persistent_changes_fail_closed_without_unscanned_blobs(self):
        p=self.tree('always-changed'); source=p/'busy.txt'; source.write_bytes(b'initial version')
        stable=self.tree('stable'); (stable/'safe.txt').write_bytes(b'stable repo')
        real=k.run; scanned=[]; written=[]
        def rewrite_after_scan(args,*a,**kw):
            if 'hash-object' in args and '-w' in args:
                content=kw['data']; self.assertIn(content,scanned); written.append(content)
            result=real(args,*a,**kw)
            if len(args)>1 and args[1]=='dir':
                scan_root=Path(kw['cwd'])
                if (scan_root/'busy.txt').exists():
                    scanned.append((scan_root/'busy.txt').read_bytes())
                    source.write_bytes(f'unscanned version {len(scanned)}'.encode())
                else: scanned.append((scan_root/'safe.txt').read_bytes())
            return result
        output=io.StringIO()
        with mock.patch.object(k,'run',side_effect=rewrite_after_scan), mock.patch.object(k,'time') as retry_time, mock.patch('sys.stdout',output):
            code=k.main(['snapshot',str(p),str(stable),'--root',str(self.root),'--state-dir',str(self.base/'state')])
        results=json.loads(output.getvalue()); self.assertEqual(code,1)
        self.assertRegex(results[0]['error'],r'1 distinct changed file\(s\) observed across 3 attempts; snapshot not saved')
        self.assertNotIn('error',results[1]); self.assertEqual(git(stable,'show',results[1]['ref']+':safe.txt'),b'stable repo')
        self.assertEqual(retry_time.sleep.call_args_list,[mock.call(k.SNAPSHOT_CHANGE_RETRY_DELAY)]*2)
        self.assertEqual(len(scanned),4); self.assertEqual(written,[b'stable repo'])
        self.assertEqual(git(p,'for-each-ref','--format=%(refname)',f'refs/wip/{hashlib.sha256(os.fsencode(str(p.resolve()))).hexdigest()[:12]}/'),b'')
        unscanned=source.read_bytes()
        objects=git(p,'cat-file','--batch-all-objects','--batch-check=%(objectname) %(objecttype)')
        for line in objects.splitlines():
            oid,kind=line.split()
            if kind==b'blob': self.assertNotIn(unscanned,git(p,'cat-file','blob',oid.decode()))
    @requires_gitleaks
    def test_snapshot_does_not_retry_other_worktree_scan_failures(self):
        for label,response,error in (
            ('failed',(2,b'', ''),'secret scan unavailable: worktree scan failed'),
            ('invalid',(0,b'not json',''),'secret scan unavailable: invalid worktree report'),
        ):
            with self.subTest(label=label):
                p=self.tree('scan-'+label); (p/'safe.txt').write_text('safe')
                real=k.run; scans=[]
                def fail_worktree_scan(args,*a,**kw):
                    if len(args)>1 and args[1]=='dir':
                        scans.append(args); return response
                    return real(args,*a,**kw)
                output=io.StringIO()
                with mock.patch.object(k,'run',side_effect=fail_worktree_scan), mock.patch.object(k,'time') as retry_time, mock.patch('sys.stdout',output):
                    code=k.main(['snapshot',str(p),'--root',str(self.root),'--state-dir',str(self.base/label)])
                self.assertEqual(code,1); self.assertEqual(json.loads(output.getvalue())[0]['error'],error)
                self.assertEqual(len(scans),1); retry_time.sleep.assert_not_called()
                self.assertEqual(git(p,'for-each-ref','--format=%(refname)','refs/wip/'),b'')
    @requires_gitleaks
    def test_snapshot_retries_comparison_and_dry_run_changes(self):
        for phase in ('initial comparison','before prescan','final comparison'):
            with self.subTest(phase=phase):
                p=self.tree('compare-'+phase.replace(' ','-')); source=p/'busy.txt'; source.write_text('original')
                real_entry=k.work_entry; real_scan=k.prescan_worktree; entries=[]; scans=[]
                def entry(*args,**kw):
                    if args[1]=='busy.txt':
                        entries.append(args[1])
                        if phase=='initial comparison' and len(entries)==1: source.write_text('a different size')
                    return real_entry(*args,**kw)
                def scan(*args,**kw):
                    if phase=='before prescan' and not scans: source.write_text('a different size')
                    scans.append(args[1]); result=real_scan(*args,**kw)
                    if phase=='final comparison' and len(scans)==1: source.write_text('a different size')
                    return result
                with mock.patch.object(k,'work_entry',side_effect=entry), mock.patch.object(k,'prescan_worktree',side_effect=scan), mock.patch.object(k,'time') as retry_time:
                    result=k.snapshot(p,dry_run=True)
                self.assertIn('busy.txt',result['working_changed']); retry_time.sleep.assert_called_once_with(k.SNAPSHOT_CHANGE_RETRY_DELAY)
                self.assertEqual(git(p,'for-each-ref','--format=%(refname)','refs/wip/'),b'')
    def test_gitleaks_lookup_fallback_and_fail_closed(self):
        with mock.patch.object(k.shutil,'which',return_value=None), mock.patch.object(k.os.path,'isfile',side_effect=lambda p:p=='/opt/homebrew/bin/gitleaks'), mock.patch.object(k.os,'access',return_value=True):
            self.assertEqual(k.gitleaks_executable(),'/opt/homebrew/bin/gitleaks')
        with mock.patch.object(k.shutil,'which',return_value=None), mock.patch.object(k.os.path,'isfile',return_value=True), mock.patch.object(k.os,'access',return_value=False):
            with self.assertRaisesRegex(RuntimeError,'gitleaks missing'): k.gitleaks_executable()
        with mock.patch.object(k.shutil,'which',return_value=None), mock.patch.object(k.os.path,'isfile',return_value=False):
            with self.assertRaisesRegex(RuntimeError,'gitleaks missing'): k.gitleaks_executable()
    @requires_gitleaks
    def test_snapshot_limits_exclusions_and_tracked_changes(self):
        p=self.tree('limits'); (p/'base.txt').write_text('changed')
        for folder in ('large','budget','excluded'):
            (p/folder).mkdir()
        for name,data in [('large/a','12345'),('large/b','12345'),('budget/a','12345678'),('excluded/a','abc')]:
            (p/name).write_text(data)
        with mock.patch.object(k,'MAX_FOLDER_FILES',1), mock.patch.object(k,'MAX_SNAPSHOT_BYTES',7):
            result=k.snapshot(p,exclude=['excluded/**'])
        names=git(p,'ls-tree','-r','--name-only',result['ref']).decode().splitlines()
        self.assertEqual(names,['base.txt'])
        self.assertEqual(git(p,'show',result['ref']+':base.txt'),b'changed')
        self.assertEqual({s['reason'] for s in result['skipped']},{'large data folder','excluded by config'})
    @requires_gitleaks
    def test_budget_skips_folders_before_root_files(self):
        p=self.tree('budget-order'); (p/'folder').mkdir(); (p/'folder'/'small').write_text('1234'); (p/'large').write_text('12345678')
        with mock.patch.object(k,'MAX_SNAPSHOT_BYTES',8): result=k.snapshot(p,dry_run=True)
        self.assertIn('large',{entry['path'] for entry in result['eligible']})
        self.assertEqual([(entry['path'],entry['reason']) for entry in result['skipped']],[('folder','large data folder')])
    @requires_gitleaks
    def test_snapshot_dry_run_does_not_write_objects_refs_or_index(self):
        p=self.tree('snapshot-dry'); (p/'new').write_text('content')
        common=Path(k.gout(p,'rev-parse','--path-format=absolute','--git-common-dir'))
        index=Path(k.gout(p,'rev-parse','--absolute-git-dir'))/'index'
        def state():
            return (git(p,'for-each-ref','--format=%(refname) %(objectname)'), sorted(str(f.relative_to(common/'objects')) for f in (common/'objects').rglob('*') if f.is_file()), index.stat().st_mtime_ns, index.read_bytes())
        before=state(); result=k.snapshot(p,dry_run=True); self.assertEqual(before,state())
        self.assertIn('new',{item['path'] for item in result['eligible']})
    @requires_gitleaks
    def test_unchanged_head_is_not_scanned_or_snapshotted(self):
        p=self.tree('no-change')
        with mock.patch.object(k,'scan_index',wraps=k.scan_index) as stage, mock.patch.object(k,'prescan_worktree',wraps=k.prescan_worktree) as work:
            result=k.snapshot(p)
        self.assertEqual(result['status'],'nothing beyond HEAD')
        self.assertEqual(work.call_args.args[1],[]); self.assertEqual(stage.call_count,1)
        self.assertEqual(git(p,'for-each-ref','--format=%(refname)','refs/wip/'),b'')
    @requires_gitleaks
    def test_deletion_makes_snapshot(self):
        p=self.tree('deleted'); (p/'base.txt').unlink()
        result=k.snapshot(p)
        self.assertNotIn(b'base.txt',git(p,'ls-tree','-r','--name-only',result['ref']))
        self.assertIn(b'base.txt',git(p,'ls-tree','-r','--name-only',result['ref']+'^'))
    @requires_gitleaks
    def test_only_changed_paths_in_scans(self):
        p=self.tree('only-changed'); (p/'base.txt').write_text('changed'); (p/'new').write_text('new')
        with mock.patch.object(k,'prescan_worktree',wraps=k.prescan_worktree) as work:
            result=k.snapshot(p,dry_run=True)
        self.assertEqual(set(work.call_args.args[1]),{'base.txt','new'})
        self.assertEqual(set(result['working_changed']),{'base.txt','new'})
    @requires_gitleaks
    def test_staged_scan_uses_only_changed_blobs(self):
        p=self.tree('staged-scan'); (p/'changed').write_text('new'); git(p,'add','changed')
        seen=[]; original=k.scan_index
        # Inspect the temporary scan index through the production helper's environment.
        def scan_with_git(path,index):
            seen.extend(os.fsdecode(x) for x in k.git(path,'ls-files','-z',env={'GIT_INDEX_FILE':str(index)})[1].split(b'\0') if x)
            return original(path,index)
        with mock.patch.object(k,'scan_index',side_effect=scan_with_git): k.snapshot(p,dry_run=True)
        self.assertEqual(seen,['changed'])
    @requires_gitleaks
    def test_staged_secret_excludes_both_versions_even_with_other_changes(self):
        p=self.tree('secret-with-other'); f=p/'ordinary.txt'
        f.write_text('aws_access_key_id = '+'AKIA'+'ABCDEFGHIJKLMNOP'+'\n'); git(p,'add','ordinary.txt')
        f.write_text('safe'); (p/'other').write_text('safe')
        result=k.snapshot(p); ref=result['ref']
        for tree in (ref,ref+'^'):
            self.assertNotIn(b'ordinary.txt',git(p,'ls-tree','-r','--name-only',tree))
        self.assertIn(b'other',git(p,'ls-tree','-r','--name-only',ref))
    @requires_gitleaks
    def test_staged_change_with_worktree_matching_head_is_not_noop(self):
        p=self.tree('staged-only'); (p/'base.txt').write_text('staged'); git(p,'add','base.txt'); (p/'base.txt').write_text('base')
        result=k.snapshot(p)
        self.assertEqual(git(p,'show',result['ref']+':base.txt'),b'base')
        self.assertEqual(git(p,'show',result['ref']+'^:base.txt'),b'staged')
    @requires_gitleaks
    def test_snapshot_reuses_latest_only_when_both_trees_match(self):
        import datetime
        p=self.tree('dedupe'); (p/'base.txt').write_text('staged'); git(p,'add','base.txt'); (p/'base.txt').write_text('working')
        first=k.snapshot(p,datetime.date(2026,11,1)); refs=git(p,'for-each-ref','--format=%(refname) %(objectname)','refs/wip/')
        common=Path(k.gout(p,'rev-parse','--path-format=absolute','--git-common-dir'))
        index=Path(k.gout(p,'rev-parse','--absolute-git-dir'))/'index'
        def state():
            return (git(p,'for-each-ref','--format=%(refname) %(objectname)','refs/wip/'),sorted(str(f.relative_to(common/'objects')) for f in (common/'objects').rglob('*') if f.is_file()),index.stat().st_mtime_ns,index.read_bytes())
        before=state(); dry=k.snapshot(p,datetime.date(2026,11,2),dry_run=True)
        self.assertEqual(dry['status'],'unchanged since '+first['ref']); self.assertEqual(before,state())
        same=k.snapshot(p,datetime.date(2026,11,2)); self.assertEqual(same['status'],'unchanged since '+first['ref'])
        self.assertEqual(git(p,'for-each-ref','--format=%(refname) %(objectname)','refs/wip/'),refs)
        (p/'base.txt').write_text('new staged'); git(p,'add','base.txt'); (p/'base.txt').write_text('working')
        second=k.snapshot(p,datetime.date(2026,11,3)); self.assertIn('ref',second)
        (p/'base.txt').write_text('new working')
        third=k.snapshot(p,datetime.date(2026,11,4)); self.assertIn('ref',third)
        self.assertEqual(k.snapshot(p,datetime.date(2026,11,5),dry_run=True)['status'],'unchanged since '+third['ref'])
        (p/'base.txt').write_text('working')  # Matches the older second snapshot, not the latest.
        self.assertIn('ref',k.snapshot(p,datetime.date(2026,11,5)))
    def test_snapshot_exclude_config_validation(self):
        config=self.base/'config.json'; config.write_text('{"snapshot_exclude": ["data/**"]}')
        self.assertEqual(k.snapshot_excludes(config),['data/**'])
        config.write_text('{"snapshot_exclude": "data/**"}')
        with self.assertRaises(ValueError): k.snapshot_excludes(config)
    def test_snapshot_skips_visible_on_board(self):
        p=self.tree('board-skipped'); state=self.base/'state'; state.mkdir(); board=self.base/'board.md'
        (state/'snapshot-latest.json').write_text(json.dumps({'results':[{'path':str(p),'skipped':[{'path':'data','count':12,'bytes':1234,'reason':'large data folder'}]}]}))
        k.write_report(k.check(self.root,self.ctx),state,board)
        self.assertIn('스냅샷 제외 12건, 1,234바이트',board.read_text()); self.assertIn('`data`',board.read_text())
    @requires_gitleaks
    def test_working_secret_not_written_to_git_object_database(self):
        p=self.tree('working-secret'); value='aws_access_key_id = '+'AKIA'+'ABCDEFGHIJKLMNOP'+'\n'
        (p/'ordinary.txt').write_text(value)
        oid=subprocess.run(['git','-C',str(p),'hash-object','--stdin'],input=value.encode(),capture_output=True,check=True).stdout.strip()
        result=k.snapshot(p)
        self.assertEqual(result['status'],'nothing beyond HEAD')
        self.assertNotEqual(subprocess.run(['git','-C',str(p),'cat-file','-e',oid],capture_output=True).returncode,0)
    @requires_gitleaks
    def test_snapshot_does_not_follow_symbolic_wip_ref(self):
        import datetime
        p=self.tree('symbolic-ref'); head=git(p,'rev-parse','HEAD').strip()
        git(p,'update-ref','refs/heads/protected',head.decode())
        ident=hashlib.sha256(os.fsencode(str(p.resolve()))).hexdigest()[:12]
        ref=f'refs/wip/{ident}/20261107'; git(p,'symbolic-ref',ref,'refs/heads/protected')
        k.snapshot(p,datetime.date(2026,11,7))
        self.assertEqual(git(p,'rev-parse','refs/heads/protected').strip(),head)
    def test_remote_refspec_and_mirror_detection(self):
        git(self.repo,'config','remote.origin.push','+refs/*:refs/*')
        git(self.repo,'config','remote.other.mirror','true')
        self.assertEqual({i['kind'] for i in k.remote_push_check(self.repo)['issues']},{'wip push refspec','mirror'})
    def test_dry_run_no_write_or_removal(self):
        p=self.tree('a'); state=self.base/'no-state'; board=self.base/'no-board.md'
        with mock.patch.object(k,'context',return_value=self.ctx), mock.patch('sys.stdout'):
            self.assertEqual(k.main(['check','--root',str(self.root),'--state-dir',str(state),'--board',str(board),'--dry-run','--close']),0)
        self.assertTrue(p.exists()); self.assertFalse(state.exists()); self.assertFalse(board.exists())
    @requires_gitleaks
    def test_snapshot_skips_clean_filters(self):
        p=self.tree('filter'); marker=self.base/'filter-ran'
        git(p,'config','filter.keepertest.clean','touch '+str(marker))
        (p/'.gitattributes').write_text('filtered filter=keepertest\n')
        (p/'filtered').write_text('data'); (p/'safe').write_text('ok')
        result=k.snapshot(p)
        self.assertFalse(marker.exists()); self.assertIn('git clean filter',{x['reason'] for x in result['skipped']})
        self.assertNotIn(b'filtered',git(p,'ls-tree','-r','--name-only',result['ref']))
    @requires_gitleaks
    def test_snapshot_tracked_secret_deletion_and_retention(self):
        import datetime
        (self.repo/'.env').write_text('secret'); (self.repo/'delete-me').write_text('old')
        git(self.repo,'add','-f','.env','delete-me'); git(self.repo,'commit','-qm','tracked')
        p=self.tree('retention'); (p/'delete-me').unlink(); (p/'other').write_text('data')
        for day in range(1,9):
            (p/'other').write_text(str(day)); result=k.snapshot(p,datetime.date(2026,11,day))
        names=git(p,'ls-tree','-r','--name-only',result['ref'])
        self.assertNotIn(b'.env',names); self.assertNotIn(b'delete-me',names)
        staged=git(p,'ls-tree','-r','--name-only',result['ref']+'^')
        self.assertNotIn(b'.env',staged); self.assertIn(b'delete-me',staged)
        refs=git(p,'for-each-ref','--format=%(refname)','refs/wip/').splitlines()
        self.assertEqual(len(refs),7); self.assertEqual(len(result['pruned']),1)
    def test_review_drafts_and_unicode_names(self):
        episode=self.repo/'projects'/'시즌'/'한글-회차'
        for i in range(3): (episode/f'review-draft-{i}').mkdir(parents=True)
        found=k.review_drafts(self.repo)
        self.assertEqual(found,[(str(episode),3)])
        self.assertEqual(k.nfc('한글-회차'),k.nfc('한글-회차'))
    def test_board_groups_owners_never_sends_and_seven_days(self):
        p=self.tree('b'); (p/'new').write_text('x'); k.adopt(p,'t10w','test','2026-11-13')
        link=self.root/'repo'/'link'; link.symlink_to(p,target_is_directory=True)
        report=k.check(self.root,self.ctx); report['free_bytes']=100*k.GB
        state=self.base/'state'; board=self.base/'board.md'
        with mock.patch.object(k,'run',side_effect=AssertionError('report must never launch a process')):
            k.write_report(report,state,board); k.write_report(report,state,board)
        content=board.read_text(); self.assertIn('## Jake 결정 대기\n- 없음',content)
        self.assertIn('### t10w',content); self.assertIn('### 스튜디오 총괄 (t2py)',content)
        self.assertIn('300 GB 미만',content); self.assertIn('## 자동 처리 제외',content)
        self.assertNotIn(str(link),content.split('## 총괄별 확인')[1].split('## 자동 처리 제외')[0])
        saved=json.loads((state/'state.json').read_text()); key=k.nfc(str(p))
        self.assertNotIn(k.nfc(str(link)),saved)
        import datetime
        saved[key]['first_seen']=(datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(days=8)).isoformat()
        (state/'state.json').write_text(json.dumps(saved))
        k.write_report(k.check(self.root,self.ctx),state,board)
        self.assertIn('변화 없음 8',board.read_text())
    def aged_owner_report(self,name,ownership,days=8):
        p=self.tree(name); (p/'new.txt').write_text('changed')
        k.atomic_json(k.metadata(p)/'keeper.json',ownership)
        report=k.check(self.root,self.ctx); item=next(i for i in report['items'] if i['path']==str(p))
        state=self.base/('state-'+name); board=self.base/(name+'.md')
        first=(k.dt.datetime.now(k.dt.timezone.utc)-k.dt.timedelta(days=days)).isoformat()
        k.atomic_json(state/'state.json',{k.nfc(str(p)):{'fingerprint':k.fingerprint(item),'first_seen':first}})
        with mock.patch.object(k,'run',side_effect=AssertionError('report must never launch a process')):
            k.write_report(report,state,board)
        saved=json.loads((state/'state.json').read_text())[k.nfc(str(p))]
        self.assertEqual(saved['first_seen'],first); self.assertEqual(item['unchanged_days'],round(days,1))
        return p,item,board.read_text()
    def test_board_future_and_today_owner_deadlines_stay_with_owner(self):
        for name,owner,delta in (('future-owner','t2pq',9),('today-owner','t10w',0)):
            with self.subTest(name=name):
                until=(k.dt.date.today()+k.dt.timedelta(days=delta)).isoformat()
                p,item,content=self.aged_owner_report(name,{'owner':owner,'until':until})
                self.assertFalse(item['jake_waiting'])
                waiting=content.split('## Jake 결정 대기\n',1)[1].split('\n## ',1)[0]
                held=content.split('## 주인 처리 예정\n',1)[1].split('\n## ',1)[0]
                self.assertNotIn(str(p),waiting); self.assertIn('- 없음',waiting)
                label='학익 총괄 (t2pq)' if owner=='t2pq' else owner
                self.assertIn(f'- {p} — B, 주인 {label}, {until}까지, 변화 없음 8.0일',held)
                self.assertIn('## Jake 결정 대기\n- 없음\n\n## 주인 처리 예정',content)
    def test_board_owner_held_section_only_lists_items_older_than_seven_days(self):
        now=k.dt.datetime.now(k.dt.timezone.utc)
        class FrozenDatetime(k.dt.datetime):
            @classmethod
            def now(cls,tz=None): return now
        until=(k.dt.date.today()+k.dt.timedelta(days=9)).isoformat()
        with mock.patch.object(k.dt,'datetime',FrozenDatetime):
            for n,age in enumerate((0,6,7,7.01,8)):
                with self.subTest(age=age):
                    p,item,content=self.aged_owner_report('held-age-'+str(n),{'owner':'t2pq','until':until},days=age)
                    held=content.split('## 주인 처리 예정\n',1)[1].split('\n## ',1)[0]
                    self.assertEqual(str(p) in held,age>7)
                    self.assertFalse(item['jake_waiting'])
                    if age<=7: self.assertIn('- 없음',held)
                    lead=content.split('### 학익 총괄 (t2pq)\n',1)[1].split('\n### ',1)[0]
                    self.assertIn(f'`{p}`',lead)
    def test_board_expired_owner_deadline_returns_to_jake(self):
        yesterday=(k.dt.date.today()-k.dt.timedelta(days=1)).isoformat()
        p,item,content=self.aged_owner_report('expired-owner',{'owner':'t2pq','until':yesterday})
        self.assertTrue(item['jake_waiting'])
        self.assertIn(f'## Jake 결정 대기\n- {p} — B, 변화 없음 8.0일',content)
        self.assertIn('## 주인 처리 예정\n- 없음',content)
    def test_board_deadline_without_owner_keeps_jake_waiting(self):
        until=(k.dt.date.today()+k.dt.timedelta(days=9)).isoformat()
        p,item,content=self.aged_owner_report('no-owner',{'until':until})
        self.assertTrue(item['jake_waiting'])
        self.assertIn(f'## Jake 결정 대기\n- {p} — B, 변화 없음 8.0일',content)
        self.assertIn('## 주인 처리 예정\n- 없음',content)
    def test_board_invalid_or_missing_owner_deadline_keeps_jake_waiting(self):
        for n,until in enumerate(('not-a-date','2026-02-30',None,123,[],{})):
            with self.subTest(until=until):
                ownership={'owner':'t2pq'}
                if until is not None: ownership['until']=until
                p,item,content=self.aged_owner_report('invalid-until-'+str(n),ownership)
                self.assertTrue(item['jake_waiting'])
                waiting=content.split('## Jake 결정 대기\n',1)[1].split('\n## ',1)[0]
                self.assertIn(str(p),waiting)
                self.assertIn('## 주인 처리 예정\n- 없음',content)
    def test_board_routes_review_draft_owner_once_and_unowned_to_studio_lead(self):
        reviewed=self.tree('reviewed'); unowned=self.tree('unowned')
        report=k.check(self.root,self.ctx)
        items={Path(item['path']).name:item for item in report['items']}
        items['reviewed']['owner']='t2q3'; items['reviewed']['flags'].append('review drafts 3: episode')
        items['unowned']['owner']=None
        state=self.base/'state'; board=self.base/'board.md'
        k.write_report(report,state,board)
        content=board.read_text()
        section=content.split('### 콘텐츠 총괄 (t2q3)',1)[1].split('\n### ',1)[0]
        self.assertEqual(section.count(f'`{reviewed}`'),1)
        studio=content.split('### 스튜디오 총괄 (t2py)',1)[1].split('\n### ',1)[0]
        self.assertIn(f'`{unowned}`',studio)
    def test_removed_notify_flag_rejected(self):
        with mock.patch('sys.stderr'):
            with self.assertRaises(SystemExit) as exc: k.main(['check','--notify'])
        self.assertEqual(exc.exception.code,2)
    def test_classify_only_changed_or_branch_only_secrets(self):
        (self.repo/'.env').write_text('already in main'); git(self.repo,'add','-f','.env'); git(self.repo,'commit','-qm','main secret')
        p=self.tree('secret-class'); item=k.check(self.root,self.ctx)['items'][0]
        self.assertEqual(item['classification'],'A'); self.assertEqual(item['secret_names'],[])
        (p/'.env.local').write_text('branch secret'); git(p,'add','-f','.env.local'); git(p,'commit','-qm','branch secret')
        item=k.check(self.root,self.ctx)['items'][0]
        self.assertEqual(item['classification'],'D'); self.assertIn('.env.local',item['secret_names'])
        self.assertNotIn('.env',item['secret_names'])
    @requires_gitleaks
    def test_snapshot_source_and_secret_filenames(self):
        p=self.tree('source-names')
        contents={'src/auth/reset-password/token.ts':'code', 'src/secret/settings.py':'source', '.env.example':'example', '.env.local.example':'example', 'service-secret.json':'secret', 'auth-session.json':'secret', '.env':'secret', '.env.local':'secret', 'private.key':'secret'}
        for name,value in contents.items():
            f=p/name; f.parent.mkdir(parents=True,exist_ok=True); f.write_text(value)
        git(p,'add','-f','--all'); result=k.snapshot(p); ref=result['ref']
        for name in ('src/auth/reset-password/token.ts','src/secret/settings.py','.env.example','.env.local.example'):
            self.assertEqual(git(p,'show',ref+':'+name).decode(),contents[name])
            self.assertEqual(git(p,'show',ref+'^:'+name).decode(),contents[name])
        tree=git(p,'ls-tree','-r','--name-only',ref+'^').decode().splitlines()
        for name in ('service-secret.json','auth-session.json','.env','.env.local','private.key'): self.assertNotIn(name,tree)
    @requires_gitleaks
    def test_snapshot_unborn_head_preserves_branch_and_index(self):
        p=self.base/'unborn'; p.mkdir(); cmd('git','init','-q','-b','main',str(p))
        (p/'한글.txt').write_text('working'); (p/'.env').write_text('secret')
        index=p/'.git/index'; self.assertFalse(index.exists())
        before=git(p,'status','--porcelain=v1','-z','--untracked-files=all')
        result=k.snapshot(p)
        self.assertFalse(index.exists()); self.assertEqual(before,git(p,'status','--porcelain=v1','-z','--untracked-files=all'))
        self.assertEqual(git(p,'symbolic-ref','HEAD').strip(),b'refs/heads/main')
        self.assertEqual(git(p,'show',result['ref']+':한글.txt'),b'working')
        self.assertNotIn(b'.env',git(p,'ls-tree','-r','--name-only',result['ref']))
        head=subprocess.run(['git','-C',str(p),'rev-parse','--verify','HEAD'],capture_output=True)
        self.assertNotEqual(head.returncode,0)
    def test_snapshot_broken_head_fails_closed(self):
        p=self.base/'broken-head'; p.mkdir(); cmd('git','init','-q','-b','main',str(p))
        ref=p/'.git/refs/heads/main'; ref.parent.mkdir(parents=True,exist_ok=True); ref.write_text('f'*40+'\n')
        (p/'work.txt').write_text('preserve')
        with self.assertRaises(RuntimeError): k.snapshot(p)
        self.assertEqual((p/'work.txt').read_text(),'preserve')
    def test_snapshot_corrupt_refs_do_not_write_objects_or_refs(self):
        def inventory(gitdir):
            result={}
            for root in ('objects','refs'):
                base=gitdir/root
                for folder,dirs,files in os.walk(base,followlinks=False):
                    for name in dirs+files:
                        f=Path(folder)/name; key=str(f.relative_to(gitdir))
                        if f.is_symlink(): result[key]=('link',os.readlink(f))
                        elif f.is_file(): result[key]=('file',hashlib.sha256(f.read_bytes()).hexdigest())
                        else: result[key]=('directory',)
            return result
        for kind in ('dangling-symlink','directory-file-conflict','directory-ref','noncommit-blob','broken-packed-ref'):
            with self.subTest(kind=kind):
                p=self.base/('corrupt-'+kind); p.mkdir(); cmd('git','init','-q','-b','main',str(p))
                (p/'staged.txt').write_text('staged'); git(p,'add','staged.txt')
                heads=p/'.git/refs/heads'; heads.mkdir(parents=True,exist_ok=True)
                if kind=='dangling-symlink': (heads/'main').symlink_to('missing-ref')
                elif kind=='directory-file-conflict':
                    (p/'.git/HEAD').write_text('ref: refs/heads/topic/branch\n'); (heads/'topic').write_text('blocked')
                elif kind=='directory-ref': (heads/'main').mkdir()
                elif kind=='broken-packed-ref': (p/'.git/packed-refs').write_text('# pack-refs with: peeled fully-peeled sorted\n'+'f'*40+' refs/heads/main\n')
                else:
                    blob=cmd('git','-C',str(p),'hash-object','-w','staged.txt')
                    (heads/'main').write_bytes(blob)
                before=inventory(p/'.git'); index=(p/'.git/index').read_bytes()
                packed=(p/'.git/packed-refs').read_bytes() if (p/'.git/packed-refs').exists() else None
                with self.assertRaises(RuntimeError): k.snapshot(p)
                self.assertEqual(before,inventory(p/'.git')); self.assertEqual(index,(p/'.git/index').read_bytes())
                self.assertEqual(packed,(p/'.git/packed-refs').read_bytes() if (p/'.git/packed-refs').exists() else None)
    @requires_gitleaks
    def test_snapshot_empty_index(self):
        p=self.tree('empty-index'); git(p,'rm','--cached','-r','.'); index=Path(k.gout(p,'rev-parse','--absolute-git-dir'))/'index'
        before=hashlib.sha256(index.read_bytes()).hexdigest(); result=k.snapshot(p)
        self.assertEqual(before,hashlib.sha256(index.read_bytes()).hexdigest())
        self.assertEqual(git(p,'ls-tree','-r','--name-only',result['ref']+'^'),b'')
    def test_binary_launchagent_and_malformed_fail_closed(self):
        p=self.tree('plist-한글'); launch=self.base/'launch'; launch.mkdir()
        (launch/'binary.plist').write_bytes(plistlib.dumps({'ProgramArguments':['python',str(p/'app.py')]},fmt=plistlib.FMT_BINARY))
        def fake(args,*a,**kw):
            if args[0]=='lsof': return 0,b'', ''
            if args[0]=='hc': return 0,b'{"terminals":[]}', ''
            raise AssertionError(args)
        with mock.patch.object(k,'LAUNCH',launch), mock.patch.object(k,'run',side_effect=fake): ctx=k.context()
        self.assertTrue(ctx['complete']); self.assertEqual(k.classify(p,set(),ctx)['classification'],'D')
        (launch/'bad.plist').write_bytes(b'<plist><bad>'+os.fsencode(str(p))+b'</plist>')
        with mock.patch.object(k,'LAUNCH',launch), mock.patch.object(k,'run',side_effect=fake): ctx=k.context()
        self.assertFalse(ctx['complete']); self.assertEqual(k.classify(p,set(),ctx)['classification'],'D')
        self.assertTrue(any('bad.plist' in path for path in k.classify(p,set(),ctx)['plist_refs']))
    def test_configured_main_paths_and_moved_line(self):
        config=self.base/'config.json'; config.write_text(json.dumps({'extra_repos':[str(self.repo)]}))
        self.assertEqual(k.configured_roots(config),[self.repo])
        invalid=self.base/'invalid.json'; invalid.write_text('[]')
        with self.assertRaises(ValueError): k.configured_roots(invalid)
        with mock.patch.object(k,'snapshot',return_value={'ref':'scratch'} ) as snap, mock.patch('sys.stdout'):
            code=k.main(['snapshot','--root',str(self.root),'--state-dir',str(self.base)])
        self.assertEqual(code,0); snap.assert_called_once_with(self.repo,dry_run=False,exclude=[])
        self.assertIsNone(k.MOVED_LINE.match('2026-11-06 11:27:32 NOTE copied MOVED lines'))
        self.assertEqual(k.MOVED_LINE.match('2026-11-06 11:27:32 MOVED repo mini=x').group(1),'repo')
        self.assertEqual(k.MOVED_LINE.match('2026-11-06 MOVED repo studio=x').group(1),'repo')
    def test_primary_roots_discovery_and_unmoved_close_gate(self):
        projects=self.base/'orca/projects'; projects.mkdir(parents=True)
        places=[projects/'Studio_base',self.base/'demo-studio',self.base/'agents',self.base/'system-ops',self.base/'security-ops',self.base/'registry-repo']
        for p in places: p.mkdir(); cmd('git','init','-q','-b','main',str(p))
        registry=self.base/'projects.yaml'; registry.write_text('projects:\n  example:\n    path: "'+str(places[-1])+'"\n')
        with mock.patch.object(k,'DEFAULT_MAIN_CHECKOUTS',tuple(places[2:5])), mock.patch.dict(os.environ,{'AWO_PROJECTS_FILE':str(registry)}):
            roots=k.primary_roots(self.base/'missing-config.json')
        self.assertEqual(set(roots),set(places))
        p=self.tree('not-moved'); k.adopt(p,'t87','test','2026-11-13')
        with mock.patch.object(k,'moved_roots',return_value=[]): report=k.check(self.root,self.ctx,main_paths=[])
        item=report['items'][0]; self.assertTrue(item['mini_review_required']); self.assertIn('맥미니 확인 필요',item['reasons'])
        with mock.patch.object(k,'check',return_value=report): ok,_=k.safe_close(item,self.root)
        self.assertFalse(ok); self.assertTrue(p.exists())
    def test_snapshot_explicit_shared_metadata_rejected(self):
        original=self.tree('original'); other=self.root/'repo'/'copy'; other.mkdir()
        (other/'.git').write_text((original/'.git').read_text())
        with mock.patch('sys.stdout'), mock.patch.object(k,'snapshot') as snap:
            code=k.main(['snapshot',str(original),'--root',str(self.root),'--state-dir',str(self.base/'state')])
        self.assertEqual(code,1); snap.assert_not_called()
    def test_snapshot_rejects_subdirectory(self):
        p=self.tree('sub'); (p/'folder').mkdir()
        with self.assertRaises(ValueError): k.snapshot(p/'folder')
    def test_safe_close_requires_owner_and_preserves_branch(self):
        p=self.tree('close'); report=k.check(self.root,self.ctx); item=report['items'][0]
        with mock.patch.object(k,'check',return_value=report):
            ok,_=k.safe_close(item,self.root)
        self.assertFalse(ok); self.assertTrue(p.exists())
        registry=self.base/'projects.yaml'; registry.write_text('projects:\n  sample:\n    path: "'+str(self.repo)+'"\n')
        with mock.patch.dict(os.environ,{'AWO_PROJECTS_FILE':str(registry)}), mock.patch.object(k,'ROOT',self.root):
            k.adopt(p,'t87','test','2026-11-13')
        report=k.check(self.root,self.ctx); item=report['items'][0]
        real=k.run
        def fake(args,*a,**kw):
            if args[0]=='lsof': return 1,b'',''
            return real(args,*a,**kw)
        with mock.patch.object(k,'check',return_value=report), mock.patch.object(k,'run',side_effect=fake):
            ok,why=k.safe_close(item,self.root)
        self.assertTrue(ok,why); self.assertFalse(p.exists())
        self.assertTrue(git(self.repo,'branch','--list','test/close').strip())
    def test_incomplete_awo_registration_blocks_keeper_auto_close(self):
        p=self.tree('registration-error'); k.adopt(p,'t87','test','2026-11-13')
        self.assertEqual(k.owner_for(p)['awo']['state'],'unregistered')
        report=k.check(self.root,self.ctx); item=report['items'][0]
        with mock.patch.object(k,'check',return_value=report): ok,why=k.safe_close(item,self.root)
        self.assertFalse(ok); self.assertIn('registration incomplete',why); self.assertTrue(p.exists())
    def test_adopt_metadata(self):
        p=self.tree('adopt'); result=k.adopt(p,'t87','keeper','2026-11-13')
        self.assertEqual(json.loads(result.read_text())['owner'],'t87'); self.assertFalse((p/'keeper.json').exists())

    def test_adopt_registers_one_awo_task_and_is_idempotent(self):
        p=self.tree('registered'); registry=self.base/'projects.yaml'
        registry.write_text('projects:\n  sample:\n    path: "'+str(self.repo)+'"\n    base_ref: "main"\n')
        with mock.patch.dict(os.environ,{'AWO_PROJECTS_FILE':str(registry)}), mock.patch.object(k,'ROOT',self.root):
            result=k.adopt(p,'t87','test-goal','2026-11-13')
            k.adopt(p,'t87','test-goal','2026-11-13')
        keeper=json.loads(result.read_text()); tasks=json.loads((self.repo/'.git/awo/tasks.json').read_text())
        self.assertEqual(len(tasks),1); self.assertEqual(tasks[0]['id'],keeper['awo']['task_id'])
        self.assertEqual(tasks[0]['path'],str(p)); self.assertEqual(tasks[0]['project'],'sample')
        self.assertEqual(tasks[0]['execution_manager'],'herdr'); self.assertEqual(tasks[0]['keeper_owner'],'t87')
        with mock.patch.dict(os.environ,{'AWO_PROJECTS_FILE':str(registry)}), mock.patch.object(k,'ROOT',self.root):
            with self.assertRaisesRegex(RuntimeError,'different goal'): k.adopt(p,'t87','unrelated-goal','2026-11-13')
        saved=json.loads((self.repo/'.git/awo/tasks.json').read_text())
        self.assertEqual(len(saved),1); self.assertEqual(saved[0]['goal'],'test-goal')
    def test_new_registers_task_in_awo(self):
        registry=self.base/'projects.yaml'
        registry.write_text('projects:\n  sample:\n    path: "'+str(self.repo)+'"\n    base_ref: "main"\n')
        with mock.patch.dict(os.environ,{'AWO_PROJECTS_FILE':str(registry)}), mock.patch.object(k,'ROOT',self.root):
            p=k.new(self.repo,'new-task','t87','2026-11-13',self.root)
        tasks=json.loads((self.repo/'.git/awo/tasks.json').read_text())
        self.assertEqual(len(tasks),1); self.assertEqual(tasks[0]['path'],str(p))
        self.assertEqual(k.owner_for(p)['awo']['state'],'registered')
    def test_ambiguous_registry_does_not_create_task(self):
        p=self.tree('ambiguous'); registry=self.base/'projects.yaml'
        registry.write_text('projects:\n  first:\n    path: "'+str(self.repo)+'"\n  second:\n    path: "'+str(self.repo)+'"\n')
        with mock.patch.dict(os.environ,{'AWO_PROJECTS_FILE':str(registry)}), mock.patch.object(k,'ROOT',self.root):
            with self.assertRaisesRegex(RuntimeError,'registration failed'): k.adopt(p,'t87','goal','2026-11-13')
        self.assertTrue(p.exists()); self.assertEqual(k.owner_for(p)['awo']['state'],'error')
        self.assertFalse((self.repo/'.git/awo/tasks.json').exists())
    def test_pending_dispatch_preserves_worktree_without_registration(self):
        p=self.tree('pending-dispatch'); registry=self.base/'projects.yaml'
        registry.write_text('projects:\n  sample:\n    path: "'+str(self.repo)+'"\n')
        state=self.repo/'.git/awo'; state.mkdir(exist_ok=True)
        (state/'dispatch.json').write_text(json.dumps({'schema_version':1,'state':'pending'}))
        with mock.patch.dict(os.environ,{'AWO_PROJECTS_FILE':str(registry)}), mock.patch.object(k,'ROOT',self.root):
            with self.assertRaisesRegex(RuntimeError,'registration failed'): k.adopt(p,'t87','goal','2026-11-13')
        self.assertTrue(p.exists()); self.assertFalse((state/'tasks.json').exists())

if __name__=='__main__': unittest.main()
