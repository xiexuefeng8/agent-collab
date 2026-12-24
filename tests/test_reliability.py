"""Offline regression tests for agent-collab. No real agents are launched."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import cast

class LocalCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.folder = self.base / 'project'
        self.folder.mkdir()
        self.config_path = self.base / 'config.json'
        self.config = {'members': {}, 'tested': {}, 'scenes': {}, 'custom_extension': {'keep': [1, 2]}}
        self.env = dict(os.environ, AGENT_CAST_CONFIG=str(self.config_path), AGENT_CAST_RETRY_COOLDOWN='0', PYTHONDONTWRITEBYTECODE='1')
        self.env.pop('AGENT_CAST_ACTIVE', None)
        self.write_config()
    def write_config(self):
        self.config_path.write_text(json.dumps(self.config), encoding='utf-8')
    def cli(self, *args, **env):
        return subprocess.run([sys.executable, str(ROOT / 'cast.py'), *args], env=dict(self.env, **env), text=True, capture_output=True, timeout=20)
    def add_fake(self, name, kind='claude', body=None):
        path = self.base / (name + '.py')
        path.write_text(body or 'import json; print(json.dumps({"result":"answer", "session_id":"test-session"}))', encoding='utf-8')
        self.config['members'][name] = {'kind':kind, 'cmd':[sys.executable, str(path)]}
        self.write_config()
        return path

class MigrationTests(LocalCase):
    def test_current_and_legacy_entry_points_show_the_same_name(self):
        expected = f'agent-collab {cast.VERSION}'
        for entry in ('agent-collab', 'cast.py'):
            for option in ('--version', '--help', '-h'):
                with self.subTest(entry=entry, option=option):
                    p = subprocess.run([sys.executable, str(ROOT / entry), option],
                                       env=self.env, text=True, capture_output=True, timeout=20)
                    self.assertEqual(p.returncode, 0, p.stderr)
                    if option == '--version':
                        self.assertEqual(p.stdout.strip(), expected)
                    else:
                        self.assertTrue(p.stdout.startswith(expected + '\n'), p.stdout[:100])
    def test_explicit_migration_preserves_unknown_fields_and_backups(self):
        old = self.config_path.read_bytes()
        p = self.cli('config', 'migrate')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(self.config_path.read_text())['schema_version'], 1)
        self.assertEqual(json.loads(self.config_path.read_text())['custom_extension'], {'keep':[1,2]})
        backups = list(self.base.glob('config.json.v0-*.bak'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), old)
        self.assertEqual(self.cli('config','migrate').returncode, 0)
        self.assertEqual(len(list(self.base.glob('config.json.v0-*.bak'))), 1)
        self.assertEqual(self.cli('config','restore',str(backups[0])).returncode, 0)
        self.assertEqual(json.loads(self.config_path.read_text()), json.loads(old))
    def test_future_config_rejected_without_rewriting(self):
        self.config['schema_version'] = 999
        self.write_config()
        old = self.config_path.read_bytes()
        p = self.cli('config', 'migrate')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('版本', p.stderr)
        self.assertEqual(self.config_path.read_bytes(), old)
    def test_legacy_mutation_does_not_delete_custom_fields(self):
        self.add_fake('one')
        p = self.cli('set','ask','--first','one')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('custom_extension', json.loads(self.config_path.read_text()))

if __name__ == '__main__':
    unittest.main()

class ResultTests(LocalCase):
    def invoke(self, kind, body, **member_fields):
        import time
        self.add_fake('one',kind,body)
        m = dict(self.config['members']['one'], **member_fields)
        with tempfile.TemporaryFile(mode='w+',encoding='utf-8') as log:
            return cast.CALL[kind](m, '', '', str(self.folder), 'task', False, None, log, time.monotonic()+5)
    def test_noisy_json_keeps_enclosing_answer(self):
        payload = {'result':'answer','session_id':'s','usage':{'input_tokens':12}}
        for text in ('notice\n'+json.dumps(payload),json.dumps(payload)+'\nfinished','notice\n'+json.dumps(payload)+'\nfinished'):
            self.assertEqual(cast._extract_json_object(text), payload)
    def test_native_nonzero_answers_are_partial(self):
        for kind, data in [('claude',{'result':'partial','session_id':'s'}),('agy',{'response':'partial','conversation_id':'a','status':'completed'}),('zcode',{'response':'partial'}),('openclaw',{'ok':True,'final':'partial'})]:
            with self.subTest(kind=kind):
                result = self.invoke(kind,'import json,sys; print(json.dumps('+repr(data)+'));sys.exit(9)')
                self.assertEqual(result['answer'],'partial')
                self.assertEqual(result.get('exit_code'),9)
                self.assertEqual(result.get('backend_status'),'failed')
    def test_agy_error_with_text_is_not_success(self):
        r = self.invoke('agy','import json;print(json.dumps({"response":"partial","status":"error","error":{"code":"quota_exceeded","message":"API key daily quota exceeded"}}))')
        self.assertEqual(r.get('backend_status'),'failed')
        self.assertEqual(r.get('error',{}).get('category'),'quota')
    def test_claude_reports_evidence_and_unknown_usage(self):
        r = self.invoke('claude','import json;print(json.dumps({"result":"ok","modelUsage":{"test-model":{"inputTokens":12,"outputTokens":3}},"usage":{"input_tokens":12,"output_tokens":3}}))')
        self.assertEqual(r.get('reported_model'),['test-model'])
        self.assertEqual(r.get('usage'), {'input_tokens':12,'output_tokens':3})
        r = self.invoke('claude','import json;print(json.dumps({"result":"ok"}))')
        self.assertIsNone(r.get('usage'))
    def test_error_envelope_does_not_mistake_nested_result_for_answer(self):
        self.assertEqual(cast._extract_json_object('notice\n{"usage":{"result":"not an answer"}}\nend').get('result'),None)
    def acp_updates(self, *updates):
        body = '''import json,sys
for line in sys.stdin:
 m=json.loads(line); method=m.get('method'); result={}
 if method=='initialize': result={'agentCapabilities':{}}
 if method=='session/new': result={'sessionId':'acp-test'}
 if method=='session/prompt':
  for update in %r:
   print(json.dumps({'method':'session/update','params':{'update':update}}),flush=True)
  result={'stopReason':'end_turn'}
 print(json.dumps({'id':m['id'],'result':result}),flush=True)
''' % (updates,)
        return self.invoke('acp',body)

    def test_acp_keeps_visible_text_and_tool_boundaries(self):
        r = self.acp_updates(
            {'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'first visible'}},
            {'sessionUpdate':'agent_thought_chunk','content':{'type':'text','text':'hidden private'}},
            {'sessionUpdate':'tool_call','toolCallId':'1','kind':'read','title':'read file'},
            {'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'final visible'}})
        self.assertIn('first visible',r['answer'])
        self.assertIn('final visible',r['answer'])
        self.assertEqual(r.get('final_answer'),'final visible')
        self.assertNotIn('hidden private',json.dumps(r))
        self.assertEqual([e['type'] for e in r.get('events',[])],['message','tool_call','message'])

    def test_acp_dsh_tool_content_stays_out_of_answers_and_events(self):
        blocks = [{'type':'content','content':{'type':'text','text':'private tool output'}},
                  {'type':'diff','path':'demo','newText':'private patch'},
                  {'type':'terminal','terminalId':'t1'}]
        r = self.acp_updates(
            {'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'checking'}},
            {'sessionUpdate':'tool_call','toolCallId':'1','title':'Skill','content':blocks},
            {'sessionUpdate':'tool_call_update','toolCallId':'1','status':'completed','content':blocks},
            {'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'done'}})
        self.assertEqual(r['answer'], 'checking\n\ndone')
        self.assertEqual(r['final_answer'], 'done')
        self.assertEqual([e['type'] for e in r['events']], ['message','tool_call','tool_call','message'])
        self.assertNotIn('private', json.dumps(r))

    def test_acp_empty_omitted_and_null_tool_updates_preserve_final_boundary(self):
        for fields in ({}, {'content':[]}, {'content':None}):
            with self.subTest(fields=fields):
                r = self.acp_updates(
                    {'sessionUpdate':'tool_call','toolCallId':'1','title':'read','content':[]},
                    {'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'in progress'}},
                    {'sessionUpdate':'tool_call_update','toolCallId':'1',**fields})
                self.assertEqual(r['answer'], 'in progress')
                self.assertIsNone(r['final_answer'])

    def test_acp_rejects_malformed_updates_by_type(self):
        for update in ([], None, {},
                       {'sessionUpdate':'agent_message_chunk'},
                       {'sessionUpdate':'agent_message_chunk','content':[]},
                       {'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':1}},
                       {'sessionUpdate':'agent_thought_chunk','content':[]},
                       {'sessionUpdate':'user_message_chunk','content':[]},
                       {'sessionUpdate':'tool_call','content':None},
                       {'sessionUpdate':'tool_call','content':{}},
                       {'sessionUpdate':'tool_call_update','content':'bad'},
                       {'sessionUpdate':'tool_call_update','content':[1]},
                       {'sessionUpdate':'tool_call_update','content':[{'type':'content','content':[]}]},
                       {'sessionUpdate':'tool_call_update','content':[{'type':'content','content':{'type':'text'}}]}):
            with self.subTest(update=update):
                with self.assertRaises(cast.Fail) as failure:
                    self.acp_updates(update)
                self.assertEqual(failure.exception.category, 'protocol')
                self.assertIsNone(failure.exception.result['final_answer'])

class EnvironmentTests(LocalCase):
    def test_explicit_inherit_unset_and_override(self):
        with patch.dict(os.environ, {'FAKE_HOST_TOKEN':'private', 'FAKE_KEEP':'yes', 'PATH':'/test/path'}):
            m={'kind':'claude','cmd':['fake'],'env':{'inherit':['PATH','FAKE_KEEP'],'set':{'FAKE_OVERRIDE':'value'},'unset':['FAKE_KEEP']}}
            env=cast.environment(m)
            self.assertNotIn('FAKE_HOST_TOKEN',env)
            self.assertNotIn('FAKE_KEEP',env)
            self.assertEqual(env['PATH'],'/test/path')
            self.assertEqual(env.get('FAKE_OVERRIDE'),'value')
            self.assertEqual(env[cast.MARK],'1')
    def test_declared_host_alias_only_excludes_that_member(self):
        self.add_fake('work')
        self.add_fake('personal')
        with patch.dict(os.environ,{'AGENT_COLLAB_HOST':'personal'}):
            self.assertEqual(cast.detect_me(self.config),'personal')
    def test_zcode_firm_effort_rejected(self):
        self.add_fake('one','zcode')
        import time
        with tempfile.TemporaryFile(mode='w+') as log:
            with self.assertRaises(cast.Fail):
                cast.call_zcode(dict(self.config['members']['one'],firm=True),'','high',str(self.folder),'task',False,None,log,time.monotonic()+5)

class LifecycleTests(LocalCase):
    def test_failed_run_still_checks_changes(self):
        self.add_fake('one',body='from pathlib import Path;import sys;Path("changed.txt").write_text("done");print("connection failed",file=sys.stderr);sys.exit(2)')
        p=self.cli('run','ask',str(self.folder),'task','--to','one')
        self.assertNotEqual(p.returncode,0)
        self.assertIn('changed.txt',p.stderr)
    def test_quota_error_is_not_login_error(self):
        self.add_fake('one',body='import sys;print("API key daily quota exceeded",file=sys.stderr);sys.exit(1)')
        self.config['members']['one']['login']=['login']
        self.write_config()
        p=self.cli('run','ask',str(self.folder),'task','--to','one')
        self.assertNotEqual(p.returncode,0)
        self.assertNotIn('还没登录',p.stderr)
    def test_prepare_hang_is_bounded_and_recorded(self):
        import time
        if os.name=='nt': self.skipTest('POSIX executable fixture')
        bindir=self.base/'bin';bindir.mkdir()
        fake=bindir/'git';fake.write_text('#!/bin/sh\nsleep 20\n');fake.chmod(0o700)
        self.add_fake('one')
        started=time.monotonic()
        p=self.cli('run','ask',str(self.folder),'task','--to','one',PATH=str(bindir)+os.pathsep+self.env['PATH'],AGENT_CAST_TIMEOUT='0.005')
        self.assertLess(time.monotonic()-started,4)
        self.assertNotEqual(p.returncode,0)
        record=json.loads(next((self.base/'runs').glob('*/record.json')).read_text())
        self.assertGreater(record['timings']['prepare'],.1)
        self.assertEqual(record['timings']['backend'],0)
    def test_acp_handshake_is_bounded(self):
        import time
        self.add_fake('one','acp','import time;time.sleep(20)')
        started=time.monotonic()
        p=self.cli('run','ask',str(self.folder),'task','--to','one',AGENT_CAST_TIMEOUT='0.005')
        self.assertLess(time.monotonic()-started,4)
        self.assertNotEqual(p.returncode,0)
    def test_agy_does_not_get_an_extra_minute(self):
        import time
        self.add_fake('one','agy','import time;time.sleep(20)')
        started=time.monotonic()
        p=self.cli('run','ask',str(self.folder),'task','--to','one',AGENT_CAST_TIMEOUT='0.005')
        self.assertLess(time.monotonic()-started,4)
        self.assertNotEqual(p.returncode,0)
