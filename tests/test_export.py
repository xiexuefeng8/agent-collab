"""Offline project-scoped status export. No provider or handoff installation required."""
import json
from test_deliberate import DiscussionCase


class ExportTests(DiscussionCase):
    def export(self, *args, code=0):
        p = self.cli('export', '--project', str(self.folder), *args, '--json')
        self.assertEqual(p.returncode, code, p.stderr)
        return json.loads(p.stdout)

    def test_explicit_records_are_minimal_and_read_only(self):
        r = self.request('run', 'ask', str(self.folder), 'private task', '--to', 'North')
        ref = 'run:' + r['id']
        path = self.base/'runs'/r['id']/'record.json'
        before = path.read_bytes()
        result = self.export('--ref', ref)
        self.assertEqual(result['model_calls'], 0)
        self.assertEqual(result['records'][ref]['status'], 'succeeded')
        self.assertEqual(result['records'][ref]['member'], 'North')
        for text in ('choice-red', 'private task', 'env', 'authorization', 'session', 'opinion.txt'):
            self.assertNotIn(text, json.dumps(result))
        self.assertEqual(self.export('--open')['records'], {})
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(self.calls()), 1)
        other = self.base/'other'
        other.mkdir()
        p = self.cli('export','--project',str(other),'--ref',ref,'--json')
        self.assertEqual(p.returncode, 2)
        self.assertNotIn('North', p.stdout + p.stderr)
        self.assertEqual(json.loads(p.stdout)['records'][ref], {'status':'unavailable'})

    def test_batch_and_discussion_no_lead_text_or_votes(self):
        doc = self.exchange()
        bid = doc['id']
        refs = ['batch:'+bid, 'discussion:'+bid]
        result = self.export('--ref', refs[0], '--ref', refs[1])
        batch, discussion = [result['records'][k] for k in refs]
        self.assertEqual(len(batch['children']), 2)
        self.assertEqual(batch['lead_sha256'], doc['plan']['lead_sha256'])
        self.assertEqual(discussion['lead_sha256'], doc['plan']['lead_sha256'])
        self.assertFalse(discussion['decided'])
        self.assertIn(refs[1], self.export('--open')['records'])
        for text in ('choice-blue','PRIVATE-LEAD','choose an architecture','opinion.txt'):
            self.assertNotIn(text, json.dumps(result))
        self.assertEqual(len(self.calls()), 2)

    def test_export_open_case_never_reconciles(self):
        c = self.request('case','create',str(self.folder),'--task-file',str(self.lead))
        ref = 'case:' + c['case_id']
        before = self.export('--open')['records'][ref]
        self.assertEqual(before['status'], 'open')
        self.assertEqual(before['revision'], 1)
        self.assertEqual(self.export('--ref',ref)['records'][ref], before)
        self.assertEqual(self.calls(), [])

    def test_missing_invalid_and_interrupted(self):
        rid = 'a'*32
        key = 'run:'+rid
        self.assertEqual(self.export('--ref',key,code=2)['records'][key]['status'], 'unavailable')
        for invalid in ('run:../bad', 'case:1', 'anything:'+rid):
            self.assertNotEqual(self.cli('export','--project',str(self.folder),'--ref',invalid).returncode,0)
        record = self.base/'runs'/rid/'record.json'
        record.parent.mkdir(parents=True, mode=0o700)
        record.write_text(json.dumps(dict(schema_version=1,id=rid,folder=str(self.folder.resolve()),
            identity={'member':'North'}, write=True, started_at=1, status='running', scene='work')))
        data = self.export('--open')['records'][key]
        self.assertEqual(data['status'], 'interrupted')
        self.assertTrue(data['write'])
        self.assertFalse(data['write_released'])
        self.assertEqual(json.loads(record.read_text())['status'], 'running')

    def test_discovery_flags_bad_records_without_leaking_unrelated_metadata(self):
        corrupt = self.base/'runs'/('b'*32)
        corrupt.mkdir(parents=True)
        (corrupt/'record.json').write_text('broken-private-record')
        other = self.base/'runs'/('c'*32)
        other.mkdir()
        (other/'record.json').write_text(json.dumps(dict(schema_version=1, id=other.name,
             folder=str(self.base/'other'),status='running',identity={'member':'unrelated'})))
        result = self.export('--open', code=2)
        self.assertFalse(result['complete'])
        self.assertEqual(result['records'], {})
        self.assertNotIn('broken-private-record',json.dumps(result))
        self.assertNotIn(other.name,json.dumps(result))
