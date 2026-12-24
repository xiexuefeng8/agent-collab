import json
import sys
from test_reliability import LocalCase


class MemberCliTests(LocalCase):
    def test_first_remains_dynamic(self):
        self.add_fake('one'); self.add_fake('two')
        p=self.cli('set','ask','--first','one')
        self.assertEqual(p.returncode,0,p.stderr)
        config=json.loads(self.config_path.read_text())
        self.assertNotIn('order',config['scenes']['ask'])
        self.assertEqual(config['scenes']['ask']['first'],'one')

    def test_disable_edit_remove_and_readd(self):
        self.add_fake('claude')
        p=self.cli('member','edit','claude','--label','work','--tags','one,two')
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertEqual(json.loads(self.config_path.read_text())['members']['claude']['tags'],['one','two'])
        p=self.cli('member','disable','claude'); self.assertEqual(p.returncode,0,p.stderr)
        p=self.cli('run','ask',str(self.folder),'task','--to','claude')
        self.assertNotEqual(p.returncode,0)
        self.assertFalse((self.base/'runs').exists())
        self.assertEqual(self.cli('member','enable','claude').returncode,0)
        self.assertEqual(self.cli('member','remove','claude').returncode,0)
        cfg=json.loads(self.config_path.read_text()); self.assertIn('claude',cfg['removed_members'])
        p=self.cli('member','add','claude','claude',sys.executable,'-c','print("hi")')
        self.assertEqual(p.returncode,0,p.stderr)
        cfg=json.loads(self.config_path.read_text()); self.assertNotIn('claude',cfg['removed_members'])

    def test_legacy_member_named_edit_and_command_separator(self):
        p=self.cli('member','edit','claude','--',sys.executable,'--model','wrapped')
        self.assertEqual(p.returncode,0,p.stderr)
        cmd=json.loads(self.config_path.read_text())['members']['edit']['cmd']
        self.assertEqual(cmd[-2:],['--model','wrapped'])

    def test_first_and_order_conflict_rejected(self):
        self.add_fake('one')
        p=self.cli('set','ask','--first','one','--order','one')
        self.assertEqual(p.returncode,1,p.stderr)
