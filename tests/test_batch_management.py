"""Offline regression tests for finding and monitoring batches."""
import json
import os
import queue
import subprocess
import sys
import threading
import uuid
from unittest.mock import patch

from test_reliability import LocalCase, ROOT


class BatchManagementTests(LocalCase):
    def test_batch_id_arrives_before_completion_and_list_works_during_run(self):
        # Block the mock until we have the ID. No scanning the record directory.
        self.add_fake('one', body='''import json, pathlib, time
gate = pathlib.Path(__file__).with_suffix('.go')
deadline = time.monotonic() + 8
while not gate.exists() and time.monotonic() < deadline:
    time.sleep(.03)
print(json.dumps({'result': 'mock reply'}))
''')
        command = [sys.executable, str(ROOT / 'agent-collab'), 'batch', 'ask',
                   str(self.folder), 'original task', '--to', 'one', '--json']
        lines = queue.Queue()
        with subprocess.Popen(command, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, encoding='utf-8') as proc:
            reader = threading.Thread(target=lambda: lines.put(proc.stderr.readline()), daemon=True)
            reader.start()
            try:
                try:
                    first = lines.get(timeout=4)
                except queue.Empty:
                    self.fail('Batch ID not printed during execution')
                self.assertRegex(first, r'批次 ID：[0-9a-f]{32}')
                bid = first.strip().split('：')[-1]
                self.assertIsNone(proc.poll())
                status = self.cli('batch', 'status', bid)
                self.assertEqual(status.returncode, 0, status.stderr)
                self.assertIn(json.loads(status.stdout)['status'], ('preparing', 'running'))
                listing = self.cli('batch', 'list', '--json')
                self.assertEqual(listing.returncode, 0, listing.stderr)
                self.assertEqual(json.loads(listing.stdout)[0]['id'], bid)
                self.assertNotIn('original task', listing.stdout)
            finally:
                (self.base / 'one.go').touch()
                reader.join(timeout=3)
                stdout, stderr = proc.communicate(timeout=12)
        self.assertEqual(proc.returncode, 0, stderr)
        record = json.loads(stdout)
        self.assertEqual(record['id'], bid)
        self.assertEqual(record['status'], 'succeeded')
        summary = self.cli('batch', 'list')
        self.assertIn(bid, summary.stdout)
        self.assertIn('succeeded', summary.stdout)
        self.assertIn('one', summary.stdout)
        self.assertNotIn('mock reply', summary.stdout)
        self.assertNotIn('original task', summary.stdout)

    def test_list_empty_and_invalid_options_have_no_side_effects(self):
        p = self.cli('batch', 'list', '--json')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), [])
        for tail in (('--json', '--json'), ('--to', 'one'), ('--unknown',)):
            self.assertEqual(self.cli('batch', 'list', *tail).returncode, 1)
        self.assertFalse((self.base / 'batches').exists())
        self.assertFalse((self.base / 'runs').exists())

    def test_list_orders_active_then_recent_and_tolerates_removal_and_bad_records(self):
        directory = self.base / 'batches'
        directory.mkdir()
        expected = []
        for status, start, pid in [('running', 4, os.getpid()), ('running', 3, os.getpid()),
                                   ('failed', 9, None), ('running', 7, None)]:
            bid = uuid.uuid4().hex
            expected.append(bid)
            folder = directory / bid
            folder.mkdir()
            raw = dict(schema_version=1, id=bid, status=status, started_at=start,
                       scene='ask', owner_pid=pid, original_task='original task',
                       children=[{'member':'demo', 'status':status, 'run_id':None,
                                  'result':{'answer':'mock reply'}}])
            (folder / 'record.json').write_text(json.dumps(raw))
        (directory / uuid.uuid4().hex).mkdir()  # Before first save or after removal.
        bad = directory / uuid.uuid4().hex
        bad.mkdir()
        (bad / 'record.json').write_text('{')
        detached = directory / ('.pruning-' + uuid.uuid4().hex + '-' + uuid.uuid4().hex)
        detached.mkdir()
        p = self.cli('batch', 'list', '--json')
        self.assertEqual(p.returncode, 0, p.stderr)
        items = json.loads(p.stdout)
        self.assertEqual([x['id'] for x in items], expected)
        self.assertEqual(items[-1]['status'], 'interrupted')
        self.assertEqual(items[-1]['children'][0]['status'], 'interrupted')
        for secret in ('original task', 'mock reply', 'owner_pid'):
            self.assertNotIn(secret, p.stdout)
        self.assertIn(bad.name, p.stderr)

    def test_read_retries_one_atomic_heartbeat_replacement(self):
        import ac_batch

        bid = uuid.uuid4().hex
        folder = self.base / 'batches' / bid
        folder.mkdir(parents=True)
        record, updated = folder / 'record.json', folder / 'next'
        old = dict(schema_version=1, id=bid, status='preparing', children=[], owner_pid=os.getpid())
        record.write_text(json.dumps(old))
        updated.write_text(json.dumps(dict(old, status='running')))
        original_open = os.open

        def replace_on_open(path, *args, **kwargs):
            if path == str(record) and updated.exists():
                os.replace(updated, record)
            return original_open(path, *args, **kwargs)

        with patch.object(ac_batch.os, 'open', side_effect=replace_on_open):
            self.assertEqual(ac_batch._read(self.base, bid)['status'], 'running')

    def test_material_omission_and_child_failure_visible_without_changing_json(self):
        self.add_fake('good')
        self.add_fake('bad', body='import sys,json; print(json.dumps({"result":"partial"})); sys.exit(7)')
        binary = self.folder / 'data.bin'
        binary.write_bytes(b'\0\x01')
        p = self.cli('batch', 'review', str(self.folder), 'review', '--material', str(binary),
                     '--to', 'good,bad', '--json')
        self.assertEqual(p.returncode, 2, p.stderr)
        result = json.loads(p.stdout)
        self.assertEqual(result['status'], 'partial_failure')
        self.assertIn('材料遗漏', p.stderr)
        self.assertIn('bad=failed', p.stderr)
        self.assertNotIn('partial\n', p.stderr)
        for action in ('status', 'result'):
            q = self.cli('batch', action, result['id'])
            self.assertEqual(q.returncode, 0, q.stderr)
            self.assertEqual(json.loads(q.stdout), result)
            self.assertIn('材料遗漏', q.stderr)
            self.assertIn('bad=failed', q.stderr)
        listing = json.loads(self.cli('batch', 'list', '--json').stdout)
        self.assertEqual(listing[0]['material_omissions'], 1)
        self.assertEqual(listing[0]['children'][1]['run_id'], result['children'][1]['run_id'])
