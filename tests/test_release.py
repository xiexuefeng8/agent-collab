"""Verify the repository skill link and standalone offline installation."""
import json
import subprocess
import sys
from test_reliability import LocalCase, ROOT
import ac_package

class ReleaseTests(LocalCase):
    def test_installed_skill_runs_both_entries(self):
        install = self.base / 'agent-collab'
        bundle = self.base / 'skill.zip'
        ac_package.build_bundle(ROOT, bundle)
        ac_package.install_bundle(bundle, install)
        self.assertIn('name: agent-collab', (install/'SKILL.md').read_text(encoding='utf-8').splitlines())
        self.assertTrue((install/'references/usage.md').is_file())
        self.add_fake('one')
        for entry in ('cast.py','agent-collab'):
            p=subprocess.run([sys.executable,str(install/entry),'doctor'],env=self.env,cwd=str(self.folder),capture_output=True,text=True)
            self.assertEqual(p.returncode,0,p.stderr)
            self.assertEqual(json.loads(p.stdout)['model_calls'],0)
        p=subprocess.run([sys.executable,str(install/'agent-collab'),'run','ask',str(self.folder),'task','--to','one','--json'],env=self.env,capture_output=True,text=True)
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertEqual(json.loads(p.stdout)['status'],'succeeded')

    def test_single_skill_link_to_repository_root(self):
        link = self.base / 'skills' / 'agent-collab'
        link.parent.mkdir()
        try:
            link.symlink_to(ROOT, target_is_directory=True)
        except OSError as error:
            self.skipTest('Directory symlinks unavailable: ' + str(error))
        self.assertIn('name: agent-collab', (link / 'SKILL.md').read_text(encoding='utf-8').splitlines())
        self.assertFalse((link / 'agent-cast').exists())
        result = subprocess.run([sys.executable, '-B', str(link / 'agent-collab'), 'doctor'],
                                cwd=self.folder, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['model_calls'], 0)
