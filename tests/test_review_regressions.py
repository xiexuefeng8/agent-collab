"""Concrete edge cases found in the independent release review."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from test_reliability import LocalCase, ROOT
import cast
from ac_runs import Redactor

class ReviewRegressions(LocalCase):
    def test_restore_works_when_current_json_is_broken(self):
        backup=self.base/'good.bak';backup.write_bytes(self.config_path.read_bytes())
        self.config_path.write_text('{broken')
        p=self.cli('config','restore',str(backup))
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertEqual(json.loads(self.config_path.read_text()),self.config)
    def test_malformed_multiline_json_does_not_promote_inner_result(self):
        self.assertEqual(cast._extract_json_object('notice\n{"junk":\n  {"result":"buried"}'),{})
    def test_unknown_backend_completion_is_not_success(self):
        self.add_fake('one',body='import json;print(json.dumps({"result":"partial","status":"running"}))')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(json.loads(p.stdout)['result']['answer'],'partial')
    def test_acp_requires_stop_reason(self):
        self.add_fake('one','acp',ACP_BASE.replace("{'stopReason':'end_turn'}","{}"))
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(json.loads(p.stdout)['result']['answer'],'visible')
    def test_codex_nonzero_stdout_is_saved_as_partial(self):
        self.add_fake('one','codex','import sys;print("partial answer");sys.exit(7)')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertNotEqual(p.returncode,0)
        r=json.loads(p.stdout)
        self.assertEqual(r['result']['answer'].strip(),'partial answer')
        self.assertEqual(r['result']['exit_code'],7)
    def test_string_error_is_terminal_without_traceback(self):
        self.add_fake('one','openclaw','import json;print(json.dumps({"ok":False,"error":"quota exceeded"}))')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertNotEqual(p.returncode,0)
        self.assertNotIn('Traceback',p.stderr)
        r=json.loads(p.stdout);self.assertEqual(r['status'],'failed');self.assertEqual(r['error']['category'],'quota')
    def test_error_stderr_and_bearer_headers_are_redacted(self):
        self.add_fake('one',body='import json,os;print(json.dumps({"is_error":True,"result":"quota exhausted "+os.environ["CUSTOM_PROVIDER_TOKEN"]}))')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json',CUSTOM_PROVIDER_TOKEN='SampleTokenAB12')
        self.assertNotIn('SampleTokenAB12',p.stdout+p.stderr)
        self.assertNotIn('OtherTokenXY98',Redactor().text('Authorization: Bearer OtherTokenXY98'))
    def test_invalid_stderr_bytes_do_not_mask_primary_error(self):
        self.add_fake('one',body='import json,os;os.write(2,b"\\xff");print(json.dumps({"is_error":True,"result":"quota exhausted"}))')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(json.loads(p.stdout)['error']['category'],'quota')
    def test_probe_honors_pause_and_failed_completion(self):
        self.add_fake('one',body='from pathlib import Path;import json,sys;Path("probe.txt").write_text("ok");print(json.dumps({"is_error":True,"result":"quota exhausted"}));sys.exit(2)')
        self.cli('pause','one')
        self.cli('test','one')
        self.assertEqual(len(list((self.base/'runs').glob('*/record.json'))),0)
        self.cli('unpause','one')
        self.cli('test','one')
        cfg=json.loads(self.config_path.read_text())
        self.assertFalse(cfg['tested']['one']['answers'])
        self.assertFalse(cfg['tested']['one']['writes'])
    def test_probe_respects_daily_call_budget(self):
        self.add_fake('one');self.config['members']['one']['limits']={'daily_calls':1};self.write_config()
        self.cli('test','one');self.cli('test','one')
        self.assertEqual(len(list((self.base/'runs').glob('*/record.json'))),1)
    def test_fallback_skips_member_in_cooldown(self):
        self.add_fake('one',body='import json;print(json.dumps({"is_error":True,"result":"quota exhausted"}))');self.add_fake('two')
        self.config['scenes']['ask']={'order':['one','two'],'fallback':['two']};self.write_config()
        (self.base/'state.json').write_text(json.dumps({'rounds':{},'failed':{'two':{'at':time.time(),'why':'rate limited','cooldown_until':time.time()+600}}}))
        p=self.cli('run','ask',str(self.folder),'task','--json',AGENT_CAST_RETRY_COOLDOWN='100')
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(len(list((self.base/'runs').glob('*/record.json'))),1)
    def test_granted_effectful_permission_prevents_fallback(self):
        body=ACP_BASE.replace("result={'stopReason':'end_turn'}",'''print(json.dumps({'id':99,'method':'session/request_permission','params':{'toolCall':{'kind':'execute','title':'external operation'},'options':[{'optionId':'allow','kind':'allow_once'}]}}),flush=True)
  sys.stdin.readline()
  print(json.dumps({'id':m['id'],'error':{'message':'quota exceeded'}}),flush=True)
  continue''')
        self.add_fake('one','acp',body);self.add_fake('two')
        self.config['scenes']['ask']={'order':['one','two'],'fallback':['two']};self.write_config()
        p=self.cli('run','ask',str(self.folder),'task','--json')
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(len(list((self.base/'runs').glob('*/record.json'))),1)
    def test_changed_env_file_or_scene_cannot_resume_old_identity(self):
        self.add_fake('one');profile=self.base/'account.env';profile.write_text('PROFILE=first\n')
        self.config['members']['one']['env_file']=str(profile);self.write_config()
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json');self.assertEqual(p.returncode,0,p.stderr)
        rid=json.loads(p.stdout)['id'];profile.write_text('PROFILE=second\n')
        self.assertNotEqual(self.cli('resume',rid,'continue').returncode,0)
        profile.write_text('PROFILE=first\n')
        self.config['scenes']['ask']={'set':{'one':{'model':'other'}}};self.write_config()
        self.assertNotEqual(self.cli('resume',rid,'continue').returncode,0)
    def test_agy_contradictory_firm_effort_rejected_before_launch(self):
        self.add_fake('one','agy','import json;print(json.dumps({"response":"ok"}))')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--model','example-low','--effort','high','--json')
        self.assertNotEqual(p.returncode,0)
    def test_cancel_settles_daily_seconds_reservation(self):
        self.add_fake('one',body='from pathlib import Path;import time;Path("ready").write_text("1");time.sleep(10)')
        self.config['members']['one']['limits']={'daily_seconds':6};self.write_config()
        p=subprocess.Popen([sys.executable,str(ROOT/'cast.py'),'run','ask',str(self.folder),'task','--to','one','--json'],env=self.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            until=time.monotonic()+3
            while time.monotonic()<until and not (self.folder/'ready').exists():time.sleep(.02)
            self.assertTrue((self.folder/'ready').exists())
            path=next((self.base/'runs').glob('*/record.json'));self.cli('cancel',path.parent.name)
            p.communicate(timeout=5)
            state=json.loads((self.base/'state.json').read_text());day=next(iter(state['budgets']))
            self.assertEqual(state['budgets'][day]['one']['reserved'],{})
        finally:
            if p.poll() is None:p.kill()
            p.communicate()
    def test_acp_large_prompt_write_is_bounded(self):
        body=ACP_BASE.replace("if method=='session/prompt':", "if method=='session/prompt':").replace("print(json.dumps({'id':m['id'],'result':result}),flush=True)","print(json.dumps({'id':m['id'],'result':result}),flush=True)\n if method=='session/new':\n  import time;time.sleep(2)")
        self.add_fake('one','acp',body);task=self.base/'large.txt';task.write_text('x'*800000)
        start=time.monotonic();p=self.cli('run','ask',str(self.folder),str(task),'--to','one','--json',AGENT_CAST_TIMEOUT='0.01')
        self.assertLess(time.monotonic()-start,1.8)
        self.assertNotEqual(p.returncode,0)
    def test_term_ignoring_descendant_cannot_write_after_timeout(self):
        if os.name!='posix':self.skipTest('POSIX process-group contract')
        child='import signal,time;from pathlib import Path;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(1.4);Path("late").write_text("bad")'
        body='import subprocess,sys,time;subprocess.Popen([sys.executable,"-c",'+repr(child)+']);time.sleep(.1);print("{}")'
        self.add_fake('one',body=body)
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json',AGENT_CAST_TIMEOUT='0.005')
        time.sleep(1.5)
        self.assertFalse((self.folder/'late').exists())

ACP_BASE='''import json,sys
for line in sys.stdin:
 m=json.loads(line);method=m.get('method');result={}
 if method=='initialize':result={'agentCapabilities':{}}
 if method=='session/new':result={'sessionId':'s'}
 if method=='session/prompt':
  print(json.dumps({'method':'session/update','params':{'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'visible'}}}}),flush=True)
  result={'stopReason':'end_turn'}
 print(json.dumps({'id':m['id'],'result':result}),flush=True)
'''

class AdditionalReviewContracts(LocalCase):
    def test_malformed_state_does_not_reset_budgets(self):
        self.add_fake('one')
        path=self.base/'state.json';path.write_text('{broken')
        p=self.cli('run','ask',str(self.folder),'task','--to','one')
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(path.read_text(),'{broken')
    def test_empty_native_failures_preserve_actual_exit_code(self):
        for kind in ('claude','agy','zcode'):
            with self.subTest(kind=kind):
                self.add_fake(kind,kind,'import sys;print("connection failed",file=sys.stderr);sys.exit(7)')
                p=self.cli('run','ask',str(self.folder),'task','--to',kind,'--json')
                self.assertNotEqual(p.returncode,0)
                self.assertEqual(json.loads(p.stdout)['result'].get('exit_code'),7)
    def test_replacement_member_does_not_receive_old_health(self):
        self.add_fake('one',body='from pathlib import Path;import time,json;Path("ready").write_text("1");time.sleep(.6);print(json.dumps({"result":"ok"}))')
        p=subprocess.Popen([sys.executable,str(ROOT/'cast.py'),'run','work',str(self.folder),'task','--to','one','--json'],env=self.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            until=time.monotonic()+3
            while time.monotonic()<until and not (self.folder/'ready').exists():time.sleep(.02)
            self.assertTrue((self.folder/'ready').exists())
            self.config['members']['one']['model']='replacement';self.write_config()
            (self.base/'state.json').write_text(json.dumps({'rounds':{},'failed':{'one':{'at':time.time(),'why':'replacement failed'}}}))
            p.communicate(timeout=5)
            self.assertNotIn('one',json.loads(self.config_path.read_text())['tested'])
            self.assertIn('one',json.loads((self.base/'state.json').read_text())['failed'])
        finally:
            if p.poll() is None:p.kill()
            p.communicate()
    def test_secondary_log_failure_preserves_quota_error(self):
        from unittest.mock import patch
        import contextlib,io
        from ac_runs import RunHandle
        self.add_fake('one',body='import json,sys;print("diagnostic",file=sys.stderr);print(json.dumps({"is_error":True,"result":"quota exhausted"}))')
        original=RunHandle.material
        def save(handle,name,text):
            if name=='backend.log' and text:raise OSError('storage unavailable')
            return original(handle,name,text)
        with patch.dict(os.environ,self.env),patch.object(RunHandle,'material',save),contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(cast.Fail):cast.run(['ask',str(self.folder),'task','--to','one','--json'])
        r=json.loads(next((self.base/'runs').glob('*/record.json')).read_text())
        self.assertEqual(r['error']['category'],'quota')
        self.assertTrue(r['cleanup_errors'])
    def test_explicit_acp_resume_effort_requires_evidence(self):
        self.add_fake('one','acp',ACP_BASE.replace("'agentCapabilities':{}","'agentCapabilities':{'sessionCapabilities':{'resume':{}}}"))
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--resume','s','--effort','high','--json')
        self.assertNotEqual(p.returncode,0)
    def test_initial_material_failure_still_finalizes(self):
        from unittest.mock import patch
        import contextlib,io
        from ac_runs import RunHandle
        self.add_fake('one')
        original=RunHandle.material
        def save(handle,name,text):
            if name=='task.txt':raise OSError('task material write failed')
            return original(handle,name,text)
        with patch.dict(os.environ,self.env),patch.object(RunHandle,'material',save),contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(cast.Fail):cast.run(['ask',str(self.folder),'task','--to','one','--json'])
        r=json.loads(next((self.base/'runs').glob('*/record.json')).read_text())
        self.assertEqual(r['status'],'failed')
        self.assertFalse(r['change_check_complete'])
