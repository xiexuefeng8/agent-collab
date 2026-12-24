"""Offline regressions for exact batch material transport and bounded Git reads."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_materials import materials


class FrozenMaterialTests(unittest.TestCase):
    task = 'Review the frozen changes'

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.source = root / 'source'
        self.destination = root / 'destination'
        self.source.mkdir()
        self.destination.mkdir()

    def freeze(self, *names):
        self.assertTrue(hasattr(materials, 'encode_material_bundle'), 'Material bundle encoder is missing')
        original = materials.build_materials(self.source, self.task, 'none', explicit_files=names)
        bundle = self.destination / 'bundle.json'
        bundle.write_text(materials.encode_material_bundle(original), encoding='utf-8')
        return original, bundle

    def test_bundle_preserves_exact_rendered_text_and_original_omissions(self):
        (self.source / 'notes.txt').write_bytes(b'Visible review text\n')
        (self.source / 'binary.bin').write_bytes(b'\0opaque')
        original, bundle = self.freeze('notes.txt', 'binary.bin')

        loaded = materials.load_material_bundle(self.destination, self.task, bundle.name)

        self.assertEqual(loaded, original)
        self.assertEqual(loaded['scope']['folder'], str(self.source.resolve()))
        self.assertIn('\n+Visible review text\n', loaded['text'])
        self.assertNotIn('\n+diff --git ', loaded['text'])
        self.assertFalse(loaded['complete'])
        self.assertEqual(loaded['manifest']['omissions'], [{'path': 'binary.bin', 'reason': 'binary content'}])

    def test_near_limit_text_survives_json_overhead(self):
        size = 8 * 1024 * 1024 - 512
        (self.source / 'notes.txt').write_bytes(b'\\' * (size - 1) + b'\n')
        original, bundle = self.freeze('notes.txt')

        self.assertTrue(original['complete'])
        self.assertGreater(bundle.stat().st_size, 8 * 1024 * 1024)
        loaded = materials.load_material_bundle(self.destination, self.task, bundle.name)
        self.assertEqual(loaded['text'], original['text'])
        with self.assertRaisesRegex(ValueError, 'byte (budget|limit)'):
            materials.load_material_bundle(self.destination, self.task, bundle.name, max_bytes=size)

    def test_bundle_file_limit_counts_material_entries(self):
        for name in ('first', 'second'):
            (self.source / name).write_bytes(b'review\n')
        _, bundle = self.freeze('first', 'second')

        with self.assertRaisesRegex(ValueError, 'file limit'):
            materials.load_material_bundle(self.destination, self.task, bundle.name, max_files=1)

    def test_bundle_rejects_changed_text_or_manifest(self):
        (self.source / 'notes').write_bytes(b'original material\n')
        _, bundle = self.freeze('notes')
        original = bundle.read_text(encoding='utf-8')
        for before, after in (('original material', 'changed material'),
                              ('explicit files only', 'changed source coverage')):
            with self.subTest(before=before):
                self.assertIn(before, original)
                bundle.write_text(original.replace(before, after, 1), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'integrity'):
                    materials.load_material_bundle(self.destination, self.task, bundle.name)

    def test_bundle_rejects_inconsistent_metadata_even_with_updated_digest(self):
        (self.source / 'binary').write_bytes(b'\0opaque')
        _, bundle = self.freeze('binary')
        envelope = json.loads(bundle.read_text(encoding='utf-8'))
        envelope['materials']['complete'] = True
        del envelope['sha256']
        canonical = json.dumps(envelope, ensure_ascii=True, sort_keys=True, separators=(',', ':'))
        envelope['sha256'] = hashlib.sha256(canonical.encode('ascii')).hexdigest()
        bundle.write_text(json.dumps(envelope), encoding='utf-8')

        with self.assertRaisesRegex(ValueError, 'completeness'):
            materials.load_material_bundle(self.destination, self.task, bundle.name)

    def test_bundle_is_bound_to_exact_task(self):
        (self.source / 'notes').write_bytes(b'original material\n')
        _, bundle = self.freeze('notes')

        with self.assertRaisesRegex(ValueError, 'task'):
            materials.load_material_bundle(self.destination, self.task + '\n', bundle.name)

    @unittest.skipUnless(os.name == 'posix', 'POSIX link fixtures')
    def test_bundle_refuses_linked_paths_and_outside_names(self):
        (self.source / 'notes').write_bytes(b'original material\n')
        _, bundle = self.freeze('notes')
        outside = self.source / 'bundle.json'
        outside.write_bytes(bundle.read_bytes())
        (self.destination / 'file-link').symlink_to(bundle)
        (self.destination / 'directory-link').symlink_to(self.source, target_is_directory=True)
        os.link(outside, self.destination / 'hard-link')
        for path in ('file-link', 'directory-link/bundle.json', 'hard-link', '../source/bundle.json', outside):
            with self.subTest(path=path), self.assertRaises(ValueError):
                materials.load_material_bundle(self.destination, self.task, path)

    def test_bundle_rejects_oversized_storage_before_parsing(self):
        self.assertTrue(hasattr(materials, 'MATERIAL_BUNDLE_MAX_BYTES'), 'Material bundle storage cap is missing')
        bundle = self.destination / 'bundle.json'
        with bundle.open('wb') as stream:
            stream.truncate(materials.MATERIAL_BUNDLE_MAX_BYTES + 1)

        with self.assertRaisesRegex(ValueError, 'byte limit'):
            materials.load_material_bundle(self.destination, self.task, bundle.name)


class GitBlobBudgetTests(unittest.TestCase):
    def test_near_limit_old_and_new_blobs_fit_with_one_file_scan_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'binary.bin'
            size = 8 * 1024 * 1024 - 64
            old = b'\0' + b'a' * (size - 1)
            new = b'\0' + b'b' * (size - 1)

            def git(*args):
                return subprocess.run(['git', '-C', directory, *args], check=True, capture_output=True).stdout.strip().decode('ascii')

            git('init', '-q')
            git('config', 'user.name', 'Fixture')
            git('config', 'user.email', 'fixture@example.invalid')
            path.write_bytes(old)
            git('add', 'binary.bin')
            git('commit', '-qm', 'before')
            before = git('rev-parse', 'HEAD')
            path.write_bytes(new)
            git('add', 'binary.bin')
            git('commit', '-qm', 'after')

            result = materials.build_materials(root, 'Review binary change', before + '..HEAD', max_files=1)

            self.assertFalse(result['complete'])
            self.assertIn('Binary content omitted', result['text'])
            entry = result['manifest']['files'][0]
            self.assertEqual((entry['old_size'], entry['size']), (size, size))
            self.assertEqual(entry['old_sha256'], hashlib.sha256(old).hexdigest())
            self.assertEqual(entry['sha256'], hashlib.sha256(new).hexdigest())
