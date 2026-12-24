"""Main-agent-only dispatch. Everything run here is a local fixture."""
import json
import os
import unittest

from test_reliability import LocalCase


class HeadlessTests(LocalCase):
    def test_windows_claude_limits_read_only_tools(self):
        from unittest.mock import patch
        from test_reliability import cast
        import io
        import time
        with patch.object(cast.os, 'name', 'nt'), patch.object(
                cast, '_run_subprocess', return_value=(0, '{"result":"answer"}')) as launch:
            for write in (False, True):
                cast.call_claude({'cmd': ['claude']}, '', '', str(self.folder),
                                 'task', write, None, io.StringIO(), time.monotonic() + 5)
                command = launch.call_args.args[0]
                self.assertNotIn('bypassPermissions', command)
                if not write:
                    self.assertIn('dontAsk', command)
                    self.assertEqual(command[command.index('--tools') + 1], 'Read,Glob,Grep')
                    self.assertEqual(command[command.index('--disallowedTools') + 1], 'mcp__*')


    def test_registry_cli_paths_preview_without_allowing_desktop_or_wrong_adapter(self):
        from test_reliability import ROOT
        registry = json.loads((ROOT/'agents.json').read_text(encoding='utf-8'))
        for entry in registry:
            for path in entry.get('paths', []):
                with self.subTest(path=path):
                    self.config['members']['sample'] = {'kind':entry['kind'], 'cmd':[path]}
                    self.write_config()
                    p = self.cli('preview','ask',str(self.folder),'test','--to','sample','--json')
                    self.assertEqual(p.returncode, 0, p.stderr)
                    self.assertFalse(json.loads(p.stdout)['interaction']['ui_fallback'])
        embedded = next(s for s in registry if s['kind']=='codex')['paths'][0]
        for kind, path in [('acp', embedded), ('codex', '/Applications/ChatGPT.app/Contents/MacOS/ChatGPT'),
                           ('codex', '/Applications/Other.app/Contents/MacOS/codex')]:
            self.config['members']['sample'] = {'kind':kind, 'cmd':[path]}
            self.write_config()
            self.assertNotEqual(self.cli('preview','ask',str(self.folder),'test','--to','sample').returncode,0)
        self.assertFalse((self.base/'runs').exists())

    def test_cli_failure_never_launches_an_app_or_inherits_the_terminal(self):
        self.add_fake('reviewer', 'agy', body="""
import sys
assert '-p' in sys.argv and '--output-format' in sys.argv
assert not sys.stdin.isatty() and not sys.stdin.read()
print('listen tcp 127.0.0.1:0: bind: operation not permitted',file=sys.stderr)
sys.exit(1)
""")
        p = self.cli('run', 'ask', str(self.folder), 'task', '--to', 'reviewer', '--json')
        self.assertEqual(p.returncode, 2, p.stderr)
        result = json.loads(p.stdout)
        self.assertIn('bind:', result['error']['message'])
        self.assertEqual(result['identity']['channel'], 'cli')
        self.assertFalse(result['descriptor']['interaction']['ui_fallback'])
        self.assertIn('主助手', p.stderr)
        self.assertEqual(len(list((self.base/'runs').glob('*/record.json'))), 1)

    @unittest.skipIf(os.name == 'nt', 'POSIX fixture')
    def test_launcher_and_alias_blocked_before_any_batch_child(self):
        marker = self.base/'called'
        script = self.base/'open'
        script.write_text('#!/bin/sh\ntouch "'+str(marker)+'"\nexit 2\n')
        script.chmod(0o700)
        alias = self.base/'helper'
        alias.symlink_to(script)
        self.add_fake('good',body='from pathlib import Path;Path('+repr(str(marker))+').touch()')
        self.config['members']['bad'] = {'kind':'agy','cmd':[str(alias)]}
        self.write_config()
        for argv in [('preview','ask',str(self.folder),'test','--to','bad'),
                     ('batch','ask',str(self.folder),'test','--to','good,bad'),
                     ('models','bad'), ('test','bad'),
                     ('run','ask',str(self.folder),'test','--to','bad','--force')]:
            with self.subTest(argv=argv):
                p = self.cli(*argv)
                self.assertNotEqual(p.returncode, 0, p.stderr)
                self.assertIn('CLI', p.stderr)
                self.assertFalse(marker.exists())
        self.assertFalse(list((self.base/'runs').glob('*/record.json')))

    def test_launch_policy_examines_config_only(self):
        for cmd in (['/usr/bin/open','-a','Antigravity'], ['antigravity://new'],
                    ['C:\\Windows\\explorer.EXE'], ['chrome','https://example.org'],
                    ['/Applications/Antigravity.app/Contents/MacOS/Antigravity'],
                    ['agy','--prompt-interactive'], ['agy','--remote-control'],
                    ['env','open','-a','Claude'], ['osascript','-e','activate']):
            with self.subTest(cmd=cmd):
                self.config['members']['bad'] = {'kind':'acp','cmd':cmd}
                self.write_config()
                self.assertNotEqual(self.cli('preview','ask',str(self.folder),'q','--to','bad').returncode,0)
        self.add_fake('ok')
        p = self.cli('run','ask',str(self.folder),'explain https://example.org and open -a','--to','ok','--json')
        self.assertEqual(p.returncode,0,p.stderr)
        recorded = (self.base/'runs'/json.loads(p.stdout)['id']/'prompt.txt').read_text()
        self.assertIn('主助手',recorded)
        self.assertIn('网页',recorded)

    @unittest.skipIf(os.name == 'nt', 'POSIX fixture')
    def test_vscode_only_pin_no_global_substitution(self):
        marker = self.base/'global-ran'
        other = self.base/'claude'
        other.write_text('#!/bin/sh\ntouch "'+str(marker)+'"\n')
        other.chmod(0o700)
        self.env['PATH'] = str(self.base)+os.pathsep+self.env.get('PATH','')
        plugin = self.base.resolve()/'.vscode/extensions/anthropic.claude-code-2.1.325-darwin-arm64/resources/native-binary/claude'
        plugin.parent.mkdir(parents=True)
        plugin.write_text("""#!/bin/sh
cat >/dev/null
printf '%s\\n' '{"result":"from plugin"}'
""")
        plugin.chmod(0o700)
        self.config['members']['claude'] = {'kind':'claude','cmd':[str(other)],'account_label':'unchanged'}
        self.config['tested']['claude'] = {'answers':True}
        self.write_config()
        p = self.cli('member','pin-cli','claude','vscode-claude',str(plugin))
        self.assertEqual(p.returncode,0,p.stderr)
        config = json.loads(self.config_path.read_text())
        self.assertNotIn('claude', config['tested'])
        self.assertEqual(config['members']['claude']['account_label'],'unchanged')
        argv = ('ask',str(self.folder),'task','--to','claude','--json')
        p = self.cli('run',*argv)
        self.assertEqual(p.returncode,0,p.stderr)
        r = json.loads(p.stdout)
        self.assertEqual(r['result']['answer'],'from plugin')
        self.assertEqual(r['identity']['cli_source'],'vscode-claude')
        plugin.unlink()
        for replacement in [None,other]:
            if replacement: plugin.symlink_to(replacement)
            self.assertNotEqual(self.cli('run',*argv).returncode,0)
        self.assertFalse(marker.exists())

    def test_pin_requires_native_kind_and_matching_executable(self):
        self.add_fake('bad')
        for source in ('standalone-agy','vscode-claude','unknown'):
            self.config['members']['bad']['cli_source'] = source
            self.write_config()
            self.assertNotEqual(self.cli('run','ask',str(self.folder),'task','--to','bad').returncode,0)
            doctor = json.loads(self.cli('doctor').stdout)
            self.assertFalse(doctor['members'][0]['channel_allowed'])

    def test_case_rejects_gui_before_dispatch(self):
        self.config['members']['bad']={'kind':'acp','cmd':['xdg-open','https://example.org']}
        self.write_config()
        task = self.base/'task.txt'
        task.write_text('review')
        c = self.cli('case','create',str(self.folder),'--task-file',str(task),'--json')
        cid = json.loads(c.stdout)['case_id']
        p = self.cli('case','preview',cid,'--to','bad','--json')
        self.assertNotEqual(p.returncode,0)
        self.assertIn('CLI',p.stderr)
        self.assertFalse(list((self.base/'runs').glob('*/record.json')))

    @unittest.skipIf(os.name == 'nt', 'POSIX fixture')
    def test_standalone_pin_and_auth_failure_require_no_other_window(self):
        agy = self.base.resolve()/'agy'
        agy.write_text('#!/bin/sh\necho "Not logged in" >&2\nexit 1\n')
        agy.chmod(0o700)
        self.config['members']['antigravity'] = {'kind':'agy','cmd':['agy'],'login':['login']}
        self.write_config()
        before = self.config_path.read_bytes()
        p = self.cli('member','pin-cli','antigravity','vscode-claude',str(agy))
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(self.config_path.read_bytes(),before)
        p = self.cli('member','pin-cli','antigravity','standalone-agy',str(agy))
        self.assertEqual(p.returncode,0,p.stderr)
        # This fake script tests auth after a successful host check. It never uses a socket.
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        from test_reliability import cast
        with patch.dict(os.environ, self.env, clear=True), patch.dict(cast.EXECUTION.__dict__, clear=True), \
                patch('ac_runtime.probe', return_value={'loopback_bind':'ok'}), \
                redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
            with self.assertRaises(cast.Fail) as caught:
                cast.run(['ask',str(self.folder),'task','--to','antigravity','--json'])
        self.assertEqual(caught.exception.code,2)
        self.assertEqual(json.loads(out.getvalue())['error']['category'],'auth')
        self.assertIn('不执行登录',err.getvalue())
        self.assertNotIn('请用户自己在终端',err.getvalue())
        self.assertEqual(len(list((self.base/'runs').glob('*/record.json'))),1)

    def test_acp_ui_permission_is_cancelled_and_run_stops(self):
        from test_review_regressions import ACP_BASE
        for request in ({'kind':'browser'}, {'kind':'execute','rawInput':{'command':'open -a Antigravity'}}):
            sent = {'id':99,'method':'session/request_permission','params':{
                'toolCall':request,'options':[{'optionId':'yes','kind':'allow_once'}]}}
            body = ACP_BASE.replace("result={'stopReason':'end_turn'}",
                                    "print(json.dumps("+repr(sent)+"),flush=True)\n  sys.stdin.readline()")
            self.add_fake('one','acp',body)
            p = self.cli('run','ask',str(self.folder),'task','--to','one','--json')
            self.assertEqual(p.returncode,2,p.stderr)
            data = json.loads(p.stdout)
            self.assertEqual(data['error']['category'],'interaction')
            self.assertEqual(data['identity']['channel'],'acp-stdio')
            self.assertEqual(data['status'],'failed')
            self.assertTrue(any(e['type']=='permission' for e in data['result']['events']))
