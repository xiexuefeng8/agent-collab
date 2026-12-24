"""Offline checks: no agent services, private environment or live DNS required."""
import io
import json
import socket
import subprocess
from unittest.mock import Mock, patch

from test_reliability import LocalCase, cast


class RuntimeTests(LocalCase):
    def test_diagnostic_only_claude_reply_is_not_a_claim(self):
        self.add_fake('reviewer', body="""import json,sys
print(json.dumps({'type':'result','subtype':'success','is_error':True,
    'result':'API Error: network failure (ENOTFOUND)','usage':{'input_tokens':0,'output_tokens':0}}))
sys.exit(1)
""")
        task = self.base/'task.txt'
        task.write_text('review')
        src = self.folder/'input.txt'
        src.write_text('a')
        def case(*args, code=0):
            p = self.cli('case', *args, '--json')
            self.assertEqual(p.returncode, code, p.stderr)
            return json.loads(p.stdout)
        cid = case('create', str(self.folder), '--task-file', str(task))['case_id']
        plan = case('preview', cid, '--to','reviewer','--diff','none','--material',str(src))
        result = case('run',cid,'--plan',plan['plan_id'],'--expect',plan['plan_digest'],code=2)
        attempt = result['rounds'][0]['attempts'][0]
        self.assertFalse(attempt['delivered'])
        self.assertEqual(attempt['claim_ids'], [])
        self.assertEqual(attempt['parse_status'], 'empty')
        row = json.loads((self.base/'runs'/attempt['run_id']/'record.json').read_text())
        self.assertIn('ENOTFOUND', row['error']['message'])
        self.assertEqual(row['error']['category'],'network')
        self.assertEqual(row['result']['usage']['input_tokens'],0)

    def test_claude_diagnostic_envelopes_do_not_erase_real_partial_answers(self):
        for text, error, tokens, diagnostic in (
                ('API Error: 429\nToo many requests',None,0,True),
                ('API Error: 503\nService unavailable\nRequest ID: abc',None,0,True),
                ('API Error: 429\n{"error":{"message":"retry later"}}',None,0,True),
                ('API Error: 429\nThe retry loop double-counts the payment.',None,0,False),
                ('API Error: 429\nToo many requests','network error',None,False),
                ('API Error: ENOTFOUND',{'code':'network_error','message':'ENOTFOUND'},0,True),
                ('Invalid API key · Fix external API key',None,0,True),
                ('Not logged in · Please run /login',None,0,True),
                ('Credit balance is too low',None,0,True),
                ('API Error: 429\nsrc.py:9 evidence',None,0,False),
                ('API Error: timeout\n{"claims":[]}',None,0,False),
                ('API Error: details from a review',None,7,False),
                ('src.py:9 evidence','network error',0,False)):
            with self.subTest(text=text):
                data = dict(result=text,error=error,is_error=True,usage={'output_tokens':tokens})
                self.add_fake('reviewer',body='import json,sys;print(json.dumps(%r));sys.exit(1)' % data)
                p = self.cli('run','ask',str(self.folder),'task','--to','reviewer','--json')
                self.assertEqual(p.returncode,2,p.stderr)
                r = json.loads(p.stdout)['result']
                self.assertEqual(r['answer'],'' if diagnostic else text)
                self.assertEqual((r['usage'] or {}).get('output_tokens'),tokens)
                if diagnostic:
                    self.assertIn(text,r['error'].values())

    def test_timeout_with_prefixed_claude_diagnostic_cannot_restore_raw_error_as_answer(self):
        self.add_fake('one')
        for text, expected in [('API Error: 503\nService unavailable',''), ('src.py:3 finding','src.py:3 finding')]:
            data = dict(is_error=True, result=text, usage={'output_tokens':0})
            failure = subprocess.TimeoutExpired('mock', 1, output='CLI log\n'+json.dumps(data))
            with patch.dict(cast.CALL, {'claude':Mock(side_effect=failure)}), self.assertRaises(cast.Fail) as ctx:
                cast.call(self.config,'one',None,str(self.folder),'task',False,None,io.StringIO())
            self.assertEqual(ctx.exception.category, 'timeout')
            self.assertEqual(ctx.exception.result['answer'], expected)
            self.assertIn(text, ctx.exception.result['error'].values())

    def test_bind_error_no_provider_cooldown(self):
        self.add_fake('agy','agy',body="""import sys
print('Failed to start: listen tcp 127.0.0.1:0: bind: operation not permitted',file=sys.stderr)
sys.exit(1)
""")
        p = self.cli('run','ask',str(self.folder),'task','--to','agy','--json',AGENT_CAST_RETRY_COOLDOWN='300')
        d = json.loads(p.stdout)
        self.assertEqual(d['error']['category'],'local_bind_denied')
        self.assertTrue(d['backend_started'])
        self.assertNotIn('agy',json.loads((self.base/'state.json').read_text())['failed'])
        self.assertEqual(cast.classify_error('invalid json'),'protocol')

    def test_real_partial_content_survives_nonzero_exit(self):
        self.add_fake('reviewer', body="""import json,sys
print(json.dumps({'result':'src.py:1 code evidence','is_error':True,'error':'request interrupted'}))
sys.exit(2)
""")
        r = self.cli('run','ask',str(self.folder),'task','--to','reviewer','--json')
        self.assertEqual(json.loads(r.stdout)['result']['answer'], 'src.py:1 code evidence')

    def test_runtime_probes_are_opt_in_and_hide_gateway(self):
        self.add_fake('reviewer')
        m = self.config['members']['reviewer']
        m['env']={'inherit':[], 'set':{'ANTHROPIC_BASE_URL':'http://127.0.0.1:8001/private-path'}}
        self.write_config()
        plain = self.cli('doctor')
        self.assertEqual(plain.returncode,0)
        self.assertFalse(json.loads(plain.stdout)['members'][0]['credentials_read'])
        r = self.cli('doctor','--runtime','--to','reviewer')
        self.assertEqual(r.returncode,0,r.stderr)
        d=json.loads(r.stdout)
        self.assertEqual(d['model_calls'],0)
        self.assertEqual(d['members'][0]['runtime']['dns'],'ok')
        self.assertNotIn('private-path',r.stdout+r.stderr)
        self.assertNotIn('127.0.0.1:8001',r.stdout+r.stderr)
        self.assertNotEqual(self.cli('doctor','--runtime','--to','typo').returncode,0)
        self.assertFalse((self.base/'runs').exists())

    def test_dns_probe_uses_direct_or_proxy_resolver(self):
        import ac_runtime
        env = {'ANTHROPIC_BASE_URL':'https://provider.invalid/path',
               'HTTPS_PROXY':'http://proxy.invalid:8123','NO_PROXY':'provider.invalid'}
        with patch.object(socket,'getaddrinfo',side_effect=socket.gaierror(socket.EAI_NONAME,'unresolved')) as resolve:
            direct=ac_runtime.probe('claude',env)
            self.assertEqual(resolve.call_args.args[0],'provider.invalid')
            self.assertEqual(direct['dns'],'failed')
            self.assertNotIn('provider.invalid',str(direct))
            env['NO_PROXY']=''
            proxy=ac_runtime.probe('claude',env)
            self.assertEqual(resolve.call_args.args[0],'proxy.invalid')
            self.assertEqual(proxy['target'],'proxy')
            self.assertNotIn('proxy.invalid',str(proxy))

    def test_loopback_probe_closes_socket_without_listening(self):
        import ac_runtime
        with patch.object(socket,'socket') as make:
            sock=make.return_value.__enter__.return_value
            sock.bind.side_effect=PermissionError(1,'operation not permitted')
            result=ac_runtime.probe('agy',{})
            self.assertEqual(result['loopback_bind'],'denied')
            sock.bind.assert_called_once_with(('127.0.0.1',0))
            sock.listen.assert_not_called()
            make.return_value.__exit__.assert_called_once()

    def test_preflight_releases_budget_then_healthy_retry_runs(self):
        self.add_fake('one')
        self.config['members']['one']['limits']={'daily_calls':1}
        self.write_config()
        from io import StringIO
        from contextlib import redirect_stdout, redirect_stderr
        argv=['ask',str(self.folder),'task','--to','one','--json']
        with patch.dict(cast.os.environ, self.env, clear=True), patch.dict(cast.EXECUTION.__dict__, clear=True), redirect_stderr(StringIO()):
            with patch('ac_runtime.launch_blocker',return_value=('network_policy','blocked')), redirect_stdout(StringIO()) as out:
                with self.assertRaises(cast.Fail):
                    cast.run(argv.copy())
                d=json.loads(out.getvalue())
                self.assertFalse(d['backend_started'])
                self.assertTrue(d['change_check_complete'])
                self.assertEqual(d['error']['category'],'network_policy')
                state=json.loads((self.base/'state.json').read_text())
                self.assertEqual(next(iter(state['budgets'].values()))['one']['calls'],0)
                self.assertNotIn('one',state['failed'])
            with redirect_stdout(StringIO()) as out:
                cast.run(argv.copy())
                self.assertEqual(json.loads(out.getvalue())['status'],'succeeded')

    def test_host_indicator_alone_does_not_block_a_working_route(self):
        import ac_runtime
        claude = {'kind':'claude','cli_source':'vscode-claude'}
        agy = {'kind':'agy','cli_source':'standalone-agy'}
        with patch('ac_runtime.network_disabled', return_value=True), patch('ac_runtime.probe') as probe:
            probe.return_value = {'target':'gateway','dns':'failed'}
            self.assertEqual(ac_runtime.launch_blocker(claude,{})[0], 'network_policy')
            probe.return_value = {'target':'gateway','dns':'ok'}
            self.assertIsNone(ac_runtime.launch_blocker(claude,{}))
            probe.return_value = {'target':'proxy','dns':'failed'}
            self.assertIsNone(ac_runtime.launch_blocker(claude,{}))
            probe.return_value = {'loopback_bind':'denied'}
            self.assertEqual(ac_runtime.launch_blocker(agy,{})[0], 'local_bind_denied')
            probe.return_value = {'loopback_bind':'ok'}
            self.assertIsNone(ac_runtime.launch_blocker(agy,{}))
            probe.reset_mock()
            self.assertIsNone(ac_runtime.launch_blocker({'kind':'agy'},{}))
            probe.assert_not_called()
        with patch('ac_runtime.network_disabled', return_value=False), patch('ac_runtime.probe') as probe:
            self.assertIsNone(ac_runtime.launch_blocker(claude,{}))
            self.assertIsNone(ac_runtime.launch_blocker(agy,{}))
            probe.assert_not_called()

    def test_unconfigured_route_is_unknown_without_guessing_an_endpoint(self):
        import ac_runtime
        with patch.object(socket,'getaddrinfo') as resolve:
            for env in ({}, {'ANTHROPIC_BASE_URL':'not a URL'},
                        {'ANTHROPIC_BASE_URL':'http://[bad'},
                        {'ANTHROPIC_BASE_URL':'http://provider.invalid', 'CLAUDE_CODE_USE_VERTEX':'1'}):
                self.assertEqual(ac_runtime.probe('claude',env)['dns'],'unknown')
            resolve.assert_not_called()

    def test_slow_dns_is_bounded_and_inconclusive(self):
        import ac_runtime
        import threading
        gate=threading.Event()
        with patch.object(socket,'getaddrinfo',side_effect=lambda *a,**kw: gate.wait(1)):
            try:
                result=ac_runtime.probe('claude',{'ANTHROPIC_BASE_URL':'https://provider.invalid'},.025)
                self.assertEqual(result['dns'],'timeout')
            finally:
                gate.set()
