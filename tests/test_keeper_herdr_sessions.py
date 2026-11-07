"""Herdr and Orca session evidence must both be complete for Keeper tasks."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import awo_lifecycle as life

class HerdrSessionTests(unittest.TestCase):
    def command(self,missing=False):
        def run(argv,**kwargs):
            if argv[1]=='ls':
                body={'terminals':[{'address':'t1','state':'live','agent':'codex'},
                                   {'address':'remote/t2','state':'live','agent':'codex'}]}
            else:
                body={'address':'t1','state':'live','cwd':'/workspace/other',
                      'foreground':{'cwd':None if missing else '/workspace/task/subdir'}}
            return subprocess.CompletedProcess(argv,0,json.dumps(body),'')
        return run

    def test_herdr_foreground_descendant_blocks_worktree(self):
        with patch.object(life.subprocess,'run',side_effect=self.command()):
            herdr=life.herdr_session_snapshot()
        self.assertEqual(herdr['state'],'known')
        with patch.object(life,'herdr_session_snapshot',return_value=herdr):
            combined=life.task_session_snapshot({'execution_manager':'herdr'}, {'state':'known','terminals':[]})
        self.assertEqual(life.sessions_at(combined,'/workspace/task')['state'],'present')

    def test_unknown_orca_or_herdr_fails_closed(self):
        with patch.object(life.subprocess,'run',side_effect=self.command(missing=True)):
            herdr=life.herdr_session_snapshot()
        self.assertEqual(herdr['state'],'unknown')
        with patch.object(life,'herdr_session_snapshot',return_value=herdr):
            self.assertEqual(life.task_session_snapshot({'execution_manager':'herdr'}, {'state':'known','terminals':[]})['state'],'unknown')
        with patch.object(life,'herdr_session_snapshot',return_value={'state':'known','terminals':[]}):
            self.assertEqual(life.task_session_snapshot({'execution_manager':'herdr'}, {'state':'unknown','terminals':[]})['state'],'unknown')

    def test_malformed_herdr_listing_is_unknown(self):
        fake=subprocess.CompletedProcess(['hc','ls'],0,'[]','')
        with patch.object(life.subprocess,'run',return_value=fake):
            self.assertEqual(life.herdr_session_snapshot()['state'],'unknown')

    def test_changing_herdr_list_is_unknown(self):
        calls=0
        def run(argv,**kwargs):
            nonlocal calls
            if argv[1]=='ls':
                calls+=1; body={'terminals':[{'address':'t1','state':'live'}] if calls==1 else []}
            else: body={'address':'t1','state':'live','cwd':'/workspace','foreground':{'cwd':'/workspace'}}
            return subprocess.CompletedProcess(argv,0,json.dumps(body),'')
        with patch.object(life.subprocess,'run',side_effect=run):
            self.assertEqual(life.herdr_session_snapshot()['state'],'unknown')

if __name__=='__main__': unittest.main()
