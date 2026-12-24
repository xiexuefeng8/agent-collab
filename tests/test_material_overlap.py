"""Overlapping --diff and --material must preserve the selected history."""
import hashlib
import json
import subprocess

from test_materials import materials
from test_reliability import LocalCase


class MaterialOverlapTests(LocalCase):
    task = 'review the committed change'
    spec = 'HEAD~1..HEAD'

    def setUp(self):
        super().setUp()
        self.path = self.folder.resolve() / 'app.py'

        def git(*args):
            subprocess.run(['git', '-C', str(self.folder), *args], check=True, capture_output=True)

        git('init', '-q')
        git('config', 'user.name', 'Fixture')
        git('config', 'user.email', 'fixture@example.invalid')
        git('config', 'core.autocrlf', 'false')
        for version in ('base', 'committed'):
            self.path.write_bytes((version + '\n').encode())
            git('add', 'app.py')
            git('commit', '-qm', version)
        self.path.write_bytes(b'local draft\n')

    def build(self, **options):
        return materials.build_materials(self.folder, self.task, self.spec, [self.path], **options)

    def roundtrip(self, result):
        bundle = self.base / 'bundle.json'
        bundle.write_text(materials.encode_material_bundle(result), encoding='ascii')
        self.assertEqual(materials.load_material_bundle(self.base, self.task, bundle.name), result)

    def test_patch_survives_distinct_context_and_duplicate_arguments(self):
        original = materials.build_materials(self.folder, self.task, self.spec)
        result = self.build(max_files=1)
        self.assertTrue(result['complete'])
        self.assertTrue(result['text'].startswith(original['text']))
        self.assertIn('-base\n+committed\n', result['text'])
        self.assertIn('Working-tree context', result['text'])
        self.assertIn('local draft', result['text'])
        self.assertEqual(len(result['manifest']['files']), 1)
        entry = dict(result['manifest']['files'][0])
        context = entry.pop('working_tree_context')
        self.assertEqual(entry, original['manifest']['files'][0])
        self.assertEqual(context['sha256'], hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertTrue(context['included'])
        repeated = materials.build_materials(self.folder, self.task, self.spec,
                                             [self.path, 'app.py', self.path], max_files=1)
        self.assertEqual(repeated['text'], result['text'])
        self.assertEqual(repeated['fingerprint'], result['fingerprint'])
        self.path.write_bytes(b'another draft\n')
        updated = self.build(max_files=1)
        self.assertNotEqual(updated['fingerprint'], result['fingerprint'])
        self.assertIn('-base\n+committed\n', updated['text'])
        self.roundtrip(result)

    def test_binary_and_over_budget_context_do_not_displace_patch(self):
        for content in (b'\0binary', b'x' * 450, b'y' * 513):
            with self.subTest(size=len(content)):
                self.path.write_bytes(content)
                result = self.build(max_bytes=512)
                self.assertLessEqual(len(result['text'].encode()), 512)
                self.assertIn('-base\n+committed\n', result['text'])
                self.assertFalse(result['complete'])
                entry = result['manifest']['files'][0]
                self.assertTrue(entry['included'])
                context = entry['working_tree_context']
                self.assertFalse(context['included'])
                self.assertEqual(context['sha256'], hashlib.sha256(content).hexdigest())
                self.assertEqual(result['manifest']['omissions'], [
                    {'path': 'app.py', 'source': 'working-tree-context', 'reason': context['reason']}])
                self.roundtrip(result)

    def test_uncommitted_patch_and_context_keep_both_provenances(self):
        result = materials.build_materials(self.folder, self.task, 'HEAD', [self.path])
        self.assertIn('-committed\n+local draft\n', result['text'])
        self.assertIn('Working-tree context', result['text'])
        entry = result['manifest']['files'][0]
        self.assertEqual(entry['working_tree_context']['sha256'], entry['sha256'])
        self.roundtrip(result)

    def test_invalid_context_flag_rejected_even_with_updated_digests(self):
        result = self.build()
        entry = result['manifest']['files'][0]
        self.assertIn('working_tree_context', entry)
        entry['working_tree_context']['included'] = False
        result['fingerprint'] = materials._digest(materials._json(result['manifest']).encode('ascii'))
        with self.assertRaisesRegex(ValueError, 'context'):
            self.roundtrip(result)

    def test_preview_single_and_batch_all_receive_same_patch_and_context(self):
        for name in ('first', 'second'):
            self.add_fake(name, body='import json,sys; print(json.dumps({"result":sys.stdin.read()}))')
        args = ('review', str(self.folder), self.task, '--diff', self.spec, '--material', str(self.path),
                '--material', str(self.path), '--json')
        preview = self.cli('preview', *args, '--to', 'first')
        self.assertEqual(preview.returncode, 0, preview.stderr)
        descriptor = json.loads(preview.stdout)
        single = self.cli('run', *args, '--to', 'first', '--expect', descriptor['fingerprint'])
        self.assertEqual(single.returncode, 0, single.stderr)
        batch = self.cli('batch', *args, '--to', 'first,second')
        self.assertEqual(batch.returncode, 0, batch.stderr)
        children = json.loads(batch.stdout)['children']
        self.assertEqual(len(children), 2)
        for record in [json.loads(single.stdout)] + children:
            prompt = record['result']['answer']
            self.assertIn('-base\n+committed\n', prompt)
            self.assertIn('Working-tree context', prompt)
            self.assertEqual(prompt.count('local draft'), 1)
            self.assertEqual(record.get('evidence', record)['material_manifest'], descriptor['materials'])
