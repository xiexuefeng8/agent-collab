"""Local fixtures exercise material scope, content and fail-closed scan limits."""
import importlib.util
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / 'ac_materials.py'
if MODULE.exists():
    spec = importlib.util.spec_from_file_location('ac_materials', MODULE)
    materials = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(materials)
else:
    materials = None


class MaterialTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(materials, 'materials collection module is not implemented')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'core.autocrlf', 'false')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')

    def git(self, *args, stdin_bytes=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        return subprocess.run(['git', '-C', str(self.repo), *args], env=env, input=stdin_bytes,
                              check=True, capture_output=True).stdout.decode('utf-8', 'surrogateescape').strip()

    def write(self, name, text):
        p = self.repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode('utf-8'))
        return p

    def commit(self, message='fixture'):
        self.git('add', '.')
        self.git('commit', '-qm', message)
        return self.git('rev-parse', 'HEAD')

    def build(self, **kwargs):
        return materials.build_materials(str(self.repo), 'Review the changes', **kwargs)

    def test_unborn_staged_and_untracked_are_included(self):
        self.write('staged.txt', 'staged content\n')
        self.git('add', 'staged.txt')
        self.write('new.txt', 'new content\n')
        result = self.build()
        self.assertTrue(result['complete'])
        self.assertFalse(result['empty'])
        self.assertIn('+staged content', result['text'])
        self.assertIn('+new content', result['text'])
        self.assertEqual({f['path'] for f in result['manifest']['files']}, {'staged.txt', 'new.txt'})
        self.assertEqual(result['manifest']['baseline']['kind'], 'uncommitted')
        self.assertIsNone(result['manifest']['baseline']['head'])

    def test_head_base_and_explicit_ranges_have_distinct_semantics(self):
        self.write('a', 'one\n')
        a = self.commit()
        self.write('a', 'two\n')
        b = self.commit()
        self.write('a', 'three\n')
        self.assertIn('+three', self.build(diff_spec='HEAD')['text'])
        self.assertIn('+two', self.build(diff_spec=a)['text'])
        self.assertNotIn('+three', self.build(diff_spec=a)['text'])
        for spec in (a + '..' + b, a + '...' + b):
            with self.subTest(spec=spec):
                self.assertIn('+two', self.build(diff_spec=spec)['text'])
                self.assertNotIn('+three', self.build(diff_spec=spec)['text'])

    def test_three_dot_uses_merge_base_on_divergent_history(self):
        self.write('a', 'base\n')
        self.commit()
        branch = self.git('branch', '--show-current')
        self.git('checkout', '-qb', 'left')
        self.write('left', 'left\n')
        left = self.commit()
        self.git('checkout', '-q', branch)
        self.write('right', 'right\n')
        right = self.commit()
        self.assertIn('-left', self.build(diff_spec=left + '..' + right)['text'])
        triple = self.build(diff_spec=left + '...' + right)
        self.assertNotIn('left', triple['text'])
        self.assertIn('+right', triple['text'])

    def test_patch_prose_does_not_suppress_changes_and_empty_is_explicit(self):
        self.write('a', 'old\n')
        self.commit()
        clean = self.build()
        self.assertTrue(clean['empty'])
        self.assertIn('No changes', clean['text'])
        self.write('a', 'new\n')
        result = materials.build_materials(str(self.repo), 'Check whether fixes.patch is needed')
        self.assertIn('+new', result['text'])

    def test_explicit_file_allows_clean_repository_and_affects_fingerprint(self):
        self.write('notes', 'original\n')
        self.commit()
        first = self.build(explicit_files=('notes',))
        self.assertFalse(first['empty'])
        self.assertIn('original', first['text'])
        self.write('notes', 'modified\n')
        second = self.build(explicit_files=('notes',))
        self.assertNotEqual(first['fingerprint'], second['fingerprint'])
        with self.assertRaises(ValueError):
            self.build(explicit_files=('../outside',))

    def test_subdirectory_uses_actual_folder_relative_scope(self):
        self.write('sub/a', 'old\n')
        self.write('outside', 'private old\n')
        self.commit()
        self.write('sub/a', 'new\n')
        self.write('outside', 'private new\n')
        self.write('sub/new', 'scoped\n')
        result = materials.build_materials(str(self.repo / 'sub'), 'review')
        self.assertEqual({f['path'] for f in result['manifest']['files']}, {'a', 'new'})
        self.assertNotIn('private new', result['text'])
        self.assertNotIn('sub/a', result['text'])
        _, snap = materials.snapshot(str(self.repo / 'sub'))
        self.assertEqual(set(snap), {'a', 'new'})

    def test_binary_oversize_modes_and_symlink_are_declared(self):
        self.write('base', 'base\n')
        self.commit()
        (self.repo / 'binary').write_bytes(b'\x00binary\xff')
        self.write('huge', 'x' * 10000)
        executable = self.write('executable', 'echo hi\n')
        executable.chmod(0o755)
        outside = self.root / 'secret'
        outside.write_text('DO NOT DISCLOSE\n')
        (self.repo / 'link').symlink_to(outside)
        result = self.build(max_bytes=4096)
        by_path = {f['path']: f for f in result['manifest']['files']}
        self.assertEqual(by_path['executable']['new_mode'], '100644' if os.name == 'nt' else '100755')
        self.assertEqual(by_path['link']['new_mode'], '120000')
        self.assertFalse(by_path['binary']['included'])
        self.assertFalse(by_path['huge']['included'])
        self.assertIn('Binary', result['text'])
        self.assertNotIn('DO NOT DISCLOSE', result['text'])
        self.assertIn('120000', result['text'])
        self.assertFalse(result['complete'])
        self.assertLessEqual(len(result['text'].encode('utf-8')), 4096)

    @unittest.skipUnless(os.name == 'posix', 'byte filenames require POSIX')
    def test_non_utf8_and_newline_filenames_remain_distinct(self):
        # A valid name must work in the same directory before interpreting
        # EPERM as a host restriction specific to undecodable byte names.
        self.write('line\nname', 'content\n')
        for name in (b'bad-\xff', b'bad-\xfe'):
            try:
                stream = open(os.fsencode(self.repo) + b'/' + name, 'xb')
            except OSError as exc:
                if exc.errno == errno.EILSEQ:
                    self.skipTest('Filesystem refuses non-UTF-8 names; Git-object fixture covers these bytes')
                if sys.platform == 'darwin' and exc.errno == errno.EPERM:
                    try:
                        fd = os.open(os.fsencode(self.repo) + b'/probe-\x80',
                                     os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    except OSError as probe:
                        if probe.errno == errno.EPERM:
                            self.skipTest('macOS host denied two different non-UTF-8 names (EPERM); Git-object fixture retained')
                        raise
                    else:
                        os.close(fd)
                raise
            with stream:
                stream.write(b'content\n')
        result = self.build()
        actual = {os.fsencode(f['path']) for f in result['manifest']['files']}
        self.assertEqual(actual, {b'bad-\xff', b'bad-\xfe', b'line\nname'})
        json.dumps(result, ensure_ascii=True).encode('utf-8')
        result['text'].encode('utf-8')
        _, snap = materials.snapshot(str(self.repo))
        self.assertEqual({os.fsencode(p) for p in snap}, actual)

    def test_hostile_git_environment_cannot_redirect_or_inject_options(self):
        self.write('a', 'old\n')
        self.commit()
        self.write('a', 'new\n')
        hostile = {'GIT_DIR': str(self.root / 'missing'), 'GIT_WORK_TREE': str(self.root),
                   'GIT_INDEX_FILE': str(self.root / 'fake-index'), 'GIT_CONFIG_COUNT': '1',
                   'GIT_CONFIG_KEY_0': 'diff.external', 'GIT_CONFIG_VALUE_0': '/no/such/program',
                   'GIT_LITERAL_PATHSPECS': '0'}
        with patch.dict(os.environ, hostile):
            result = self.build()
            _, snap = materials.snapshot(str(self.repo))
        self.assertIn('+new', result['text'])
        self.assertEqual(set(snap), {'a'})
        self.assertFalse((self.root / 'fake-index').exists())

    def test_scan_limits_are_explicit_and_snapshot_fails_closed(self):
        for i in range(4):
            self.write(str(i), 'x\n')
        result = self.build(max_files=2)
        self.assertFalse(result['complete'])
        self.assertTrue(result['manifest']['omissions'])
        with self.assertRaisesRegex(ValueError, 'limit|incomplete'):
            materials.snapshot(str(self.repo), max_files=2)
        plain = self.root / 'plain'
        plain.mkdir()
        for i in range(4):
            (plain / str(i)).write_text('x')
        with self.assertRaisesRegex(ValueError, 'limit|incomplete'):
            materials.snapshot(str(plain), max_files=2)

    def test_content_fingerprint_ignores_touch_but_detects_same_size_content(self):
        p = self.write('a', '1111\n')
        first = self.build()
        old = p.stat()
        os.utime(p, ns=(old.st_atime_ns, old.st_mtime_ns + 1000000))
        touched = self.build()
        self.assertEqual(first['fingerprint'], touched['fingerprint'])
        p.write_text('2222\n')
        os.utime(p, ns=(old.st_atime_ns, old.st_mtime_ns))
        changed = self.build()
        self.assertNotEqual(first['fingerprint'], changed['fingerprint'])

    def test_untracked_does_not_spawn_per_file_git(self):
        calls = []
        def runner(*args, **kwargs):
            calls.append(args[0])
            return subprocess.run(*args, **kwargs)
        for i in range(50):
            self.write('new-%03d' % i, 'hello\n')
        result = self.build(runner=runner)
        self.assertEqual(len(result['manifest']['files']), 50)
        self.assertLess(len(calls), 12)
        self.assertTrue(result['complete'])

    def test_snapshot_detects_content_with_restored_stat_and_rename(self):
        p = self.write('a', 'one\n')
        self.commit()
        self.git('mv', 'a', 'b')
        _, first = materials.snapshot(str(self.repo))
        self.assertEqual(set(first), {'a', 'b'})
        p = self.repo / 'b'
        st = p.stat()
        p.write_text('two\n')
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        _, second = materials.snapshot(str(self.repo))
        self.assertNotEqual(first, second)

    def test_explicit_files_do_not_follow_parent_symlink(self):
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / 'secret').write_text('DO NOT DISCLOSE')
        (self.repo / 'escape').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.build(explicit_files=('escape/secret',))

    def test_no_diff_mode_and_non_git_explicit_materials(self):
        self.write('a', 'old\n')
        self.commit()
        self.write('a', 'new\n')
        self.write('notes', 'only explicit\n')
        result = self.build(diff_spec='none', explicit_files=('notes',))
        self.assertEqual({f['path'] for f in result['manifest']['files']}, {'notes'})
        self.assertNotIn('+new', result['text'])
        plain = self.root / 'plain'
        plain.mkdir()
        (plain / 'material').write_text('plain content')
        result = materials.build_materials(str(plain), 'ask', diff_spec='none', explicit_files=('material',))
        self.assertIn('plain content', result['text'])
        self.assertFalse(result['empty'])

    def test_git_object_non_utf8_names_are_preserved_on_all_filesystems(self):
        self.write('base', 'base\n')
        base = self.commit()
        # Keep this fixture independent of the test runner's stdin.
        blob = self.git('hash-object', '-w', '--stdin', stdin_bytes=b'fixture body\n')
        tree_input = b''.join(b'100644 blob ' + blob.encode() + b'\t' + name + b'\0'
                              for name in (b'bad-\xff', b'bad-\xfe', b'line\nname'))
        tree = subprocess.run(['git', '-C', str(self.repo), 'mktree', '-z'], input=tree_input,
                              capture_output=True, check=True).stdout.strip()
        target = self.git('commit-tree', tree.decode(), '-p', base, '-m', 'raw names')
        result = self.build(diff_spec=base + '..' + target)
        paths = {f['path'].encode('utf-8', 'surrogateescape') for f in result['manifest']['files']}
        self.assertEqual(result['text'].count('+fixture body'), 3)
        self.assertEqual(paths, {b'base', b'bad-\xff', b'bad-\xfe', b'line\nname'})
        result['text'].encode('utf-8')
        json.dumps(result, ensure_ascii=True).encode('utf-8')

    def test_tracked_executable_keeps_git_mode_after_worktree_edit(self):
        path = self.write('run.sh', '#!/bin/sh\necho old\n')
        path.chmod(0o755)
        self.git('config', 'core.filemode', 'false')
        self.git('add', '--chmod=+x', 'run.sh')
        self.git('commit', '-qm', 'tracked executable')
        path.write_bytes(b'#!/bin/sh\necho new\n')
        item, = self.build()['manifest']['files']
        self.assertEqual((item['old_mode'], item['new_mode']), ('100755', '100755'))

    def test_disappearance_during_material_read_is_not_a_clean_deletion(self):
        self.write('sample', 'read me')
        real_stat = os.stat
        calls = []

        def changing(path, *args, **kwargs):
            if Path(path).name == 'sample' and kwargs.get('follow_symlinks') is False:
                if calls:
                    raise FileNotFoundError('replaced during read')
                calls.append(path)
            return real_stat(path, *args, **kwargs)

        with patch.object(materials.os, 'stat', changing):
            with self.assertRaisesRegex(ValueError, 'Cannot safely read'):
                materials._read(str(self.repo), 'sample')

    def test_deleted_parent_directory_is_a_deleted_file(self):
        self.write('nested/a', 'old\n')
        self.commit()
        (self.repo / 'nested/a').unlink()
        (self.repo / 'nested').rmdir()
        result = self.build()
        self.assertIn('-old', result['text'])
        self.assertTrue(result['complete'])
        _, snap = materials.snapshot(str(self.repo))
        self.assertIn('nested/a', snap)

    def test_staged_and_unstaged_content_use_net_worktree_value(self):
        self.write('a', 'first\n')
        self.commit()
        self.write('a', 'staged\n')
        self.git('add', 'a')
        self.write('a', 'unstaged\n')
        result = self.build()
        self.assertIn('-first', result['text'])
        self.assertIn('+unstaged', result['text'])
        self.assertNotIn('+staged', result['text'])

    def test_small_byte_limit_never_silently_truncates_material(self):
        for i in range(10):
            self.write(str(i), 'a' * 100 + '\n')
        result = self.build(max_bytes=256)
        self.assertFalse(result['complete'])
        self.assertLessEqual(len(result['text'].encode()), 256)
        self.assertEqual(len(result['manifest']['files']), 10)
        self.assertTrue(any(f['reason'] for f in result['manifest']['files']))

    def test_invalid_encoding_content_is_not_lossily_decoded(self):
        (self.repo / 'latin').write_bytes(b'caf\xe9\n')
        result = self.build()
        self.assertFalse(result['complete'])
        self.assertIn('Non-UTF-8', result['text'])
        self.assertIsNotNone(result['manifest']['files'][0]['sha256'])

    def test_inline_patch_is_explicit_material_but_patch_filename_is_not(self):
        self.write('base', 'base\n')
        self.commit()
        result = materials.build_materials(str(self.repo), 'diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new\n')
        self.assertFalse(result['empty'])
        self.assertTrue(materials.build_materials(str(self.repo), 'look at proposal.patch')['empty'])
        self.assertTrue(materials.build_materials(str(self.repo), 'Example command:\ndiff --git a/x b/x\nPlease review')['empty'])

    def test_unmerged_files_are_explicitly_incomplete(self):
        self.write('a', 'base\n')
        self.commit()
        branch = self.git('branch', '--show-current')
        self.git('checkout', '-qb', 'other')
        self.write('a', 'other\n')
        self.commit()
        self.git('checkout', '-q', branch)
        self.write('a', 'main\n')
        self.commit()
        merged = subprocess.run(['git', '-C', str(self.repo), 'merge', 'other'], capture_output=True)
        self.assertNotEqual(merged.returncode, 0)
        result = self.build()
        self.assertFalse(result['complete'])
        self.assertTrue(any('unmerged' in item['reason'] for item in result['manifest']['omissions']))

    def test_benchmark_emits_measured_median_and_peak_memory(self):
        script = MODULE.parent / 'scripts' / 'benchmark_materials.py'
        self.assertTrue(script.exists(), 'reproducible benchmark is not implemented')
        measured = subprocess.run([os.sys.executable, str(script), '--files', '12', '--untracked', '4', '--repeats', '3'], capture_output=True, text=True)
        self.assertEqual(measured.returncode, 0, measured.stderr)
        report = json.loads(measured.stdout)
        self.assertEqual(report['repeats'], 3)
        self.assertEqual(set(report['scenarios']), {'non_git_snapshot', 'untracked_materials'})
        for scenario in report['scenarios'].values():
            for name in ('before', 'after'):
                self.assertGreater(scenario[name]['median_seconds'], 0)
                self.assertGreater(scenario[name]['peak_python_bytes'], 0)

    @unittest.skipIf(os.name == 'nt', 'Win32 forbids newlines in directory names')
    def test_git_root_with_trailing_newline_keeps_its_actual_scope(self):
        self.write('a', 'one\n')
        self.commit()
        renamed = self.root / 'repo\n'
        self.repo.rename(renamed)
        self.repo = renamed
        self.write('a', 'two\n')
        result = self.build()
        self.assertIn('+two', result['text'])
        self.assertEqual(result['scope']['folder'], os.path.realpath(self.repo))

    def test_submodule_materials_are_omitted_and_snapshot_fails_closed(self):
        child = self.repo / 'child'
        child.mkdir()
        subprocess.run(['git', '-C', str(child), 'init', '-q'], check=True)
        subprocess.run(['git', '-C', str(child), 'config', 'user.name', 'Fixture'], check=True)
        subprocess.run(['git', '-C', str(child), 'config', 'user.email', 'fixture@example.invalid'], check=True)
        (child / 'file').write_text('original\n')
        subprocess.run(['git', '-C', str(child), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(child), 'commit', '-qm', 'child'], check=True)
        self.commit()
        (child / 'file').write_text('dirty\n')
        result = self.build()
        self.assertFalse(result['complete'])
        self.assertEqual(result['manifest']['files'][0]['new_mode'], '160000')
        with self.assertRaisesRegex(ValueError, 'submodule|incomplete'):
            materials.snapshot(str(self.repo))

    def test_default_runner_stops_output_overflow_while_process_is_running(self):
        with self.assertRaisesRegex(ValueError, 'output limit'):
            materials._default_run([os.sys.executable, '-c',
                                    'import os,time; os.write(1,b"x"*2000000); time.sleep(2)'],
                                   output_limit=1024, timeout=0.5)

    def test_cancellation_is_checked_between_large_file_read_chunks(self):
        self.write('large', 'x' * (1024 * 1024))
        original_fdopen = os.fdopen
        class Cancelled(RuntimeError):
            pass
        for operation in ('build', 'snapshot'):
            with self.subTest(operation=operation):
                bytes_read = [0]
                @contextmanager
                def tracked_fdopen(*args, **kwargs):
                    with original_fdopen(*args, **kwargs) as source:
                        class Reader:
                            def read(self, size=-1):
                                value = source.read(size)
                                bytes_read[0] += len(value)
                                return value
                            def fileno(self):
                                return source.fileno()
                        yield Reader()
                def cancel_after_chunk():
                    if bytes_read[0] >= 65536:
                        raise Cancelled('fixture cancelled during file hashing')
                with patch.object(materials.os, 'fdopen', tracked_fdopen):
                    with self.assertRaisesRegex(Cancelled, 'during file hashing'):
                        if operation == 'build':
                            self.build(check=cancel_after_chunk)
                        else:
                            materials.snapshot(str(self.repo), check=cancel_after_chunk)
                self.assertEqual(bytes_read[0], 65536)

    def test_non_git_walk_checks_cancellation_between_entries(self):
        plain = self.root / 'plain'
        plain.mkdir()
        for index in range(20):
            (plain / str(index)).mkdir()
        visited = [0]
        original_scandir = os.scandir
        @contextmanager
        def counted_scandir(*args, **kwargs):
            with original_scandir(*args, **kwargs) as entries:
                def counted_entries():
                    for entry in entries:
                        visited[0] += 1
                        yield entry
                yield counted_entries()
        def cancel_walk():
            if visited[0] >= 2:
                raise RuntimeError('fixture cancelled during traversal')
        with patch.object(materials.os, 'scandir', counted_scandir):
            with self.assertRaisesRegex(RuntimeError, 'during traversal'):
                materials.snapshot(str(plain), check=cancel_walk)
        self.assertEqual(visited[0], 2)

    def test_total_deadline_expires_during_hashing_with_no_sleep(self):
        self.write('large', 'x' * (1024 * 1024))
        original_fdopen = os.fdopen
        for operation in ('build', 'snapshot'):
            with self.subTest(operation=operation):
                ticks = [100.0]
                @contextmanager
                def advancing_fdopen(*args, **kwargs):
                    with original_fdopen(*args, **kwargs) as source:
                        class Reader:
                            def read(self, size=-1):
                                value = source.read(size)
                                ticks[0] += 31.0
                                return value
                            def fileno(self):
                                return source.fileno()
                        yield Reader()
                with patch.object(materials.time, 'monotonic', lambda: ticks[0]), patch.object(materials.os, 'fdopen', advancing_fdopen):
                    with self.assertRaisesRegex(ValueError, 'time limit|deadline'):
                        if operation == 'build':
                            self.build()
                        else:
                            materials.snapshot(str(self.repo))

    def test_deadline_validation_and_custom_limit(self):
        for value in (0, -1, float('nan'), float('inf'), True, '30'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.build(max_seconds=value)
        self.write('a', 'one\n')
        seen = []
        def observe_runner(*args, **kwargs):
            seen.append(kwargs['timeout'])
            return subprocess.run(*args, **kwargs)
        result = self.build(max_seconds=5, runner=observe_runner)
        self.assertTrue(result['complete'])
        self.assertTrue(seen)
        self.assertTrue(all(0 < timeout <= 5 for timeout in seen))

    def test_invalid_ranges_and_missing_folders_are_errors(self):
        self.write('a', 'a')
        self.commit()
        for spec in ('--help', 'HEAD....HEAD', 'missing', 'HEAD..', '..HEAD'):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                self.build(diff_spec=spec)
        with self.assertRaises(ValueError):
            materials.snapshot(str(self.root / 'missing'))


if __name__ == '__main__':
    unittest.main()
