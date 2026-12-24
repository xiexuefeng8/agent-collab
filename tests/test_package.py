"""Deterministic bundles and recoverable installs in disposable directories."""
import importlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class PackageTests(unittest.TestCase):
    def setUp(self):
        try:
            self.package = importlib.import_module('ac_package')
        except ImportError:
            self.fail('ac_package is not implemented')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def copy_source(self):
        source = self.root / 'source'
        source.mkdir()
        for name in ('LICENSE', 'UPSTREAM.json', 'CHANGELOG.md', 'README.md',
                     'SKILL.md', 'COLLABORATION.md', 'agents.json', 'agent-collab', 'cast.py'):
            shutil.copy2(ROOT / name, source / name)
        for module in ROOT.glob('ac_*.py'):
            shutil.copy2(module, source / module.name)
        for name in ('scenes', 'references'):
            shutil.copytree(ROOT / name, source / name)
        return source

    def bundle(self):
        bundle = self.root / 'release.zip'
        self.package.build_bundle(ROOT, bundle)
        return bundle

    def altered(self, bundle, transform):
        other = self.root / 'altered.zip'
        with zipfile.ZipFile(bundle) as source, zipfile.ZipFile(other, 'w') as target:
            for info in source.infolist():
                name, data, mode = transform(info.filename, source.read(info), info.external_attr)
                changed = zipfile.ZipInfo(name); changed.create_system = 3; changed.external_attr = mode
                target.writestr(changed, data)
        return other

    def test_bundle_is_deterministic_complete_and_excludes_personal_state(self):
        source = self.copy_source()
        (source / 'state.json').write_text('PERSONAL_SECRET')
        (source / '.env').write_text('PERSONAL_SECRET')
        a, b = self.root / 'a.zip', self.root / 'b.zip'
        self.package.build_bundle(source, a); self.package.build_bundle(source, b)
        self.assertEqual(a.read_bytes(), b.read_bytes())
        manifest = self.package.verify_bundle(a)
        for name in ('cast.py', 'agent-collab', 'ac_isolation.py', 'ac_private.py', 'ac_package.py', 'SKILL.md', 'references/usage.md', 'scenes/work.md', 'LICENSE', 'UPSTREAM.json', 'CHANGELOG.md'):
            self.assertIn(name, manifest['files'])
        self.assertEqual(manifest['product_version'],'0.8.0')
        self.assertIn('ac_export.py', manifest['files'])
        for name in ('COLLABORATION.md','ac_rules.py','ac_rule_install.py','ac_discussion.py','ac_decisions.py','ac_perspectives.py','scenes/deliberate.md'):
            self.assertIn(name,manifest['files'])
        self.assertIn('name: agent-collab', (source / 'SKILL.md').read_text(encoding='utf-8').splitlines())
        self.assertNotIn('state.json', manifest['files'])
        self.assertNotIn('.env', manifest['files'])
        self.assertNotIn(b'PERSONAL_SECRET', a.read_bytes())

    def test_rejects_modified_payload_and_unsafe_members(self):
        bundle = self.bundle()
        cases = [
            lambda n, d, m: (n, b'changed' if n == 'cast.py' else d, m),
            lambda n, d, m: ('../escape' if n == 'cast.py' else n, d, m),
            lambda n, d, m: (n, d, (stat.S_IFLNK | 0o777) << 16 if n == 'cast.py' else m),
        ]
        for transform in cases:
            with self.assertRaises(self.package.PackageError):
                self.package.verify_bundle(self.altered(bundle, transform))
        self.assertFalse((self.root.parent / 'escape').exists())

    def test_discussion_release_cannot_omit_its_scene(self):
        source = self.copy_source()
        (source/'scenes/deliberate.md').unlink(missing_ok=True)
        with self.assertRaises(self.package.PackageError):
            self.package.build_bundle(source,self.root/'bad.zip')

    def test_install_round_trip_and_backup_rollback(self):
        bundle = self.bundle(); target = self.root / 'installed'
        target.mkdir(); (target / 'old.txt').write_text('original')
        outcome = self.package.install_bundle(bundle, target)
        self.assertTrue(Path(outcome['backup']).is_dir())
        self.assertEqual((target / 'LICENSE').read_bytes(), (ROOT / 'LICENSE').read_bytes())
        result = subprocess.run([sys.executable, '-B', str(target / 'agent-collab'), '--help'], capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.package.rollback_install(target)
        self.assertEqual((target / 'old.txt').read_text(), 'original')
        self.assertFalse((target / 'cast.py').exists())

    def test_install_failure_restores_original(self):
        bundle = self.bundle(); target = self.root / 'installed'
        target.mkdir(); (target / 'old.txt').write_text('original')
        real_replace = self.package.os.replace
        def interrupt(source, destination):
            if Path(source).is_dir() and '.stage-' in Path(source).name and Path(destination) == target:
                raise OSError('injected interruption before promotion')
            return real_replace(source, destination)
        with mock.patch.object(self.package.os, 'replace', side_effect=interrupt):
            with self.assertRaises(self.package.PackageError):
                self.package.install_bundle(bundle, target)
        self.assertEqual((target / 'old.txt').read_text(), 'original')
        self.assertFalse((target / 'cast.py').exists())

    def test_process_interruption_is_recoverable(self):
        bundle = self.bundle(); target = self.root / 'installed'
        target.mkdir(); (target / 'old.txt').write_text('original')
        code = '''import os,pathlib,sys
sys.path.insert(0,sys.argv[1])
import ac_package
original=ac_package.os.replace
def interrupt(source,destination):
 if pathlib.Path(source).is_dir() and '.stage-' in pathlib.Path(source).name and pathlib.Path(destination)==pathlib.Path(sys.argv[3]): os._exit(71)
 return original(source,destination)
ac_package.os.replace=interrupt
ac_package.install_bundle(sys.argv[2],sys.argv[3])
'''
        run = subprocess.run([sys.executable, '-B', '-c', code, str(ROOT), str(bundle), str(target)], capture_output=True, text=True)
        self.assertEqual(run.returncode, 71, run.stderr)
        self.package.recover_install(target)
        self.assertEqual((target / 'old.txt').read_text(), 'original')
        self.assertFalse((target / 'cast.py').exists())

    def test_rollback_refuses_modified_backup(self):
        bundle = self.bundle(); target = self.root / 'installed'
        target.mkdir(); (target / 'old.txt').write_text('original')
        outcome = self.package.install_bundle(bundle, target)
        (Path(outcome['backup']) / 'old.txt').write_text('modified')
        with self.assertRaises(self.package.PackageError):
            self.package.rollback_install(target)
        self.assertTrue((target / 'cast.py').is_file())

    def test_recovery_refuses_competing_target_after_interruption(self):
        bundle = self.bundle(); target = self.root / 'installed'
        target.mkdir(); (target / 'old.txt').write_text('original')
        code = '''import os,pathlib,sys
sys.path.insert(0,sys.argv[1])
import ac_package
original=ac_package.os.replace
def interrupt(source,destination):
 if pathlib.Path(source).is_dir() and '.stage-' in pathlib.Path(source).name and pathlib.Path(destination)==pathlib.Path(sys.argv[3]): os._exit(71)
 return original(source,destination)
ac_package.os.replace=interrupt
ac_package.install_bundle(sys.argv[2],sys.argv[3])
'''
        run = subprocess.run([sys.executable, '-B', '-c', code, str(ROOT), str(bundle), str(target)], capture_output=True, text=True)
        self.assertEqual(run.returncode, 71, run.stderr)
        target.mkdir(); (target / 'competing.txt').write_text('preserve me')
        with self.assertRaises(self.package.PackageError):
            self.package.recover_install(target)
        self.assertEqual((target / 'competing.txt').read_text(), 'preserve me')
        self.assertEqual(len(list(self.root.glob('.installed.backup-*'))), 1)
        self.assertEqual(len(list(self.root.glob('.installed.stage-*'))), 1)

    def test_install_refuses_link_target_and_link_source(self):
        bundle = self.bundle(); outside = self.root / 'outside'; outside.mkdir()
        target = self.root / 'installed'
        try:
            target.symlink_to(outside, target_is_directory=True)
        except OSError as error:
            self.skipTest('Platform does not permit symbolic-link fixtures: ' + str(error))
        with self.assertRaises(self.package.PackageError):
            self.package.install_bundle(bundle, target)
        self.assertEqual(list(outside.iterdir()), [])
        source = self.copy_source()
        (source / 'cast.py').unlink()
        (source / 'cast.py').symlink_to(ROOT / 'cast.py')
        with self.assertRaises(self.package.PackageError):
            self.package.build_bundle(source, self.root / 'bad.zip')

    @unittest.skipUnless(os.name == 'nt', 'native Windows reparse-point check')
    def test_windows_junction_target_is_refused(self):
        bundle = self.bundle(); outside = self.root / 'outside'; outside.mkdir()
        target = self.root / 'installed'
        command = Path(os.environ['SystemRoot']) / 'System32' / 'cmd.exe'
        run = subprocess.run([str(command), '/c', 'mklink', '/J', str(target), str(outside)], capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        try:
            with self.assertRaises(self.package.PackageError):
                self.package.install_bundle(bundle, target)
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            os.rmdir(target)


if __name__ == '__main__':
    unittest.main()
