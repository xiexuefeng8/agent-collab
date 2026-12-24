"""Local host instruction lifecycle and bounded automatic deliberations, without providers."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

from test_reliability import LocalCase, ROOT
from test_deliberate import DiscussionCase
import ac_rule_install as hooks


class HostRulesTests(LocalCase):
    def setUp(self):
        super().setUp()
        self.home = self.base.resolve() / 'temp home 中文'
        self.claude = self.home / hooks.HOSTS['claude']
        self.codex = self.home / hooks.HOSTS['codex']

    def invoke(self, command, *args, code=0):
        proc = self.cli('rules', command, '--home', str(self.home), *args, '--json')
        self.assertEqual(proc.returncode, code, proc.stderr)
        self.assertNotIn('Traceback', proc.stderr)
        return json.loads(proc.stdout) if proc.stdout else {}

    def test_windows_rule_quotes_actual_python_and_entry_for_powershell(self):
        root = Path("Tools $x/O'Brien")
        with mock.patch.object(hooks.os, 'name', 'nt'), mock.patch.object(
                hooks.sys, 'executable', "Python $x/It's mine/python.exe"):
            body = hooks._body(root)
        self.assertIn("& 'Python $x/It''s mine/python.exe' -X utf8 -B '", body)
        self.assertIn("O''Brien", body)
        self.assertIn("agent-collab' rules show", body)

    def test_windows_read_only_instructions_are_protected_before_any_write(self):
        if os.name != 'nt':
            self.skipTest('Windows read-only attribute')
        self.claude.parent.mkdir(parents=True)
        self.claude.write_bytes(b'personal')
        self.claude.chmod(0o400)
        self.addCleanup(self.claude.chmod, 0o600)
        result = self.invoke('install', '--hosts', 'codex,claude', code=1)
        self.assertFalse(result['ok'])
        self.assertIn('只读', str(result['hosts']))
        self.assertFalse(self.codex.exists())
        self.assertEqual(self.claude.read_bytes(), b'personal')

    def test_preview_and_status_leave_no_files(self):
        plan = self.invoke('install','--dry-run')
        self.assertEqual(len(plan['planned']),5)
        self.assertEqual(plan['changed'],[])
        self.assertEqual(self.invoke('status')['model_calls'],0)
        self.assertFalse(self.home.exists())

    def test_all_hosts_single_source_idempotent_removal_preserves_personal_bytes(self):
        old = b'\xef\xbb\xbf# custom\r\nPRIVATE-NOTE'
        self.claude.parent.mkdir(parents=True)
        self.claude.write_bytes(old)
        self.codex.parent.mkdir()
        self.codex.touch()
        installed = self.invoke('install')
        self.assertNotIn('PRIVATE-NOTE',str(installed))
        self.assertEqual(installed['changed'],list(hooks.HOSTS))
        backup = Path(installed['backup']) / 'claude.md'
        self.assertEqual(backup.read_bytes(),old)
        if os.name == 'posix':
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        for row in self.invoke('status')['hosts']:
            text = Path(row['path']).read_text(encoding='utf-8')
            self.assertIn(str(ROOT / 'COLLABORATION.md'),text)
            self.assertEqual(text.count(hooks.START),1)
            self.assertEqual(row['state'],'current')
        self.assertTrue(self.claude.read_bytes().startswith(old))
        self.assertFalse(self.invoke('install')['changed'])
        self.assertFalse(self.invoke('update')['changed'])
        self.assertEqual(len(self.invoke('uninstall')['changed']),5)
        self.assertEqual(self.claude.read_bytes(),old)
        self.assertEqual(self.codex.read_bytes(),b'')
        self.assertFalse((self.home / hooks.HOSTS['dsh']).exists())
        self.assertFalse(self.invoke('uninstall')['changed'])

    def test_update_only_old_block_and_keep_later_user_edits(self):
        self.claude.parent.mkdir(parents=True)
        self.claude.write_bytes(b'old\n')
        hooks.manage(self.base/'past','install',['claude'],self.home,False)
        self.claude.write_bytes(self.claude.read_bytes()+b'later\n')
        self.assertEqual(self.invoke('status')['hosts'][0]['state'],'outdated')
        self.assertFalse(self.invoke('install',code=1)['ok'])
        plan=self.invoke('update','--dry-run')
        self.assertEqual(plan['planned'],['claude'])
        self.assertEqual(self.invoke('update')['changed'],['claude'])
        self.assertIn(str(ROOT/'COLLABORATION.md'),self.claude.read_text(encoding='utf-8'))
        self.assertFalse(self.codex.exists())
        self.invoke('uninstall')
        self.assertEqual(self.claude.read_bytes(),b'old\nlater\n')

    def test_host_selection_and_preserve_new_user_text(self):
        self.invoke('install','--hosts','claude,dsh')
        self.assertFalse(self.codex.exists())
        self.claude.write_bytes(self.claude.read_bytes()+b'added')
        self.invoke('uninstall','--hosts','claude')
        self.assertEqual(self.claude.read_bytes(),b'added')
        self.assertTrue((self.home/hooks.HOSTS['dsh']).is_file())
        self.invoke('install','--hosts','claude,typo',code=1)

    def test_damaged_duplicate_or_customized_block_prevents_all_changes(self):
        self.invoke('install','--hosts','claude')
        original=self.claude.read_text(encoding='utf-8')
        for bad in (original*2,original.replace(hooks.END,''),original.replace('manual','edited')):
            self.claude.write_bytes(bad.encode())
            for action in ('install','update','uninstall','status'):
                self.assertFalse(self.invoke(action,code=1)['ok'])
                self.assertEqual(self.claude.read_bytes(),bad.encode())
                self.assertFalse(self.codex.exists())

    def test_codex_override_reports_shadowing(self):
        self.codex.parent.mkdir(parents=True)
        self.codex.with_name('AGENTS.override.md').write_text('only this')
        report=self.invoke('install',code=1)
        self.assertIn('override',str(report))
        self.assertFalse(self.claude.exists())

    def test_symlinks_never_followed_for_instruction_writes(self):
        outside=self.base/'outside'
        outside.write_text('untouched')
        self.claude.parent.mkdir(parents=True)
        try:
            self.claude.symlink_to(outside)
        except OSError:
            self.skipTest('Symlink unavailable')
        self.invoke('install',code=1)
        self.assertEqual(outside.read_text(),'untouched')
        self.assertFalse(self.codex.exists())

    def test_failure_rolls_back_previous_hosts(self):
        self.claude.parent.mkdir(parents=True)
        self.claude.write_bytes(b'original')
        write = hooks._write
        def fail(change):
            if change.path == self.codex:
                raise OSError('injected')
            write(change)
        with mock.patch.object(hooks,'_write',side_effect=fail):
            with self.assertRaisesRegex(OSError,'injected'):
                hooks.manage(ROOT,'install',list(hooks.HOSTS),self.home,False)
        self.assertEqual(self.claude.read_bytes(),b'original')
        self.assertFalse((self.home/hooks.HOSTS['codex-personal']).exists())

    def test_no_overwrite_when_edited_after_preview(self):
        self.claude.parent.mkdir(parents=True)
        self.claude.write_bytes(b'old')
        _,change=hooks._plan(self.claude,hooks._body(ROOT),'install')
        self.claude.write_bytes(b'new')
        with self.assertRaises(ValueError):
            hooks._write(change)
        self.assertEqual(self.claude.read_bytes(),b'new')


class RulesPolicyTests(DiscussionCase):
    def setUp(self):
        super().setUp()
        self.env['AGENT_COLLAB_HOST']='Lead'
        self.add_fake('Lead')
        self.task = self.base/'neutral.txt'
        self.task.write_text('Choose an architecture')
        self.scope=['--project',str(self.folder),'--me','Lead']
        self.grant=['rules','mode','auto','--project',str(self.folder),'--to','North,South',
                    '--triggers','architecture,release','--max-calls','2']
        self.auto=['rules','auto','architecture',*self.scope,'--task-file',str(self.task),
                   '--lead-file',str(self.lead)]

    def test_default_suggest_and_manual_do_not_start_models(self):
        config=self.config_path.read_bytes()
        self.assertEqual(self.request('rules','show')['mode'],'suggest')
        self.assertEqual(self.request('rules','decide','release')['action'],'suggest')
        self.assertEqual(self.request('rules','decide','routine')['action'],'solo')
        self.request('rules','mode','manual','--dry-run')
        self.assertEqual(self.request('rules','mode')['mode'],'suggest')
        self.request('rules','mode','manual')
        self.assertEqual(self.request('rules','decide','release')['action'],'solo')
        self.assertEqual(self.request('rules','decide','routine','--requested')['action'],'explicit')
        self.request(*self.auto,'--dry-run',code=1)
        self.request('rules','mode','suggest')
        self.assertEqual(self.request('rules','mode')['mode'],'suggest')
        self.assertEqual(self.config_path.read_bytes(),config)
        self.assertEqual(self.calls(),[])

    def test_explicit_grant_and_two_step_automatic_execution(self):
        self.request(*self.grant)
        self.assertEqual(self.request('rules','decide','architecture',*self.scope)['action'],'auto')
        self.request(*self.auto,code=1)
        self.request(*self.auto,'--rounds','2','--dry-run',code=1)
        plan=self.request(*self.auto,'--dry-run')
        self.assertEqual((plan['max_calls'],plan['rounds'],plan['model_calls']),(2,1,0))
        self.assertEqual(plan['authorization']['trigger'],'architecture')
        self.assertEqual(self.calls(),[])
        self.request(*self.auto,'--expect','invalid',code=1)
        self.assertEqual(self.request('rules','mode')['remaining'],2)
        result=self.request(*self.auto,'--expect',plan['fingerprint'])
        self.assertEqual(result['status'],'succeeded')
        self.assertEqual(result['plan']['fingerprint'],plan['fingerprint'])
        self.assertEqual(self.request('rules','mode')['remaining'],0)
        self.assertEqual(self.request('rules','decide','architecture',*self.scope)['action'],'suggest')
        self.request(*self.auto,'--expect',plan['fingerprint'],code=1)
        self.assertEqual(len(self.calls()),2)

    def test_missing_wrong_or_changed_scope_is_refused(self):
        self.request('rules','mode','auto',code=1)
        self.request(*self.grant[:-1],'1',code=1)
        self.request(*self.grant[:-3],'routine','--max-calls','2',code=1)
        self.request(*self.grant)
        for event, scope in [('refactor',self.scope), ('release',[]),
                             ('release',['--project',str(self.base),'--me','Lead']),
                             ('release',[*self.scope[:-1],'North'])]:
            self.assertEqual(self.request('rules','decide',event,*scope)['action'],'suggest')
        self.request('rules','auto','refactor',*self.auto[3:],'--dry-run',code=1)
        self.config['members']['North']['cmd'].append('changed')
        self.write_config()
        self.request(*self.auto,'--dry-run',code=1)
        self.assertEqual(self.calls(),[])

    def test_changed_input_and_replaced_grant_break_fingerprint(self):
        self.request(*self.grant)
        fp=self.request(*self.auto,'--dry-run')['fingerprint']
        self.task.write_text('other')
        self.request(*self.auto,'--expect',fp,code=1)
        self.task.write_text('Choose an architecture')
        self.request(*self.grant)
        self.request(*self.auto,'--expect',fp,code=1)
        self.request('rules','mode','manual')
        self.request(*self.auto,'--expect',fp,code=1)
        self.assertEqual(self.calls(),[])

    def test_subagent_may_not_install_or_dispatch(self):
        proc=self.cli('rules','install','--home',str(self.base/'other'),AGENT_CAST_ACTIVE='1')
        self.assertEqual(proc.returncode,5)
        self.assertFalse((self.base/'other').exists())

    def test_corruption_never_resets_the_grant(self):
        config=Path(self.request(*self.grant)['settings'])
        config.write_text('{"mode":"auto"}')
        self.request(*self.auto,'--dry-run',code=1)
        self.request('rules','mode','auto',code=1)
        self.assertEqual(config.read_text(),'{"mode":"auto"}')
        self.assertEqual(self.calls(),[])

    def test_concurrent_dispatch_on_same_preview_cannot_overspend(self):
        self.request(*self.grant)
        fp=self.request(*self.auto,'--dry-run')['fingerprint']
        children = [subprocess.Popen([sys.executable,'-B',str(ROOT/'agent-collab'),*self.auto,
                    '--expect',fp], env=self.env, stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                    text=True) for _ in range(2)]
        for proc in children:
            proc.communicate(timeout=25)
        self.assertEqual(sorted(p.returncode for p in children),[0,1])
        self.assertEqual(len(self.calls()),2)
        self.assertEqual(self.request('rules','mode')['remaining'],0)


class RulePathTests(LocalCase):
    def setUp(self):
        super().setUp()
        self.home = self.base.resolve() / 'isolated home'
        self.home.mkdir()
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home))
        self.env.pop('AGENT_CAST_CONFIG', None)
        self.previous = self.home / '.config/agent-cast/rules/config.json'
        self.current = self.home / '.config/agent-collab/rules/config.json'

    def rules(self, *args, code=0):
        result = subprocess.run([sys.executable, '-B', str(ROOT / 'agent-collab'),
                                 'rules', *args, '--json'], env=self.env, text=True,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        return json.loads(result.stdout) if result.stdout else {}

    def legacy(self):
        from ac_request import digest
        data = dict(schema_version=1, mode='manual')
        self.previous.parent.mkdir(parents=True, exist_ok=True)
        self.previous.write_text(json.dumps(dict(data, checksum=digest(data))), encoding='utf-8')

    def test_fresh_default_uses_new_directory_and_keeps_member_config_separate(self):
        self.assertEqual(Path(self.rules('mode')['settings']), self.current)
        self.assertFalse(self.current.exists())
        self.assertEqual(Path(self.rules('mode', 'manual')['settings']), self.current)
        self.assertEqual(self.rules('mode')['mode'], 'manual')
        self.assertFalse(self.previous.exists())
        self.assertFalse((self.home / '.config/agent-cast/config.json').exists())

    def test_legacy_reads_and_previews_do_not_write_then_first_save_moves(self):
        self.legacy()
        before = self.previous.read_bytes()
        self.assertEqual(self.rules('mode')['mode'], 'manual')
        self.assertEqual(self.rules('decide', 'architecture')['action'], 'solo')
        self.rules('mode', 'suggest', '--dry-run')
        self.assertEqual(self.previous.read_bytes(), before)
        self.assertFalse(self.current.exists())
        self.assertEqual(Path(self.rules('mode', 'suggest')['settings']), self.current)
        self.assertFalse(self.previous.exists())
        self.assertEqual(self.rules('mode')['mode'], 'suggest')
        if os.name == 'posix':
            self.assertEqual(self.current.stat().st_mode & 0o777, 0o600)

    def test_new_file_wins_and_damage_never_reactivates_legacy_mode(self):
        self.rules('mode', 'suggest')
        self.legacy()
        self.assertEqual(self.rules('mode')['mode'], 'suggest')
        self.current.write_text('{}')
        self.rules('mode', code=1)
        self.assertEqual(self.current.read_text(), '{}')

    def test_explicit_profile_remains_isolated(self):
        self.legacy()
        self.env['AGENT_CAST_CONFIG'] = str(self.home / 'private' / 'work.json')
        custom = self.home / 'private/rules/work.json'
        self.assertEqual(Path(self.rules('mode', 'suggest')['settings']), custom)
        self.assertTrue(custom.is_file())
        self.assertTrue(self.previous.exists())
        self.assertFalse(self.current.exists())

    def member_path(self):
        result = subprocess.run(
            [sys.executable, '-B', '-c', 'import cast; print(cast.config_path())'],
            cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=10, check=True)
        return Path(result.stdout.strip())

    def test_fresh_member_config_and_rules_share_new_root(self):
        self.assertEqual(self.member_path(), self.current.parents[1] / 'config.json')
        self.rules('mode', 'manual')
        self.assertTrue((self.current.parents[1] / '.cast.lock').exists())
        self.assertFalse(self.previous.parents[1].exists())

    def test_existing_members_are_found_until_merged_and_new_path_wins(self):
        old = self.previous.parents[1] / 'config.json'
        new = self.current.parents[1] / 'config.json'
        old.parent.mkdir(parents=True)
        old.write_text('{}')
        self.assertEqual(self.member_path(), old)
        self.rules('mode', 'manual')
        self.assertEqual(self.member_path(), old)
        new.write_text('{}')
        self.assertEqual(self.member_path(), new)
        self.env['AGENT_CAST_CONFIG'] = str(old)
        self.assertEqual(self.member_path(), old)

    def test_compatibility_link_keeps_locks_and_rules_on_physical_path(self):
        old = self.previous.parents[1]
        new = self.current.parents[1]
        new.mkdir(parents=True)
        (new / 'config.json').write_text('{}')
        try:
            old.symlink_to(new, target_is_directory=True)
        except OSError:
            self.skipTest('Directory symlinks unavailable')
        self.env['AGENT_CAST_CONFIG'] = str(old / 'config.json')
        self.assertEqual(self.member_path(), new / 'config.json')
        self.assertEqual(Path(self.rules('mode', 'manual')['settings']), self.current)
        self.assertTrue((new / '.cast.lock').is_file())
