"""Case-to-batch boundary tests. The child stand-in never calls a provider."""
import hashlib
import json
import os
import sys
from types import SimpleNamespace
import uuid
from unittest.mock import patch

from test_reliability import LocalCase, cast

import ac_batch as batch
import ac_case_source as source
import ac_materials


CHILD = """import json, os, sys
from pathlib import Path
intent = json.loads(os.environ['AGENT_COLLAB_DISPATCH'])
folder = Path(sys.argv[3])
member = sys.argv[sys.argv.index('--to')+1]
assert str(folder) == intent['folder'] and member == intent['member']
rid = intent['run_id']
record = Path(os.environ['AGENT_CAST_CONFIG']).parent/'runs'/rid
record.mkdir(parents=True)
status = 'failed' if member == 'bad' else 'succeeded'
answer = dict(intent, text=(folder/'review.txt').read_text())
data = dict(schema_version=1, id=rid, folder=str(folder), status=status, identity=dict(member=member),
            result=dict(answer=json.dumps(answer)))
(record/'record.json').write_text(json.dumps(data))
# Deliberately do not announce a run id on stderr.
sys.exit(int(status == 'failed'))
"""


class CaseBatchTests(LocalCase):
    def setUp(self):
        super().setUp()
        self.enter(patch.dict(os.environ, self.env, clear=True))
        self.say = self.enter(patch.object(cast, 'say'))
        self.output = self.enter(patch.object(cast, 'print_json'))
        for member in ('good', 'bad'):
            self.add_fake(member)
        original = self.folder/'review.txt'
        original.write_text('frozen')
        task = 'review as captured'
        tree = self.base/'captured'
        batch._tree(self.folder, tree)
        bundle = ac_materials.build_materials(str(self.folder), task, diff_spec='none',
                                               explicit_files=[str(original.resolve())])
        self.dispatch = dict(case_id=uuid.uuid4().hex, batch_id=uuid.uuid4().hex,
                             run_ids=[uuid.uuid4().hex, uuid.uuid4().hex],
                             source_digest=source.source_digest(cast, tree),
                             review_input_digest='a'*64, config_digest='b'*64)
        self.request = batch._parse(['review', str(self.folder), task, '--to', 'good,bad'], cast)
        self.request.update(case_dispatch=self.dispatch, case_source=tree, case_bundle=bundle)
        original.write_text('current source has drifted')
        self.child = self.base/'case-child.py'
        self.child.write_text(CHILD)

    def enter(self, manager):
        result = manager.start()
        self.addCleanup(manager.stop)
        return result

    def execute(self):
        with patch.object(cast, '__file__', str(self.child)):
            return batch._execute(self.request, cast, cast.Redactor())

    def test_planned_ids_independent_inputs_and_partial_answer_returned_once(self):
        record = self.execute()
        self.output.assert_not_called()
        self.assertEqual(record['status'], 'partial_failure', record)
        self.assertEqual(record['original_folder'], str(self.folder.resolve()))
        self.assertEqual(record['id'], self.dispatch['batch_id'])
        for key in ('case_id', 'source_digest', 'review_input_digest'):
            self.assertEqual(record[key], self.dispatch[key])
        for child, planned in zip(record['children'], self.dispatch['run_ids']):
            self.assertEqual(child['planned_run_id'], planned)
            self.assertEqual(child['run_id'], planned)
            answer = json.loads(child['result']['answer'])
            self.assertEqual(answer['text'], 'frozen')
            self.assertEqual(answer['task_sha256'], hashlib.sha256(self.request['task'].encode()).hexdigest())
            self.assertEqual(answer['config_digest'], self.dispatch['config_digest'])
            self.assertEqual(answer['input_digest'], batch._digest(batch._tree(child['folder'])['files']))
            self.assertEqual(answer['input_digest'], child['dispatch_input_digest'])
            self.assertEqual(child['input_digest'], record['snapshot']['digest'])
        self.assertEqual(record, batch._read(self.base, record['id']))
        self.assertEqual(json.loads((self.base/'coordination'/'leases.json').read_text())['leases'], [])

    def test_mismatched_frozen_source_never_launches(self):
        (self.request['case_source']/'review.txt').write_text('changed')
        with patch.object(batch.subprocess, 'Popen') as launch:
            record = self.execute()
            launch.assert_not_called()
        self.assertEqual(record['status'], 'failed')
        self.assertIn('digest mismatch', record['error'])
        self.assertTrue(all(c['run_id'] is None for c in record['children']))

    def test_duplicate_reservation_and_mismatched_task_rejected_before_batch(self):
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.request['case_dispatch'] = dict(self.dispatch, run_ids=[self.dispatch['run_ids'][0]]*2)
            self.execute()
        self.request['case_dispatch'] = self.dispatch
        self.request['task'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'task'):
            self.execute()
        self.assertFalse((self.base/'batches').exists())

    def test_case_rejects_write_or_execution_even_if_scene_id_matches(self):
        scene = self.request['scene']
        for field in ('write', 'exec'):
            self.request['scene'] = dict(scene, **{field: True})
            with self.assertRaisesRegex(ValueError, 'read-only'):
                self.execute()
        self.assertFalse((self.base/'batches').exists())

    def test_case_cancel_before_copy_retains_empty_attempts_and_no_run(self):
        def cancel(message):
            if message.startswith('批次 ID'):
                directory = self.base/'batches'/self.dispatch['batch_id']
                data = json.loads((directory/'record.json').read_text())
                batch._write(directory/'cancel.json', {'nonce': data['cancel_nonce']})
        self.say.side_effect = cancel
        record = self.execute()
        self.assertEqual(record['status'], 'cancelled')
        self.assertTrue(all(c['run_id'] is None for c in record['children']))
        self.assertFalse((self.base/'runs').exists())

    def test_live_case_protects_retained_and_detached_batches(self):
        ids = [uuid.uuid4().hex for _ in range(3)]
        batches = self.base/'batches'
        paths = [batches/ids[0], batches/('.pruning-'+ids[1]+'-'+uuid.uuid4().hex), batches/ids[2]]
        for path, bid in zip(paths, ids):
            path.mkdir(parents=True)
            batch._write(path/'record.json', dict(schema_version=1, id=bid, owner_pid=42,
                                                  ended_at=1, status='cancelled', children=[]))
        cases = SimpleNamespace(protected_batches=lambda api: set(ids[:2]))
        with patch.dict(sys.modules, ac_cases=cases), patch.object(batch, '_known_dead', return_value=True):
            self.assertEqual(batch.prune_batches(cast, keep=0, days=0), [ids[2]])
            self.assertEqual([p.exists() for p in paths], [True, True, False])
            cases.protected_batches = lambda api: set()
            self.assertEqual(set(batch.prune_batches(cast, keep=0, days=0)), set(ids[:2]))
