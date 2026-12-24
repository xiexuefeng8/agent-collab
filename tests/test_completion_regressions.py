"""Regressions from independent completion review; local fake producers only."""
import json
import os
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
from sandbox_test_support import require_sandbox
from test_reliability import LocalCase, ROOT, cast


class CompletionRegressionTests(LocalCase):
    def test_codex_answer_file_obeys_output_limit(self):
        self.add_fake('one','codex','import sys;from pathlib import Path;Path(sys.argv[sys.argv.index("-o")+1]).write_text("a"*20000)')
        result=self.cli('run','ask',str(self.folder),'task','--to','one','--max-output-bytes','1000','--json')
        self.assertNotEqual(result.returncode,0)
        record=json.loads(result.stdout)
        self.assertEqual(record['error']['category'],'resource_limit')
        self.assertEqual(record['result']['answer'],'a'*1000)
        self.assertTrue(record['result']['output_incomplete'])

    def test_preview_binds_normalized_session_and_rejects_another(self):
        self.add_fake('one')
        args=('ask',str(self.folder),'task','--to','one','--json')
        a=json.loads(self.cli('preview',*args,'--resume','one:session-a').stdout)
        same=json.loads(self.cli('preview',*args,'--resume','session-a').stdout)
        b=json.loads(self.cli('preview',*args,'--resume','session-b').stdout)
        self.assertEqual(a['fingerprint'],same['fingerprint'])
        self.assertNotEqual(a['fingerprint'],b['fingerprint'])
        p=self.cli('run',*args,'--resume','session-b','--expect',a['fingerprint'])
        self.assertEqual(p.returncode,1,p.stderr)
        self.assertFalse((self.base/'runs').exists())

    def test_preview_accepts_literal_separator(self):
        self.add_fake('one')
        p=self.cli('preview','ask',str(self.folder),'--to','one','--','--literal-task')
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertEqual(json.loads(p.stdout)['member'],'one')
        self.assertFalse((self.base/'runs').exists())

    def test_expected_plan_permits_its_explicit_fallback(self):
        self.add_fake('one',body='import sys;print("network connection failed",file=sys.stderr);sys.exit(2)')
        self.add_fake('two')
        self.config['scenes']['ask']={'order':['one','two'],'fallback':['two']}
        self.write_config()
        args=('ask',str(self.folder),'task','--json')
        preview=self.cli('preview',*args)
        self.assertEqual(preview.returncode,0,preview.stderr)
        expected=json.loads(preview.stdout)['fingerprint']
        p=self.cli('run',*args,'--expect',expected)
        self.assertEqual(p.returncode,0,p.stderr)
        record=json.loads(p.stdout)
        self.assertEqual(record['identity']['member'],'two')
        self.assertTrue(record['parent_run'])

    def test_fallback_configuration_change_invalidates_preview(self):
        self.add_fake('one'); self.add_fake('two')
        self.config['scenes']['ask']={'order':['one','two'],'fallback':['two']}
        self.write_config()
        args=('ask',str(self.folder),'task','--json')
        expected=json.loads(self.cli('preview',*args).stdout)['fingerprint']
        self.config['members']['two']['model']='other-model'; self.write_config()
        p=self.cli('run',*args,'--expect',expected)
        self.assertEqual(p.returncode,1,p.stderr)
        self.assertFalse((self.base/'runs').exists())

    def test_cleanup_error_survives_resource_error_translation(self):
        terminator=cast._terminate_process
        def terminate_with_error(proc):
            terminator(proc)
            raise cast.Fail('fixture cleanup failure',2,'cleanup')
        with tempfile.TemporaryFile('w+',encoding='utf-8') as log:
            with patch.object(cast,'_terminate_process',terminate_with_error), \
                 patch.object(cast.EXECUTION,'max_output_bytes',1000,create=True), \
                 patch.object(cast.EXECUTION,'cleanup_notes',[],create=True), \
                 patch.object(cast.EXECUTION,'cancel_check',None,create=True):
                with self.assertRaises(cast.Fail) as error:
                    cast._run_subprocess([sys.executable,'-c','import sys,time;sys.stdout.write("x"*20000);sys.stdout.flush();time.sleep(5)'],
                        cwd=str(self.folder),env=self.env,stdin_data=None,stderr=log,timeout=2)
                self.assertEqual(error.exception.category,'resource_limit')
                self.assertIn('fixture cleanup failure',' '.join(cast.EXECUTION.cleanup_notes))

    def test_acp_model_time_does_not_include_initialization(self):
        body='''import json,sys,time
for line in sys.stdin:
 m=json.loads(line); result={}
 if m.get('method')=='initialize': time.sleep(.3);result={'agentCapabilities':{}}
 if m.get('method')=='session/new': result={'sessionId':'timed'}
 if m.get('method')=='session/prompt':
  print(json.dumps({'method':'session/update','params':{'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'done'}}}}),flush=True)
  result={'stopReason':'end_turn'}
 print(json.dumps({'id':m['id'],'result':result}),flush=True)
'''
        self.add_fake('one','acp',body)
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertEqual(p.returncode,0,p.stderr)
        t=json.loads(p.stdout)['timings']
        self.assertGreater(t['startup'],0); self.assertGreater(t['parse'],0)
        self.assertGreaterEqual(t['handshake'],.3)
        self.assertGreaterEqual(t['backend'],t['model']+t['handshake']*.95)

    def test_overlapping_write_tasks_are_rejected_before_dispatch(self):
        ready=self.base/'ready'
        self.add_fake('one',body='from pathlib import Path;import time;Path('+repr(str(ready))+').write_text("yes");time.sleep(20)')
        sub=self.folder/'sub'; sub.mkdir()
        first=subprocess.Popen([sys.executable,str(ROOT/'cast.py'),'run','work',str(self.folder),'task','--to','one','--json'],
            env=self.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            until=time.monotonic()+6
            while not ready.exists() and time.monotonic()<until and first.poll() is None: time.sleep(.03)
            self.assertTrue(ready.exists())
            for folder in (self.folder,sub):
                p=self.cli('run','work',str(folder),'task','--to','one','--json')
                self.assertEqual(p.returncode,1,p.stderr)
                self.assertIn('重叠目录',p.stderr)
        finally:
            records=list((self.base/'runs').glob('*/record.json'))
            if records: self.cli('cancel',records[0].parent.name)
            try: first.communicate(timeout=8)
            except subprocess.TimeoutExpired: first.kill(); first.communicate()

    def test_strict_codex_can_write_its_result_in_scratch(self):
        require_sandbox()
        body='''import sys
from pathlib import Path
print('sandbox: workspace-write',file=sys.stderr)
print('reasoning effort: medium',file=sys.stderr)
Path(sys.argv[sys.argv.index('-o')+1]).write_text('answer')
'''
        self.add_fake('one','codex',body)
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--strict-read-only','--json')
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertEqual(json.loads(p.stdout)['result']['answer'],'answer')

    def test_status_reports_real_output_before_completion(self):
        self.add_fake('one',body='import sys,time;print("early output",flush=True);time.sleep(20)')
        p=subprocess.Popen([sys.executable,str(ROOT/'cast.py'),'run','ask',str(self.folder),'task','--to','one','--json'],
            env=self.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        rid=None
        try:
            until=time.monotonic()+6; observed={}
            while time.monotonic()<until and p.poll() is None:
                records=list((self.base/'runs').glob('*/record.json'))
                if records:
                    rid=records[0].parent.name
                    status=self.cli('status',rid)
                    if status.returncode==0:
                        observed=json.loads(status.stdout).get('progress',{})
                        if observed.get('stdout_bytes',0)>0: break
                time.sleep(.1)
            self.assertGreater(observed.get('stdout_bytes',0),0)
            self.assertIsNone(p.poll())
            self.assertEqual(observed['heartbeat_kind'],'owner_liveness')
        finally:
            if rid: self.cli('cancel',rid)
            try: p.communicate(timeout=8)
            except subprocess.TimeoutExpired: p.kill();p.communicate()

    def test_strict_boundary_scan_obeys_file_limit(self):
        import ac_isolation
        (self.folder/'a').write_text('a'); (self.folder/'b').write_text('b')
        with patch.object(ac_isolation,'strict_capability',return_value={'supported':True}):
            with self.assertRaisesRegex(ac_isolation.IsolationError,'budget'):
                ac_isolation.wrap_command([sys.executable],str(self.folder),max_files=1)

    def test_prune_retains_unknown_run_state(self):
        self.add_fake('one')
        completed=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        record=json.loads(completed.stdout)
        path=self.base/'runs'/record['id']/'record.json'
        record['status']='future_unknown_state'; path.write_text(json.dumps(record))
        p=self.cli('prune','--keep','0','--days','0')
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertTrue(path.exists(),'unknown status cannot establish safe retention deletion')

    def test_fallback_scene_override_invalidates_preview(self):
        self.add_fake('one');self.add_fake('two')
        self.config['scenes']['ask']={'order':['one','two'],'fallback':['two'],'set':{'two':{'model':'before','effort':'medium'}}}
        self.write_config()
        args=('ask',str(self.folder),'task','--json')
        expected=json.loads(self.cli('preview',*args).stdout)['fingerprint']
        for field,value in [('model','after'),('effort','high')]:
            with self.subTest(field=field):
                self.config['scenes']['ask']['set']['two']={'model':'before','effort':'medium'}
                self.config['scenes']['ask']['set']['two'][field]=value
                self.write_config()
                p=self.cli('run',*args,'--expect',expected)
                self.assertEqual(p.returncode,1,p.stderr)
                self.assertFalse((self.base/'runs').exists())
