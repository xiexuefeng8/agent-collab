"""December review regressions; only temporary files and local fake CLIs."""
import json
import io
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

from test_reliability import LocalCase, cast


ACP_ERROR = '''import json,sys
for line in sys.stdin:
 m=json.loads(line); method=m.get('method'); result={}
 if method=='initialize':result={'agentCapabilities':{}}
 if method=='session/new':result={'sessionId':'s'}
 if method=='session/prompt':
  print(json.dumps({'id':m['id'],'error':ERROR}),flush=True)
 else:print(json.dumps({'id':m['id'],'result':result}),flush=True)
'''


class AuditRuntimeFixes(LocalCase):
    def setUp(self):
        super().setUp()
        execution = patch.dict(cast.EXECUTION.__dict__, clear=True)
        execution.start()
        self.addCleanup(execution.stop)

    def test_frozen_material_cli_is_exact_and_preview_bound(self):
        from ac_materials import build_materials, encode_material_bundle
        self.add_fake('one')
        source = self.base/'source';source.mkdir()
        (source/'notes').write_text('literal +added and -deleted\n')
        material = build_materials(str(source),'task','none',explicit_files=['notes'])
        bundle = self.folder/'bundle.json';bundle.write_text(encode_material_bundle(material))
        args = ('review',str(self.folder),'task','--to','one','--material-bundle',str(bundle),'--json')
        p = self.cli('preview',*args)
        self.assertEqual(p.returncode,0,p.stderr)
        descriptor = json.loads(p.stdout)
        self.assertEqual(descriptor['materials_fingerprint'],material['fingerprint'])
        p = self.cli('run',*args,'--expect',descriptor['fingerprint'])
        self.assertEqual(p.returncode,0,p.stderr)
        r = json.loads(p.stdout)
        prompt = (self.base/'runs'/r['id']/'prompt.txt').read_text()
        self.assertIn(material['text'].strip(),prompt)
        self.assertNotIn('++literal',prompt)
        self.assertEqual(r['material_manifest'],material['manifest'])
        for tail in (('--diff','none'),('--material',str(bundle))):
            result = self.cli('preview',*args,*tail)
            self.assertEqual(result.returncode,1,result.stderr)

    def configure_fallback(self, names=('one', 'two')):
        self.add_fake('one', body='import json;print(json.dumps({"is_error":True,"result":"quota exceeded"}))')
        for name in names[1:]:
            self.add_fake(name)
        self.config['scenes']['ask'] = {'order': list(names), 'fallback': list(names[1:])}
        self.write_config()

    def request(self, *tail):
        return self.cli('run', 'ask', str(self.folder), 'task', '--json', *tail,
                        AGENT_CAST_RETRY_COOLDOWN='300')

    def test_consecutive_fallback_skips_cooling_primary_with_preview(self):
        self.configure_fallback()
        first = self.request()
        self.assertEqual(first.returncode, 0, first.stderr)
        preview = self.cli('preview', 'ask', str(self.folder), 'task', '--json',
                           AGENT_CAST_RETRY_COOLDOWN='300')
        self.assertEqual(preview.returncode, 0, preview.stderr)
        second = self.request('--expect', json.loads(preview.stdout)['fingerprint'])
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)['identity']['member'], 'two')
        records = [json.loads(p.read_text()) for p in (self.base/'runs').glob('*/record.json')]
        self.assertEqual(sum(r['identity']['member'] == 'one' for r in records), 1)
        self.assertIn('回退', second.stderr)

    def test_fallback_skips_middle_local_budget_and_keeps_parent_run(self):
        self.configure_fallback(('one', 'two', 'three'))
        self.config['members']['two']['limits'] = {'daily_calls': 1}
        self.write_config()
        self.assertEqual(self.request('--to', 'two').returncode, 0)
        p = self.request()
        self.assertEqual(p.returncode, 0, p.stderr)
        result = json.loads(p.stdout)
        self.assertEqual(result['identity']['member'], 'three')
        self.assertEqual(result['planned_member'], 'one')
        self.assertEqual(result['skipped_candidates'], [{'member':'two','reason':'local_budget'}])
        prior = json.loads((self.base/'runs'/result['parent_run']/'record.json').read_text())
        self.assertEqual(prior['identity']['member'], 'one')

    def test_fallback_skips_cooling_middle_member(self):
        self.configure_fallback(('one', 'two', 'three'))
        self.add_fake('two', body='import json;print(json.dumps({"is_error":True,"result":"quota exceeded"}))')
        self.assertNotEqual(self.request('--to', 'two').returncode, 0)
        p = self.request()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)['identity']['member'], 'three')

    def test_named_cooling_member_does_not_fallback(self):
        self.configure_fallback()
        self.assertEqual(self.request().returncode, 0)
        p = self.request('--to', 'one')
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(len(list((self.base/'runs').glob('*/record.json'))), 2)

    def test_acp_structured_categories_trigger_configured_fallback(self):
        for error, category in [({'code':429,'message':'Server busy'}, 'rate_limit'),
                                ({'code':'quota_exceeded','message':'Request denied'}, 'quota')]:
            with self.subTest(category=category):
                name = 'acp_' + category.replace('_', '-')
                self.add_fake(name, 'acp', ACP_ERROR.replace('ERROR', repr(error)))
                self.add_fake('backup')
                self.config['scenes']['ask'] = {'order':[name,'backup'], 'fallback':['backup']}
                self.write_config()
                p = self.request()
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(json.loads(p.stdout)['identity']['member'], 'backup')
                self.assertEqual(json.loads((self.base/'state.json').read_text())['failed'][name]['category'], category)

    def test_codex_timeout_retains_result_file_as_partial(self):
        for answer in ('visible partial', '  {"findings":["A","B"]}\n', '[{"result":"nested"}]\n'):
            with self.subTest(answer=answer):
                self.add_fake('one', 'codex', 'import sys,time;from pathlib import Path;'
                    f'Path(sys.argv[sys.argv.index("-o")+1]).write_bytes({answer.encode()!r});time.sleep(5)')
                p = self.cli('run','ask',str(self.folder),'task','--to','one','--json', AGENT_CAST_TIMEOUT='0.015')
                self.assertNotEqual(p.returncode, 0)
                r = json.loads(p.stdout)
                self.assertEqual(r['status'], 'timed_out')
                self.assertEqual(r['result']['answer'], answer)
                self.assertEqual(r['result']['backend_status'], 'failed')
                self.assertIsNone(r['result']['final_answer'])
                self.assertTrue(r['result']['output_incomplete'])

    def test_plain_timeout_output_is_partial_not_success(self):
        self.add_fake('one','codex','import time;print("visible stdout",flush=True);time.sleep(5)')
        p = self.cli('run','ask',str(self.folder),'task','--to','one','--json', AGENT_CAST_TIMEOUT='0.015')
        r = json.loads(p.stdout)
        self.assertEqual(r['status'], 'timed_out')
        self.assertIn('visible stdout', r['result']['answer'])
        self.assertIsNone(r['result']['final_answer'])

    def test_exhausted_local_duration_does_not_cool_down_provider(self):
        self.add_fake('one')
        self.config['members']['one']['limits'] = {'daily_seconds': 0.015}
        self.write_config()
        p = self.request('--to','one')
        r = json.loads(p.stdout)
        self.assertEqual(r['error']['category'], 'local_budget')
        self.assertNotIn('one', json.loads((self.base/'state.json').read_text())['failed'])

    def test_early_backend_timeout_is_not_local_budget_exhaustion(self):
        self.add_fake('one')
        def handshake_timeout(*args, **kwargs):
            # Handshake failures occur after a process has started.
            cast.EXECUTION.output_progress["backend_pid"] = os.getpid()
            raise cast.Fail('handshake timed out',2,'timeout')
        self.config['members']['one']['limits'] = {'daily_seconds': 10}
        self.write_config()
        with patch.dict(os.environ,self.env), \
             patch.object(cast,'call',side_effect=handshake_timeout), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(cast.Fail):
                cast.run(['ask',str(self.folder),'task','--to','one','--json'])
        record = next((self.base/'runs').glob('*/record.json'))
        self.assertEqual(json.loads(record.read_text())['error']['category'],'timeout')
        self.assertEqual(json.loads((self.base/'state.json').read_text())['failed']['one']['category'],'timeout')

    def test_short_model_output_cap_does_not_limit_git_materials(self):
        self.add_fake('one')
        def git(*args):
            subprocess.run(['git','-C',str(self.folder),*args],check=True,
                           stdout=subprocess.PIPE,stderr=subprocess.PIPE,stdin=subprocess.DEVNULL)
        git('init');git('config','user.name','Test');git('config','user.email','test@example.invalid')
        p = self.folder/'sample';p.write_text('old line\n'*3000)
        git('add','.');git('commit','-m','fixture');p.write_text('new line\n'*3000)
        result = self.cli('preview','review',str(self.folder),'task','--to','one',
                          '--max-output-bytes','10000','--json')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertTrue(json.loads(result.stdout)['materials_complete'])

    def test_show_marks_disabled_and_paused_members_unavailable(self):
        self.add_fake('one');self.add_fake('two');self.add_fake('three')
        self.assertEqual(self.cli('member','disable','one').returncode,0)
        self.assertEqual(self.cli('pause','two').returncode,0)
        p = self.cli('show','--me','three')
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertNotIn('现在可以直接叫来配合的有：', p.stdout)
        self.assertRegex(p.stdout, r'成员 one.*已停用')
        self.assertRegex(p.stdout, r'成员 two.*已暂停')

    def test_ask_without_material_has_no_misleading_change_message(self):
        self.add_fake('one')
        p = self.request('--to','one')
        self.assertEqual(p.returncode,0,p.stderr)
        record = json.loads(p.stdout)
        prompt = (self.base/'runs'/record['id']/'prompt.txt').read_text()
        self.assertNotIn('No changes in the requested scope', prompt)

    def test_strict_isolation_failure_is_config_error_and_uses_resolved_home(self):
        from ac_isolation import IsolationError
        home = self.base/'member-home';(home/'.claude').mkdir(parents=True)
        self.add_fake('one')
        m = dict(self.config['members']['one'], _strict_read_only=True,
                 _resolved_environment=dict(os.environ, HOME=str(home)))
        config = dict(self.config, members={'one':m})
        with tempfile.TemporaryFile('w+') as log, patch('ac_isolation.wrap_command', side_effect=IsolationError('unavailable')) as wrap:
            with self.assertRaises(cast.Fail) as failure:
                cast.call(config,'one',None,str(self.folder),'task',False,None,log)
            self.assertEqual(failure.exception.category,'config')
            self.assertEqual(failure.exception.code,1)
            self.assertIn(str(home/'.claude'), wrap.call_args.args[2])

    def test_strict_zcode_uses_original_program_for_builtin_config(self):
        program = self.base/'app'/'bin'/'zcode'
        program.parent.mkdir(parents=True);program.write_text('fake')
        builtin = self.base/'app'/'config'/'provider'/'zcode-builtin.json'
        builtin.parent.mkdir(parents=True);builtin.write_text('{}')
        member = {'kind':'zcode','cmd':[str(program)],'_strict_read_only':True,
                  '_resolved_environment':dict(os.environ)}
        config = dict(self.config,members={'one':member})
        def backend(args, **kwargs):
            self.assertEqual(args[0], 'sandbox-wrapper')
            return 0,json.dumps({'response':kwargs['env'].get('ZCODE_BUILTIN_PROVIDER_CONFIG_FILE','missing')})
        with tempfile.TemporaryFile('w+') as log, \
             patch('ac_isolation.wrap_command',side_effect=lambda args,*a,**kw:['sandbox-wrapper']+args), \
             patch.object(cast,'_run_subprocess',backend):
            result = cast.call(config,'one',None,str(self.folder),'task',False,None,log)
        self.assertEqual(result['answer'],str(builtin.resolve()))

    def test_acp_bounded_queue_delivers_large_valid_event_stream(self):
        body = '''import json,sys
for line in sys.stdin:
 m=json.loads(line);method=m.get('method');result={}
 if method=='initialize':result={'agentCapabilities':{}}
 if method=='session/new':result={'sessionId':'events'}
 if method=='session/prompt':
  for i in range(1000):
   print(json.dumps({'method':'session/update','params':{'update':{'sessionUpdate':'tool_call','toolCallId':str(i),'kind':'read','title':'read'}}}),flush=True)
  print(json.dumps({'method':'session/update','params':{'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'finished'}}}}),flush=True)
  result={'stopReason':'end_turn'}
 print(json.dumps({'id':m['id'],'result':result}),flush=True)
'''
        self.add_fake('one','acp',body)
        p = self.request('--to','one')
        self.assertEqual(p.returncode,0,p.stderr)
        r = json.loads(p.stdout)
        self.assertEqual(r['result']['final_answer'],'finished')
        self.assertEqual(sum(e['type']=='tool_call' for e in r['result']['events']),1000)
        self.assertFalse(r['cleanup_errors'])

    def test_acp_cleanup_failure_stays_explicit_and_blocks_fallback(self):
        from test_review_regressions import ACP_BASE
        self.add_fake('one','acp',ACP_BASE)
        self.add_fake('two')
        self.config['scenes']['ask']={'order':['one','two'],'fallback':['two']}
        self.write_config()
        original = cast._terminate_process
        stopped = []
        def failed_cleanup(proc):
            original(proc)
            stopped.append(proc)
            raise cast.Fail('injected cleanup uncertainty',2,'cleanup')
        with patch.dict(os.environ,self.env), patch.object(cast,'_terminate_process',failed_cleanup), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            try:
                cast.run(['ask',str(self.folder),'task','--json'])
            except cast.Fail as error:
                self.assertEqual(error.code,3)
            else:
                self.fail('Cleanup failure must not succeed')
        records = [json.loads(p.read_text()) for p in (self.base/'runs').glob('*/record.json')]
        self.assertEqual(len(records),1)
        self.assertEqual(records[0]['status'],'guard_failed')
        self.assertIn('injected cleanup uncertainty',records[0]['cleanup_errors'])
        self.assertTrue(stopped)
        for proc in stopped:
            self.assertIsNotNone(proc.poll())
            for stream in (proc.stdin,proc.stdout,proc.stderr):
                if stream is not None:
                    self.assertTrue(stream.closed,'Exited ACP pipes must be closed when their owners have finished')
