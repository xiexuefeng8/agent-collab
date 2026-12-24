"""The same frozen code must survive independent copies and versioned review rounds."""
import os
import subprocess
from unittest.mock import patch

from test_reliability import LocalCase, cast
import ac_batch
import ac_case_source as source
import ac_materials as mat


class CaseSourceTests(LocalCase):
    def setUp(self):
        super().setUp()
        self.folder = self.folder.resolve()
        self.git('init', '-q')
        self.git('config', 'user.name', 'Review')
        self.git('config', 'user.email', 'review@example.invalid')
        self.git('config', 'core.autocrlf', 'false')
        self.file = self.folder / 'app.py'
        self.file.write_bytes(b'original\n')
        self.first = self.commit()

    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        return subprocess.run(['git', '-C', str(self.folder), *args], check=True, capture_output=True,
                              env=env).stdout.decode().strip()

    def commit(self):
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        return self.git('rev-parse', 'HEAD')

    def capture(self, name='frozen', diff='HEAD', previous=None, materials=(), folder=None, **kwargs):
        return source.capture(cast, folder or self.folder, diff, materials, self.base/name,
                              previous=previous, task='review', **kwargs)

    def matches(self, result):
        record = dict(result, max_scan_files=source.MAX_FILES,
                      limits={'max_snapshot_bytes': source.MAX_TREE, 'prepare_timeout': 30})
        return source.live_matches(cast, self.folder, record)

    def roundtrip(self, bundle, task='review'):
        payload = self.base / 'materials.json'
        payload.write_text(mat.encode_material_bundle(bundle), encoding='ascii')
        self.assertEqual(mat.load_material_bundle(self.base, task, payload.name), bundle)

    def test_source_and_material_digests_exclude_mtime_and_copy_location(self):
        self.file.write_bytes(b'initial change\n')
        first = self.capture('one')
        os.utime(self.file, (1000, 1000))
        second = self.capture('two', previous=self.base/'one')
        self.assertEqual(first['source_digest'], second['source_digest'])
        self.assertEqual(second['previous_source_digest'], first['source_digest'])
        self.assertEqual(first['material_digest'], second['material_digest'])
        self.assertEqual(second['changes'], [])
        self.assertIn('.git', [item['path'] for item in first['exclusions']])
        self.assertFalse(first['omissions'])
        ac_batch._tree(self.base/'one', self.base/'copy')
        self.assertEqual(first['source_digest'], source.source_digest(cast, self.base/'copy'))
        (self.base/'copy'/'app.py').write_bytes(b'other')
        self.assertNotEqual(first['source_digest'], source.source_digest(cast, self.base/'copy'))

    def test_uncommitted_repair_compares_snapshots_and_augments_child_task(self):
        self.file.write_bytes(b'intermediate\n')
        (self.folder/'removed').write_bytes(b'remove me')
        self.capture('one')
        self.file.write_bytes(b'fixed\n')
        (self.folder/'removed').unlink()
        (self.folder/'new').write_bytes(b'new')
        second = self.capture('two', previous=self.base/'one')
        self.assertEqual([(item['path'], item['kind']) for item in second['changes']],
                         [('app.py', 'modified'), ('new', 'added'), ('removed', 'deleted')])
        patch_text, selected = second['bundle']['text'].split('# Selected review context')
        self.assertIn('-intermediate\n+fixed\n', patch_text)
        self.assertIn('-original\n+fixed\n', selected)
        self.assertEqual((self.base/'one'/'app.py').read_bytes(), b'intermediate\n')
        self.roundtrip(second['bundle'])
        revised = source.bind_task(second['bundle'], 'review with verified issues')
        self.roundtrip(revised, 'review with verified issues')
        self.assertNotEqual(second['bundle']['fingerprint'], revised['fingerprint'])
        self.roundtrip(second['bundle'])

    def test_clean_worktree_after_fix_commit_still_has_repair_patch(self):
        self.file.write_bytes(b'intermediate\n')
        self.capture('before')
        self.file.write_bytes(b'fixed\n')
        self.commit()
        fixed = self.capture('after', previous=self.base/'before')
        self.assertFalse(fixed['bundle']['empty'])
        self.assertEqual(fixed['bundle']['manifest']['files'][0]['status'], 'repair-only')
        self.assertIn('-intermediate\n+fixed\n', fixed['bundle']['text'])
        self.roundtrip(fixed['bundle'])

    def test_committed_ranges_reconstruct_the_target_without_draft_files(self):
        self.file.write_bytes(b'committed\n')
        (self.folder/'nested').mkdir()
        repeat = self.folder/'nested'/'repeat'
        repeat.write_bytes(b'committed\n')
        # Match Git's regular file mode even under a restrictive process umask.
        if os.name == 'posix':
            for path in (self.file, repeat):
                path.chmod(0o644)
        second = self.commit()
        self.file.write_bytes(b'working\n')
        added = self.folder/'draft'
        added.write_bytes(b'draft only')
        for n, spec in enumerate((self.first, self.first+'..'+second, self.first+'...'+second)):
            with self.subTest(spec=spec):
                d = self.base / str(n)
                result = self.capture(str(n), diff=spec, materials=[self.file, added])
                self.assertEqual(result['baseline']['to'], second)
                self.assertEqual((d/'app.py').read_bytes(), b'committed\n')
                self.assertEqual((d/'nested'/'repeat').read_bytes(), b'committed\n')
                self.assertFalse((d/'draft').exists())
                self.assertFalse((d/'.git').exists())
                self.assertIn('Working-tree context', result['bundle']['text'])
                self.assertIn('draft only', result['bundle']['text'])
                self.assertIn('-original\n+committed', result['bundle']['text'])
                self.assertEqual(result['source_digest'], source.source_digest(cast, d))
                self.roundtrip(result['bundle'])
        self.assertEqual(self.file.read_bytes(), b'working\n')
        self.assertFalse(self.matches(result))
        added.unlink()
        self.file.write_bytes(b'committed\n')
        self.assertEqual(source.source_digest(cast, self.folder), result['source_digest'])
        self.assertTrue(self.matches(result))

    def test_subdirectory_at_historical_endpoint_excludes_current_and_siblings(self):
        sub = self.folder/'nested'
        sub.mkdir()
        path = sub/'data'
        path.write_bytes(b'old')
        second = self.commit()
        path.write_bytes(b'new')
        self.commit()
        result = self.capture('target', diff=self.first+'..'+second, folder=sub)
        self.assertEqual([f.name for f in (self.base/'target').iterdir()], ['data'])
        self.assertEqual((self.base/'target'/'data').read_bytes(), b'old')
        self.assertFalse(result['omissions'])
        self.assertEqual(result['bundle']['manifest']['files'][0]['path'], 'data')

    def test_binary_repair_is_never_reported_as_complete(self):
        self.file.write_bytes(b'bad\0binary')
        self.capture('one')
        self.file.write_bytes(b'fixed\n')
        result = self.capture('two', previous=self.base/'one')
        self.assertFalse(result['bundle']['complete'])
        self.assertIn('repair patch: binary', result['omissions'][0]['reason'])
        self.roundtrip(result['bundle'])

    def test_explicit_material_without_git_is_supported(self):
        folder = self.base/'plain'
        folder.mkdir()
        path = folder/'name.txt'
        path.write_bytes(b'context')
        result = self.capture(folder=folder, diff='none', materials=[path.resolve()])
        self.assertIn('context', result['bundle']['text'])
        self.roundtrip(result['bundle'])

    def test_trees_and_git_blobs_respect_limits_and_never_merge_into_existing_paths(self):
        self.file.write_bytes(b'b' * 512)
        target = self.commit()
        for name, diff in (('one', 'HEAD'), ('two', self.first+'..'+target)):
            with self.assertRaisesRegex(ValueError, 'byte limit'):
                self.capture(name, diff=diff, max_bytes=256)
        with self.assertRaisesRegex(ValueError, 'overlap'):
            self.capture('project/child')
        (self.base/'occupied').mkdir()
        with self.assertRaises(FileExistsError):
            self.capture('occupied')
        self.assertEqual(self.file.read_bytes(), b'b' * 512)

    def test_material_changes_between_scans_fail_closed(self):
        self.file.write_bytes(b'old')
        original = mat.build_materials
        def collect(*args, **kwargs):
            result = original(*args, **kwargs)
            self.file.write_bytes(b'drift')
            return result
        with patch.object(mat, 'build_materials', side_effect=collect):
            with self.assertRaisesRegex(ValueError, 'changed during capture'):
                self.capture()

    def test_symlinks_are_not_read_or_silently_accepted_in_a_historical_tree(self):
        outside = self.base/'outside'
        outside.write_bytes(b'outside contents')
        try:
            before = self.capture('before')
            (self.folder/'link').symlink_to(outside)
        except OSError:
            self.skipTest('Host cannot create symbolic links')
        current = self.capture('current')
        self.assertFalse(self.matches(before))
        self.assertTrue(self.matches(current))
        self.assertFalse((self.base/'current'/'link').exists())
        self.assertIn('link', [item['path'] for item in current['omissions']])
        self.assertNotIn('outside contents', current['bundle']['text'])
        with self.assertRaisesRegex(ValueError, 'links or special'):
            source.source_digest(cast, self.folder)
        target = self.commit()
        with self.assertRaisesRegex(ValueError, 'Cannot reconstruct'):
            self.capture('historical', diff=self.first+'..'+target)

    def test_pure_mode_change_is_identified_and_rendered_separately(self):
        if os.name != 'posix':
            self.skipTest('Requires POSIX executable permissions')
        self.file.chmod(0o644)
        self.capture('one')
        self.file.chmod(0o755)
        result = self.capture('two', previous=self.base/'one')
        self.assertEqual(result['changes'][0]['kind'], 'mode')
        self.assertTrue(self.matches(result))
        self.file.chmod(0o644)
        self.assertFalse(self.matches(result))
        self.assertIn('old mode 100644\nnew mode 100755', result['bundle']['text'])
        self.roundtrip(result['bundle'])

    def test_equal_content_different_commits_alone_cannot_prove_repair(self):
        self.file.write_bytes(b'target\n')
        second = self.commit()
        self.git('commit', '--allow-empty', '-qm', 'metadata change')
        first = self.capture('one', diff=self.first+'..'+second)
        result = self.capture('two', diff=self.first+'..HEAD', previous=self.base/'one')
        self.assertEqual(result['changes'], [])
        self.assertEqual(result['source_digest'], first['source_digest'])
        self.assertNotEqual(result['material_digest'], first['material_digest'])

    def test_normalization_conflicts_are_rejected_without_platform_dependent_files(self):
        rows = [{'path': 'a/é'}, {'path': 'a/e\u0301'}]
        with self.assertRaisesRegex(ValueError, 'normalized'):
            source._identity({'files': rows})

    def test_live_source_compares_exclusions_and_keeps_material_omissions_separate(self):
        self.file.write_bytes(b'binary\0')
        result = self.capture('one')
        self.assertTrue(result['omissions'])
        self.assertTrue(self.matches(result))
        (self.folder/'.cache').mkdir()
        self.assertFalse(self.matches(result))
        self.assertTrue(self.matches(self.capture('two')))
        self.file.write_bytes(b'changed\0')
        self.assertFalse(self.matches(result))
