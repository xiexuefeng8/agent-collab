"""Local routing and budget contracts; no paid model calls."""
import json
import os
import subprocess
import sys
import time
from test_reliability import LocalCase, ROOT

class RoutingTests(LocalCase):
    def test_pause_excludes_default_and_blocks_named(self):
        self.add_fake('one');self.add_fake('two')
        self.assertEqual(self.cli('pause','one').returncode,0)
        p=self.cli('run','ask',str(self.folder),'task','--json')
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertEqual(json.loads(p.stdout)['identity']['member'],'two')
        self.assertNotEqual(self.cli('run','ask',str(self.folder),'task','--to','one').returncode,0)
        self.assertEqual(self.cli('unpause','one').returncode,0)
        self.assertEqual(self.cli('run','ask',str(self.folder),'task','--to','one').returncode,0)
    def test_expired_pause_is_available(self):
        self.add_fake('one')
        self.assertEqual(self.cli('pause','one','--until','2000-01-01T00:00:00+08:00').returncode,0)
        self.assertEqual(self.cli('run','ask',str(self.folder),'task','--to','one').returncode,0)
    def test_daily_calls_reservation_is_atomic_and_survives_prune(self):
        self.add_fake('one',body='import time,json;time.sleep(.5);print(json.dumps({"result":"ok"}))')
        self.config['members']['one']['limits']={'daily_calls':1}
        self.write_config()
        args=[sys.executable,str(ROOT/'cast.py'),'run','ask',str(self.folder),'task','--to','one','--json']
        ps=[subprocess.Popen(args,env=self.env,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE) for _ in range(2)]
        outputs=[p.communicate(timeout=10) for p in ps]
        self.assertEqual(sum(p.returncode==0 for p in ps),1,outputs)
        self.assertEqual(self.cli('prune','--keep','0').returncode,0)
        self.assertNotEqual(self.cli('run','ask',str(self.folder),'task','--to','one').returncode,0)
    def test_daily_seconds_limits_backend_runtime(self):
        self.add_fake('one',body='import time;time.sleep(10)')
        self.config['members']['one']['limits']={'daily_seconds':0.4}
        self.write_config()
        started=time.monotonic()
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertLess(time.monotonic()-started,3)
        result=json.loads(p.stdout)
        self.assertEqual(result['status'],'failed')
        self.assertEqual(result['error']['category'],'local_budget')
        self.assertNotIn('one',json.loads((self.base/'state.json').read_text())['failed'])
    def test_quota_classification_and_cooldown(self):
        self.add_fake('one',body='import json;print(json.dumps({"is_error":True,"result":"API key daily quota exceeded"}))')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json',AGENT_CAST_RETRY_COOLDOWN='100')
        self.assertNotEqual(p.returncode,0)
        state=json.loads((self.base/'state.json').read_text())
        self.assertEqual(state['failed']['one'].get('category'),'quota')
        self.assertNotIn('登录命令是',p.stderr)
    def test_fallback_opt_in_only_and_named_never_switches(self):
        self.add_fake('one',body='import json;print(json.dumps({"is_error":True,"result":"daily quota exceeded"}))')
        self.add_fake('two')
        self.config['scenes']['ask']={'order':['one','two'],'fallback':['two']}
        self.write_config()
        p=self.cli('run','ask',str(self.folder),'task','--json')
        self.assertEqual(p.returncode,0,p.stderr)
        r=json.loads(p.stdout)
        self.assertEqual(r['identity']['member'],'two')
        self.assertIsNotNone(r['parent_run'])
        self.assertIn('回退',p.stderr)
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(json.loads(p.stdout)['identity']['member'],'one')
    def test_read_fallback_stops_after_observed_write(self):
        self.add_fake('one',body='from pathlib import Path;import json;Path("changed").write_text("x");print(json.dumps({"is_error":True,"result":"quota exceeded"}))')
        self.add_fake('two')
        self.config['scenes']['ask']={'order':['one','two'],'fallback':['two']};self.write_config()
        p=self.cli('run','ask',str(self.folder),'task','--json')
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(len(list((self.base/'runs').glob('*/record.json'))),1)
    def test_work_never_replays_to_fallback(self):
        self.add_fake('one',body='import sys;print("network error",file=sys.stderr);sys.exit(1)');self.add_fake('two')
        self.config['scenes']['work']={'order':['one','two'],'fallback':['two']};self.write_config()
        p=self.cli('run','work',str(self.folder),'task','--json')
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(len(list((self.base/'runs').glob('*/record.json'))),1)
