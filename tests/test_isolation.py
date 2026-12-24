"""Filesystem isolation and private storage, without contacting providers."""
import importlib
import json
import multiprocessing
import os
from pathlib import Path
import platform
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sandbox_test_support import require_sandbox

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _secure_files_in_process(paths, barrier, output):
    """Real independent creators; synchronize each fresh lock-file attempt."""
    import ac_private
    failures = []
    for path in paths:
        barrier.wait(timeout=15)
        try:
            ac_private.secure_file(path)
        except OSError as error:
            failures.append(type(error).__name__ + ': ' + str(error))
    output.put(failures)


class IsolationTests(unittest.TestCase):
    def module(self, name):
        try:
            return importlib.import_module(name)
        except ImportError:
            self.fail(name + ' is not implemented')

    def test_unsupported_platform_refuses_execution(self):
        isolation = self.module('ac_isolation')
        with mock.patch.object(isolation.platform, 'system', return_value='UnknownOS'):
            self.assertFalse(isolation.strict_capability()['supported'])
            with self.assertRaises(isolation.IsolationError):
                isolation.wrap_command([sys.executable, '-c', 'pass'], Path.cwd())

    def test_capability_discloses_network_and_cache_boundaries(self):
        capability = self.module('ac_isolation').strict_capability()
        self.assertFalse(capability['network_isolated'])
        self.assertIn('explicit', capability['account_cache_policy'])

    def test_reads_search_git_and_explicit_scratch_with_project_write_blocked(self):
        require_sandbox()
        isolation = self.module('ac_isolation')
        self.assertTrue(isolation.strict_capability()['supported'])
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            project, scratch = root / 'project', root / 'scratch'
            project.mkdir(); scratch.mkdir()
            (project / 'input.txt').write_text('needle')
            subprocess.run(['git', 'init', '-q', str(project)], check=True)
            script = '''import json,os,pathlib,subprocess,sys
p,s=map(pathlib.Path,sys.argv[1:])
assert (p/'input.txt').read_text()=='needle'
assert 'input.txt' in [x.name for x in p.rglob('*.txt')]
assert subprocess.run(['git','-C',str(p),'rev-parse','--is-inside-work-tree'],capture_output=True,text=True,check=True).stdout.strip()=='true'
(s/'cache.txt').write_text('cache')
blocked=[]
for name,op in [('write',lambda:(p/'input.txt').write_text('changed')),('create',lambda:(p/'new').touch()),('unlink',lambda:(p/'input.txt').unlink()),('rename',lambda:(p/'input.txt').rename(s/'moved')),('chmod',lambda:(p/'input.txt').chmod(0o777)),('link',lambda:os.link(p/'input.txt',s/'linked'))]:
 try: op()
 except OSError: blocked.append(name)
print(json.dumps(blocked))
'''
            result = subprocess.run(isolation.wrap_command([sys.executable, '-B', '-c', script, str(project), str(scratch)], project, [scratch]), capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), ['write', 'create', 'unlink', 'rename', 'chmod', 'link'])
            self.assertEqual((project / 'input.txt').read_text(), 'needle')
            self.assertEqual((scratch / 'cache.txt').read_text(), 'cache')

    def test_writable_paths_cannot_overlap_project(self):
        isolation = self.module('ac_isolation')
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve(); project = root / 'project'; project.mkdir()
            child = project / 'cache'; child.mkdir()
            for writable in (root, project, child):
                with self.assertRaises(isolation.IsolationError):
                    isolation.wrap_command(['true'], project, [writable])

    def test_exact_cache_file_can_be_writable_without_writable_parent(self):
        require_sandbox()
        isolation = self.module('ac_isolation')
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve(); project = root / 'project'; project.mkdir()
            cache = root / 'cache.json'; cache.write_text('old')
            script = 'import pathlib,sys;p=pathlib.Path(sys.argv[1]);p.write_text("new")\ntry:(p.parent/"other").write_text("bad")\nexcept PermissionError:sys.exit(0)\nsys.exit(9)'
            result = subprocess.run(isolation.wrap_command([sys.executable, '-B', '-c', script, str(cache)], project, [cache]), capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(cache.read_text(), 'new')

    def test_private_permissions_and_links(self):
        private = self.module('ac_private')
        if os.name != 'posix':
            self.skipTest('POSIX permission and link contract')
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve(); folder = root / 'nested' / 'private'
            private.secure_directory(folder)
            target = folder / 'record'; target.write_text('secret'); target.chmod(0o666)
            private.secure_file(target)
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual(target.read_text(), 'secret')
            link = root / 'linked'; link.symlink_to(folder, target_is_directory=True)
            for path, function in ((link, private.secure_directory), (link / 'record', private.secure_file)):
                with self.assertRaises(private.PrivateStorageError):
                    function(path)
            hard = folder / 'hard'; os.link(target, hard)
            with self.assertRaises(private.PrivateStorageError):
                private.secure_file(hard)

    def test_permission_failure_is_not_swallowed(self):
        if os.name != 'posix':
            self.skipTest('POSIX chmod failure injection')
        private = self.module('ac_private')
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw).resolve() / 'secret'; path.write_text('value')
            with mock.patch.object(private.os, 'fchmod', side_effect=PermissionError('denied')):
                with self.assertRaises(private.PrivateStorageError):
                    private.secure_file(path)

    def _assert_concurrent_private_creation(self, parents_exist):
        context = multiprocessing.get_context('spawn')
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            paths = [root / str(index) / 'nested' / '.cast.lock' for index in range(12)]
            if parents_exist:
                for path in paths:
                    path.parent.mkdir(parents=True, mode=0o700)
            barrier, output = context.Barrier(2), context.Queue()
            workers = [context.Process(target=_secure_files_in_process, args=(paths, barrier, output)) for _ in range(2)]
            try:
                for worker in workers:
                    worker.start()
                results = [output.get(timeout=30) for _ in workers]
                for worker in workers:
                    worker.join(timeout=10)
                    self.assertEqual(worker.exitcode, 0)
                self.assertEqual(results, [[], []], 'Concurrent creators must both succeed: ' + repr(results))
                for path in paths:
                    self.assertEqual(path.read_bytes(), b'')
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                    self.assertEqual(path.stat().st_nlink, 1)
            finally:
                for worker in workers:
                    if worker.is_alive():
                        worker.terminate()
                    worker.join(timeout=10)
                output.close()
                output.join_thread()

    @unittest.skipUnless(os.name == 'posix', 'POSIX concurrent creation')
    def test_concurrent_private_file_creation_with_missing_parent_directories(self):
        self._assert_concurrent_private_creation(False)

    @unittest.skipUnless(os.name == 'posix', 'POSIX concurrent creation')
    def test_concurrent_private_file_creation_with_existing_parent_directories(self):
        self._assert_concurrent_private_creation(True)

    @unittest.skipUnless(platform.system() == 'Darwin', 'macOS extended ACL')
    def test_private_file_removes_existing_extended_acl(self):
        private = self.module('ac_private')
        with tempfile.TemporaryDirectory() as raw:
            target = Path(raw).resolve() / 'record'; target.write_text('secret')
            subprocess.run(['/bin/chmod', '+a', 'everyone allow read', str(target)], check=True)
            before = subprocess.run(['/bin/ls', '-le', str(target)], capture_output=True, text=True, check=True)
            # macOS can print a group qualifier or the Everyone UUID.
            self.assertRegex(before.stdout,
                             r'(?im)^\s*\d+:\s+(?:group:)?(?:everyone|ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C) allow read$')
            private.secure_file(target)
            after = subprocess.run(['/bin/ls', '-le', str(target)], capture_output=True, text=True, check=True)
            self.assertNotRegex(after.stdout, r'(?m)^\s*\d+:')
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(target.read_text(), 'secret')

    @unittest.skipUnless(os.name == 'nt', 'native Windows ACL verification')
    def test_windows_private_storage_verifies_acl_and_preserves_contents(self):
        private = self.module('ac_private')
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw) / 'private' / 'nested'
            private.secure_directory(directory)
            target = directory / 'record'
            private.secure_file(target)
            target.write_text('secret', encoding='utf-8')
            private.secure_file(target)
            self.assertEqual(target.read_text(encoding='utf-8'), 'secret')
            # Use .NET directly. The PowerShell Security module is optional on CI.
            command = "$ErrorActionPreference='Stop'; $a=[System.IO.File]::GetAccessControl($env:AC_PRIVATE_TEST_PATH); $s=[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value; $r=@($a.Access); if(-not $a.AreAccessRulesProtected -or $r.Count -ne 1 -or $r[0].IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value -ne $s -or $r[0].FileSystemRights -ne [System.Security.AccessControl.FileSystemRights]::FullControl){exit 9}"
            powershell = Path(os.environ['SystemRoot']) / 'System32' / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe'
            env = dict(os.environ, AC_PRIVATE_TEST_PATH=str(target))
            run = subprocess.run([str(powershell), '-NoProfile', '-NonInteractive', '-Command', command], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)

    @unittest.skipUnless(os.name == 'nt', 'native Windows concurrent private storage')
    def test_windows_parallel_capture_does_not_reapply_protected_parent_dacl(self):
        import ctypes
        from concurrent.futures import ThreadPoolExecutor

        private = self.module('ac_private')
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw) / 'private'
            private.secure_directory(directory)

            def capture(index):
                private.secure_directory(directory)
                # Simulate a capture created with inherited permissions.
                target = directory / str(index)
                target.write_bytes(b'payload')
                private.secure_file(target)
                return target

            with ThreadPoolExecutor(max_workers=4) as workers:
                targets = list(workers.map(capture, range(24)))

            # Recheck each descriptor without allowing a second write to repair it.
            load = ctypes.WinDLL
            def read_only(name, **kwargs):
                library = load(name, **kwargs)
                if name == 'advapi32':
                    library.SetSecurityInfo = mock.Mock(side_effect=AssertionError('redundant DACL write'))
                return library

            with mock.patch.object(ctypes, 'WinDLL', side_effect=read_only):
                private.secure_directory(directory)
                for target in targets:
                    private.secure_file(target)
                    self.assertEqual(target.read_bytes(), b'payload')


if __name__ == '__main__':
    unittest.main()
