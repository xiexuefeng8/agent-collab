"""Shared preflight contracts; no real assistant calls."""
import json
from pathlib import Path
from test_reliability import LocalCase


class PreflightTests(LocalCase):
    def test_preview_never_launches_or_reads_private_environment(self):
        self.add_fake('one', body='raise RuntimeError("must not launch")')
        self.config['members']['one']['env_file'] = str(self.base/'missing-private.env')
        self.write_config()
        p = self.cli('preview', 'ask', str(self.folder), 'review', '--to', 'one', '--json')
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(data['member'], 'one')
        self.assertEqual(data['schema_version'], 1)
        self.assertFalse((self.base/'runs').exists())
        self.assertIn('fingerprint', data)
        self.assertIn('materials', data)

    def test_explicit_task_file_and_preview_execution_match(self):
        self.add_fake('one')
        task = self.base/'task.txt'; task.write_text('review this', encoding='utf-8')
        args = ('ask', str(self.folder), '--task-file', str(task), '--to', 'one', '--json')
        preview = self.cli('preview', *args)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        desc = json.loads(preview.stdout)
        run = self.cli('run', *args, '--expect', desc['fingerprint'])
        self.assertEqual(run.returncode, 0, run.stderr)
        record = json.loads(run.stdout)
        self.assertEqual(record['descriptor']['fingerprint'], desc['fingerprint'])
        self.assertEqual(record['input_reference'], str(task.resolve()))

    def test_stale_preview_rejected_before_model(self):
        self.add_fake('one', body='from pathlib import Path;Path("launched").write_text("yes")')
        args = ('ask', str(self.folder), 'review', '--to', 'one', '--json')
        preview = self.cli('preview', *args)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        (self.folder/'new.txt').write_text('changed')
        p = self.cli('run', *args, '--expect', json.loads(preview.stdout)['fingerprint'])
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse((self.folder/'launched').exists())

    def test_unknown_missing_duplicate_and_conflicting_arguments(self):
        self.add_fake('one')
        cases = [('--wat',), ('--to',), ('--to','one','--to','one'),
                 ('--json','--json'), ('--task-file',str(self.base/'missing')),
                 ('--strict-read-only','--allow-dirty')]
        for tail in cases:
            with self.subTest(tail=tail):
                p=self.cli('run','ask',str(self.folder),'review',*tail)
                self.assertEqual(p.returncode,1,p.stderr)
        self.assertFalse((self.base/'runs').exists())

    def test_invalid_explicit_file_is_not_a_literal_task(self):
        self.add_fake('one')
        task=self.base/'bad.txt'; task.write_bytes(b'\xff\xfe')
        for path in (task, self.base/'missing.txt'):
            p=self.cli('run','ask',str(self.folder),'--task-file',str(path),'--to','one')
            self.assertEqual(p.returncode,1,p.stderr)
        self.assertFalse((self.base/'runs').exists())

    def test_literal_task_that_looks_like_path_is_allowed(self):
        self.add_fake('one')
        p=self.cli('run','ask',str(self.folder),'explain missing.patch','--to','one','--dry-run','--json')
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertFalse((self.base/'runs').exists())

    def test_strict_write_scene_rejected(self):
        self.add_fake('one')
        p=self.cli('preview','work',str(self.folder),'change','--to','one','--strict-read-only')
        self.assertEqual(p.returncode,1,p.stderr)
