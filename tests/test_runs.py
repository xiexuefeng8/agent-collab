"""Run management integration contracts using local fake CLIs."""
import json
import os
import subprocess
import sys
from test_reliability import LocalCase, ROOT

class RunTests(LocalCase):
    def records(self):
        return sorted((self.base/'runs').glob('*/record.json'))
    def test_json_success_and_local_management(self):
        self.add_fake('one')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertEqual(p.returncode,0,p.stderr)
        result=json.loads(p.stdout)
        self.assertEqual(result['status'],'succeeded')
        self.assertIsNone(result['result']['usage'])
        rid=result['id']
        self.assertEqual(json.loads(self.cli('status',rid).stdout)['id'],rid)
        self.assertIn('answer',self.cli('result',rid).stdout)
        self.assertEqual(len(json.loads(self.cli('list','--json').stdout)),1)
        self.assertEqual(self.cli('doctor').returncode,0)
        self.assertEqual(len(self.records()),1,'doctor must not launch a model')
    def test_failed_and_timed_out_have_terminal_records(self):
        self.add_fake('one',body='import json,sys; print(json.dumps({"result":"partial"}));sys.exit(4)')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertNotEqual(p.returncode,0)
        records=self.records()
        self.assertEqual(len(records),1)
        record=json.loads(records[0].read_text())
        self.assertEqual(record['status'],'failed')
        self.assertEqual(record['result']['answer'],'partial')
        self.add_fake('one',body='import time; time.sleep(20)')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json',AGENT_CAST_TIMEOUT='0.005')
        self.assertEqual(len(self.records()),2)
        self.assertIn('timed_out',[json.loads(p.read_text())['status'] for p in self.records()])
    def test_persisted_materials_metadata_and_logs_redact_secrets(self):
        self.add_fake('one',body='import json,os,sys;print(os.environ["CUSTOM_PROVIDER_TOKEN"],file=sys.stderr);print(json.dumps({"result":os.environ["CUSTOM_PROVIDER_TOKEN"]}))')
        self.config['members']['one']['gateway']='https://user:password@example.test/api?key=hidden'
        self.config['members']['one']['account_label']='personal subscription'
        self.write_config()
        p=self.cli('run','ask',str(self.folder),'task with secret-sample-12345','--to','one','--json',CUSTOM_PROVIDER_TOKEN='secret-sample-12345')
        self.assertEqual(p.returncode,0,p.stderr)
        records=self.records();self.assertEqual(len(records),1)
        r=json.loads(records[0].read_text())
        self.assertEqual(r['identity']['configured_gateway'],'https://example.test/api')
        for path in records[0].parent.iterdir():
            if path.is_file():
                content=path.read_text()
                self.assertNotIn('secret-sample-12345',content,path.name)
                self.assertNotIn('user:password',content,path.name)
                if os.name=='posix': self.assertEqual(path.stat().st_mode & 0o077,0)
        if os.name=='posix': self.assertEqual(records[0].parent.stat().st_mode & 0o077,0)
    def test_cancel_is_cooperative_and_records_changes(self):
        import time
        self.add_fake('one',body='from pathlib import Path;import time;Path("during.txt").write_text("changed");time.sleep(20)')
        p=subprocess.Popen([sys.executable,str(ROOT/'cast.py'),'run','ask',str(self.folder),'task','--to','one','--json'],env=self.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            end=time.monotonic()+5
            while time.monotonic()<end and not (self.folder/'during.txt').exists(): time.sleep(.05)
            self.assertTrue((self.folder/'during.txt').exists())
            records=self.records();self.assertEqual(len(records),1)
            rid=records[0].parent.name
            self.assertEqual(self.cli('cancel',rid).returncode,0)
            out,err=p.communicate(timeout=5)
            self.assertNotEqual(p.returncode,0)
            r=json.loads(records[0].read_text())
            self.assertEqual(r['status'],'cancelled')
            self.assertIn('during.txt',r['changes'])
        finally:
            if p.poll() is None: p.kill()
            p.communicate()
    def test_resume_rejects_member_configuration_change(self):
        self.add_fake('one')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertEqual(p.returncode,0,p.stderr)
        rid=json.loads(p.stdout)['id']
        self.config['members']['one']['model']='different-model'
        self.write_config()
        resumed=self.cli('resume',rid,'continue')
        self.assertNotEqual(resumed.returncode,0)
        self.assertIn('配置',resumed.stderr)
    def test_resume_same_member_and_folder_is_explicit(self):
        self.add_fake('one')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertEqual(p.returncode,0,p.stderr)
        r=json.loads(p.stdout)
        p=self.cli('resume',r['id'],'continue','--json')
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertEqual(json.loads(p.stdout)['resumed_from'],r['id'])
    def test_prune_retains_recent_runs(self):
        self.add_fake('one')
        for _ in range(3):
            p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
            self.assertEqual(p.returncode,0,p.stderr)
        self.assertEqual(self.cli('prune','--keep','1').returncode,0)
        self.assertEqual(len(self.records()),1)
    def test_status_detects_interrupted_owner_without_killing_pid(self):
        import time
        self.add_fake('one',body='import time;time.sleep(20)')
        p=subprocess.Popen([sys.executable,str(ROOT/'cast.py'),'run','ask',str(self.folder),'task','--to','one'],env=self.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            end=time.monotonic()+5
            while time.monotonic()<end and not self.records():time.sleep(.05)
            self.assertEqual(len(self.records()),1)
            p.kill();p.communicate(timeout=2)
            path=self.records()[0]
            lease=path.parent/'lease.json'
            lease.write_text(json.dumps({'at':time.time()-60}))
            result=self.cli('status',path.parent.name)
            self.assertEqual(json.loads(result.stdout)['status'],'interrupted')
            self.assertNotEqual(self.cli('cancel',path.parent.name).returncode,0)
        finally:
            if p.poll() is None:p.kill()
            p.communicate()
