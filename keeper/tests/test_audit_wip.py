import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import audit_wip
from gitleaks_support import requires_gitleaks

class AuditTests(unittest.TestCase):
    @requires_gitleaks
    def test_report_before_deletion_and_other_refs_preserved(self):
        with tempfile.TemporaryDirectory(prefix='keeper-audit-test-') as d:
            repo=Path(d)/'repo'; repo.mkdir(); report=Path(d)/'findings.json'
            def git(*args):
                return subprocess.run(['git','-C',str(repo),*args],check=True,capture_output=True).stdout.decode().strip()
            git('init','-q','-b','main'); git('config','user.name','Test'); git('config','user.email','test@example.invalid')
            (repo/'safe.txt').write_text('safe\n'); git('add','safe.txt'); git('commit','-qm','base')
            head=git('rev-parse','HEAD'); git('update-ref','refs/wip/clean',head)
            (repo/'ordinary.txt').write_text('aws_access_key_id = '+'AKIA'+'ABCDEFGHIJKLMNOP'+'\n')
            git('add','ordinary.txt'); tree=git('write-tree')
            secret_commit=git('commit-tree',tree,'-p',head,'-m','scratch')
            git('update-ref','refs/wip/bad',secret_commit)
            with mock.patch.object(audit_wip,'repos',return_value=([repo],[])), mock.patch.object(sys,'argv',['audit_wip','--report',str(report)]), contextlib.redirect_stdout(io.StringIO()):
                audit_wip.main()
            data=json.loads(report.read_text()); refs={r['ref']:r for r in data['repositories'][0]['refs']}
            self.assertEqual(refs['refs/wip/bad']['findings'][0]['path'],'ordinary.txt')
            self.assertFalse(refs['refs/wip/bad']['findings'][0]['head_tracked'])
            self.assertEqual(git('rev-parse','refs/wip/bad'),secret_commit)
            data['review_status']='PASS'; report.write_text(json.dumps(data))
            with mock.patch.object(sys,'argv',['audit_wip','--report',str(report),'--apply']), contextlib.redirect_stdout(io.StringIO()):
                audit_wip.main()
            self.assertEqual(git('rev-parse','refs/wip/clean'),head)
            self.assertEqual(git('rev-parse','HEAD'),head)
            self.assertNotEqual(subprocess.run(['git','-C',str(repo),'show-ref','--verify','--quiet','refs/wip/bad']).returncode,0)
            data=json.loads(report.read_text()); self.assertEqual(next(r for r in data['repositories'][0]['refs'] if r['ref']=='refs/wip/bad')['status'],'deleted')

    def test_incomplete_evidence_blocks_deletion(self):
        with tempfile.TemporaryDirectory(prefix='keeper-audit-incomplete-') as d:
            report=Path(d)/'findings.json'
            report.write_text(json.dumps({'scan_complete':False,'repositories':[],'discovery_errors':[]}))
            with mock.patch.object(sys,'argv',['audit_wip','--report',str(report),'--apply']):
                with self.assertRaisesRegex(RuntimeError,'complete evidence'): audit_wip.main()

    def test_pending_review_blocks_deletion(self):
        with tempfile.TemporaryDirectory(prefix='keeper-audit-pending-') as d:
            report=Path(d)/'findings.json'
            report.write_text(json.dumps({'scan_complete':True,'review_status':'pending','repositories':[],'discovery_errors':[]}))
            with mock.patch.object(sys,'argv',['audit_wip','--report',str(report),'--apply']):
                with self.assertRaisesRegex(RuntimeError,'Antigravity PASS'): audit_wip.main()

    def test_retry_invalidates_previous_review(self):
        with tempfile.TemporaryDirectory(prefix='keeper-audit-retry-') as d:
            report=Path(d)/'findings.json'
            report.write_text(json.dumps({'scan_complete':True,'review_status':'PASS','repositories':[],'discovery_errors':[]}))
            with mock.patch.object(sys,'argv',['audit_wip','--report',str(report),'--retry-failed']), contextlib.redirect_stdout(io.StringIO()): audit_wip.main()
            self.assertEqual(json.loads(report.read_text())['review_status'],'pending')

    @requires_gitleaks
    def test_unborn_head_is_not_an_inspection_failure(self):
        with tempfile.TemporaryDirectory(prefix='keeper-audit-unborn-') as d:
            repo=Path(d)
            def git(*args):
                return subprocess.run(['git','-C',str(repo),*args],check=True,capture_output=True).stdout.decode().strip()
            git('init','-q','-b','main'); git('config','user.name','Test'); git('config','user.email','test@example.invalid')
            (repo/'safe.txt').write_text('safe\n'); git('add','safe.txt')
            sha=git('commit-tree',git('write-tree'),'-m','scratch')
            self.assertEqual(audit_wip.scan_ref(repo,'refs/wip/test',sha),[])

    def test_per_tree_timeout_is_forwarded(self):
        with tempfile.TemporaryDirectory(prefix='keeper-audit-timeout-') as d:
            repo=Path(d)
            def git(*args): return subprocess.run(['git','-C',str(repo),*args],check=True,capture_output=True).stdout.decode().strip()
            git('init','-q','-b','main'); git('config','user.name','Test'); git('config','user.email','test@example.invalid')
            (repo/'safe').write_text('safe'); git('add','safe'); git('commit','-qm','base')
            git('update-ref','refs/wip/test',git('rev-parse','HEAD'))
            with mock.patch.object(audit_wip,'scan_ref',return_value=[]) as scan:
                audit_wip.scan_repo(repo,timeout=1800)
            self.assertEqual(scan.call_args.kwargs['timeout'],1800)

    def test_changed_ref_is_not_deleted(self):
        with tempfile.TemporaryDirectory(prefix='keeper-audit-cas-') as d:
            repo=Path(d)/'repo'; repo.mkdir(); report=Path(d)/'report.json'
            def git(*args): return subprocess.run(['git','-C',str(repo),*args],check=True,capture_output=True).stdout.decode().strip()
            git('init','-q','-b','main'); git('config','user.name','Test'); git('config','user.email','test@example.invalid')
            (repo/'safe').write_text('safe'); git('add','safe'); git('commit','-qm','base')
            head=git('rev-parse','HEAD'); old=git('commit-tree',git('write-tree'),'-p',head,'-m','older')
            git('update-ref','refs/wip/test',head)
            report.write_text(json.dumps({'scan_complete':True,'review_status':'PASS','discovery_errors':[], 'repositories':[{'repository':str(repo),'refs':[{'ref':'refs/wip/test','commit':old,'findings':[{'path':'x','rules':['test'],'head_tracked':False}],'status':'retained'}]}]}))
            with mock.patch.object(sys,'argv',['audit_wip','--report',str(report),'--apply']), contextlib.redirect_stdout(io.StringIO()): audit_wip.main()
            self.assertEqual(git('rev-parse','refs/wip/test'),head)
            self.assertEqual(json.loads(report.read_text())['repositories'][0]['refs'][0]['status'],'delete_failed')

    def test_report_cannot_delete_a_branch(self):
        with tempfile.TemporaryDirectory(prefix='keeper-audit-branch-') as d:
            repo=Path(d)/'repo'; repo.mkdir(); report=Path(d)/'report.json'
            def git(*args): return subprocess.run(['git','-C',str(repo),*args],check=True,capture_output=True).stdout.decode().strip()
            git('init','-q','-b','main'); git('config','user.name','Test'); git('config','user.email','test@example.invalid')
            (repo/'safe').write_text('safe'); git('add','safe'); git('commit','-qm','base'); head=git('rev-parse','HEAD')
            report.write_text(json.dumps({'scan_complete':True,'review_status':'PASS','discovery_errors':[], 'repositories':[{'repository':str(repo),'refs':[{'ref':'refs/heads/main','commit':head,'findings':[{'path':'x','rules':['test']}],'status':'retained'}]}]}))
            with mock.patch.object(sys,'argv',['audit_wip','--report',str(report),'--apply']), contextlib.redirect_stdout(io.StringIO()): audit_wip.main()
            self.assertEqual(git('rev-parse','HEAD'),head)
            self.assertEqual(json.loads(report.read_text())['repositories'][0]['refs'][0]['status'],'delete_failed')

    def test_symbolic_snapshot_ref_does_not_delete_its_target(self):
        with tempfile.TemporaryDirectory(prefix='keeper-audit-symref-') as d:
            repo=Path(d)/'repo'; repo.mkdir(); report=Path(d)/'report.json'
            def git(*args): return subprocess.run(['git','-C',str(repo),*args],check=True,capture_output=True).stdout.decode().strip()
            git('init','-q','-b','main'); git('config','user.name','Test'); git('config','user.email','test@example.invalid')
            (repo/'safe').write_text('safe'); git('add','safe'); git('commit','-qm','base'); head=git('rev-parse','HEAD')
            git('symbolic-ref','refs/wip/sym','refs/heads/main')
            report.write_text(json.dumps({'scan_complete':True,'review_status':'PASS','discovery_errors':[], 'repositories':[{'repository':str(repo),'refs':[{'ref':'refs/wip/sym','commit':head,'findings':[{'path':'x','rules':['test']}],'status':'retained'}]}]}))
            with mock.patch.object(sys,'argv',['audit_wip','--report',str(report),'--apply']), contextlib.redirect_stdout(io.StringIO()): audit_wip.main()
            self.assertEqual(git('rev-parse','refs/heads/main'),head)

if __name__=='__main__': unittest.main()
