import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from test_reliability import LocalCase, cast


class ResourceTests(LocalCase):
    def test_local_runner_preserves_binary_input_and_explicit_environment(self):
        result=cast.local_command([sys.executable,'-c',
            'import os,sys;sys.stdout.buffer.write(sys.stdin.buffer.read()+os.environ["CHECK"].encode())'],
            input=b'\xff',text=False,env=dict(os.environ,CHECK='ok'),capture_output=True)
        self.assertEqual(result.stdout,b'\xffok')

    def test_output_overflow_is_terminal_and_visible(self):
        self.add_fake('one',body='import sys;sys.stdout.write("x"*1000000)')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--max-output-bytes','10000','--json')
        self.assertNotEqual(p.returncode,0)
        r=json.loads(p.stdout)
        self.assertEqual(r['error']['category'],'resource_limit')
        self.assertTrue(r['result']['output_incomplete'])
        self.assertTrue(r['result']['answer'])
        self.assertLessEqual(len(r['result']['answer'].encode()),10000)

    def test_log_tail_reads_only_a_bounded_suffix(self):
        class MeasuredFile:
            name=None
            def __init__(self,f): self.f=f; self.requested=[]
            def flush(self): self.f.flush()
            def tell(self): return self.f.tell()
            def seek(self,*args): return self.f.seek(*args)
            def read(self,n=-1): self.requested.append(n); return self.f.read(n)
        with tempfile.TemporaryFile('w+',encoding='utf-8') as f:
            f.write('start'+'x'*100000+'THE END'); f.flush()
            observed=MeasuredFile(f)
            self.assertTrue(cast._log_tail(observed,0,20).endswith('THE END'))
            self.assertTrue(all(0<=n<=4096 for n in observed.requested),observed.requested)

    def test_timings_distinguish_output_and_heartbeat(self):
        self.add_fake('one')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertEqual(p.returncode,0,p.stderr)
        data=json.loads(p.stdout)
        for name in ('scan','startup','model','parse'):
            self.assertGreaterEqual(data['timings'][name],0)
        self.assertIn('progress',data)
        self.assertEqual(data['progress']['heartbeat_kind'],'owner_liveness')

    def test_acp_oversize_line_fails_without_unbounded_queue(self):
        self.add_fake('one','acp','import sys,time;print("x"*2000000,flush=True);time.sleep(20)')
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json',AGENT_CAST_TIMEOUT='0.04')
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(json.loads(p.stdout)['error']['category'],'resource_limit')

    def test_acp_event_flood_is_explicitly_limited(self):
        body='''import json,sys
for line in sys.stdin:
 m=json.loads(line); method=m.get('method'); result={}
 if method=='initialize': result={'agentCapabilities':{}}
 if method=='session/new': result={'sessionId':'flood'}
 if method=='session/prompt':
  for i in range(10050):
   print(json.dumps({'method':'session/update','params':{'update':{'sessionUpdate':'tool_call','kind':'read','title':'file'}}}),flush=True)
  result={'stopReason':'end_turn'}
 print(json.dumps({'id':m['id'],'result':result}),flush=True)
'''
        self.add_fake('one','acp',body)
        p=self.cli('run','ask',str(self.folder),'task','--to','one','--json')
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(json.loads(p.stdout)['error']['category'],'resource_limit')

    def test_acp_stderr_is_bounded_at_the_writer(self):
        self.add_fake('one','acp','import sys,time;sys.stderr.write("x"*2000000);sys.stderr.flush();time.sleep(20)')
        with tempfile.TemporaryFile('w+',encoding='utf-8') as log:
            with patch.object(cast,'DEFAULT_LOG_BYTES',16384):
                with self.assertRaises(cast.Fail) as raised:
                    cast.call_acp(self.config['members']['one'],'','',str(self.folder),'task',False,None,log,time.monotonic()+4)
            self.assertEqual(raised.exception.category,'resource_limit')
            log.flush()
            self.assertLessEqual(os.fstat(log.fileno()).st_size,16384)

    def test_content_scan_time_includes_non_git_file_reading(self):
        (self.folder/'input.txt').write_bytes(b'x'*1000)
        with patch.object(cast.EXECUTION,'scan_seconds',0,create=True):
            cast.snapshot(str(self.folder))
            self.assertGreater(cast.EXECUTION.scan_seconds,0)


import json
