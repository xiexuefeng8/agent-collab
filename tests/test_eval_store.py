"""Fact extraction exercises only disposable directories and local fake CLIs."""
import json
import os
import sqlite3
import stat
import time
from unittest import skipUnless
from unittest.mock import patch
import uuid

from test_reliability import LocalCase, cast

import ac_case_driver
import ac_cases
import ac_eval_store as store
import ac_findings
import ac_metrics


def uid():
    return uuid.uuid4().hex


class EvaluationStoreTests(LocalCase):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, self.env, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.index = self.base/'evaluation'/'index.sqlite3'

    def record(self, label='one', **overrides):
        data = dict(id=uid(), schema_version=1, scene='ask', folder=str(self.folder),
                    started_at=10, ended_at=12, status='succeeded', exit_code=0, backend_started=True,
                    identity=dict(member=label, tool='claude', account_label='account-never-copy'),
                    materials_complete=True, change_check_complete=True,
                    result=dict(answer='body-never-copy', usage=dict(cost_usd=.3)))
        data.update(overrides)
        path = self.base/'runs'/data['id']/'record.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(data))
        return data, path

    def build(self, at=None):
        with patch.object(cast, 'call', side_effect=AssertionError):
            data = store.build(cast, as_of=at)
            self.assertEqual(data, store.load(cast))
        for value in (str(self.folder), str(self.base.resolve()), 'account-never-copy',
                      'body-never-copy', 'prompt-never-copy', 'evidence-never-copy'):
            self.assertNotIn(value.encode(), self.index.read_bytes())
        return data

    def test_real_records_and_batch_children_counted_once(self):
        self.add_fake('one', body="""import json
print(json.dumps(dict(result="body-never-copy", usage=dict(input_tokens=5,output_tokens=4),
                      total_cost_usd=.1, modelUsage={"m2":{},"m1":{}})))
""")
        self.add_fake('two')
        self.config['members']['one']['account_label'] = 'account-never-copy'
        self.write_config()
        for args in (['batch', 'ask', str(self.folder), 'prompt-never-copy', '--to', 'one,two'],
                     ['run', 'ask', str(self.folder), 'prompt-never-copy', '--to', 'one']):
            result = self.cli(*args, '--json')
            self.assertEqual(result.returncode, 0, result.stderr)
        data = self.build()
        self.assertFalse(data['errors'], data)
        self.assertEqual(len(data['cases']), 2)
        first = next(g for g in data['cases'] if len(g['attempts']) == 2)['attempts'][0]
        self.assertEqual(first['reported_models'], ['m1', 'm2'])
        self.assertEqual(first['usage'], {'input_tokens':5, 'output_tokens':4})
        self.assertEqual(first['cost_usd'], .1)
        self.assertIn('backend', first['timings'])
        self.assertGreater(first['batch_seconds'], 0)
        self.assertFalse(first['comparable_input'])
        total = ac_metrics.summary(data)['total']
        self.assertEqual([total[k] for k in ['planned', 'started', 'delivered']], [3, 3, 3])
        self.assertIsNone(total['total_cost_usd'])
        self.assertEqual(self.build(data['as_of']), data)

    def test_skipped_primary_keeps_planned_seat_without_extra_calls(self):
        self.add_fake('one', body='import json; print(json.dumps({"is_error":True,"result":"quota exceeded"}))')
        self.add_fake('two')
        self.config['scenes']['ask'] = dict(order=['one','two'], fallback=['two'])
        self.write_config()
        for _ in range(2):
            result = self.cli('run','ask',str(self.folder),'task','--json', AGENT_CAST_RETRY_COOLDOWN='300')
            self.assertEqual(result.returncode, 0, result.stderr)
        data = self.build()
        self.assertFalse(data['errors'])
        summary = ac_metrics.summary(data)
        keys = ('planned','first_delivered','delivered','substituted','attempts','started')
        self.assertEqual([summary['total'][k] for k in keys], [2,0,2,2,3,3])
        self.assertEqual(summary['groups']['one']['planned'], 2)
        self.assertEqual(summary['groups']['two']['started'], 2)
        only, = next(c['attempts'] for c in data['cases'] if len(c['attempts']) == 1)
        self.assertEqual(only['skipped_candidates'], [{'member':'one','reason':'cooldown'}])
        self.assertEqual(only['attempt_no'], 2)

    def test_old_fallback_without_primary_is_not_credited_as_first_delivery(self):
        self.record('two', descriptor={'fallbacks':['two']})
        summary = ac_metrics.summary(self.build())
        self.assertEqual(summary['total']['first_delivered'], 0)
        self.assertEqual(summary['groups']['unknown']['planned'], 1)
        self.assertEqual(summary['groups']['two']['started'], 1)

    def test_original_batch_ask_resume_is_delivered_but_review_is_discussion(self):
        self.add_fake('one')
        self.add_fake('two')
        batch = self.cli('batch','ask',str(self.folder),'task','--to','one,two','--json')
        self.assertEqual(batch.returncode, 0, batch.stderr)
        rid = json.loads(batch.stdout)['children'][0]['run_id']
        resume = self.cli('resume',rid,'explain','--original-snapshot','--json')
        self.assertEqual(resume.returncode, 0, resume.stderr)
        self.record('one', scene='review', review_scope='original_batch_copy')
        self.record('one', scene='review', review_scope='discussion_only')
        data = self.build()
        self.assertFalse(data['errors'])
        ask = ac_metrics.summary(data, scene='ask')['total']
        self.assertEqual((ask['planned'], ask['delivered']), (3,3))
        self.assertEqual(ac_metrics.summary(data, scene='review')['total']['delivered'], 0)

    def test_fallback_is_one_slot_and_unobserved_launch_remains_unknown(self):
        first, _ = self.record(status='failed', exit_code=2)
        self.record('fallback', parent_run=first['id'], started_at=13, ended_at=15)
        old, path = self.record('legacy')
        old.pop('backend_started')
        path.write_text(json.dumps(old))
        data = self.build()
        self.assertEqual(len(data['cases']), 2)
        rows = next(g for g in data['cases'] if g['case_id'] == first['id'])['attempts']
        self.assertEqual([r['attempt_no'] for r in rows], [1, 2])
        self.assertEqual(rows[0]['slot_id'], rows[1]['slot_id'])
        self.assertEqual(rows[1]['planned_member'], 'one')
        self.assertEqual(rows[1]['member'], 'fallback')
        self.assertEqual(ac_metrics.summary(data)['total']['start_unknown'], 1)

    def test_time_cut_retains_running_without_exposing_later_outcome(self):
        self.record()
        self.record(scene='test')
        self.record(synthetic=True)
        self.record(dry_run=True)
        self.record(test_fixture=True)
        self.assertFalse(self.build(9)['cases'])
        data = self.build(11)
        self.assertEqual(len(data['cases']), 1)
        row = data['cases'][0]['attempts'][0]
        self.assertEqual(row['status'], 'running')
        self.assertFalse(row['delivered'])
        self.assertIsNone(row['cost_usd'])
        self.assertIsNone(row['backend_started'])
        self.assertFalse(row['admissible_answer'])

    def test_current_stale_lease_does_not_rewrite_historical_activity(self):
        now = time.time()
        _, path = self.record(status='running', started_at=now-90, ended_at=None)
        lease = path.parent/'lease.json'
        lease.write_text(json.dumps({'at':now-60}))
        self.assertEqual(self.build(now-59)['cases'][0]['attempts'][0]['status'], 'running')
        row = self.build()['cases'][0]['attempts'][0]
        self.assertEqual(row['status'], 'interrupted')
        self.assertIsNone(row['finished_at'])
        lease.write_text(json.dumps({'at':time.time()}))
        self.assertEqual(self.build()['cases'][0]['attempts'][0]['status'], 'running')

    def test_reconciled_interruption_overrides_stale_batch_state(self):
        row = store._attempt('a', 10, {'status':'running'}, {'status':'running'},
                             attempt={'status':'interrupted','finished_at':21})
        self.assertEqual((row['status'],row['wall_seconds']), ('interrupted',11))
        bid = uid()
        batch = (self.base/'batches'/bid).resolve()
        batch.mkdir(parents=True)
        child = dict(member='a', status='pending', folder=str(batch/'children'/'0'))
        data = dict(id=bid, schema_version=1, scene='ask', owner_pid=123, started_at=2,
                    status='running', children=[child])
        (batch/'record.json').write_text(json.dumps(data))
        with patch('ac_batch._alive', return_value=False):
            self.assertEqual(ac_metrics.summary(self.build(5))['total']['active'],1)
            self.assertEqual(ac_metrics.summary(self.build())['total']['statuses'],{'interrupted':1})

    def test_historical_acp_process_output_is_not_a_delivered_review(self):
        self.record(scene='review', identity={'member':'a','tool':'acp'},
                    result={'answer':'{"claims":[]}', 'final_answer':None,
                            'events':[{'type':'tool_call'}]})
        self.assertEqual(ac_metrics.summary(self.build())['total']['delivered'],0)

    def test_original_removed_or_corrupt_cannot_be_revived(self):
        _, path = self.record()
        original = path.read_bytes()
        self.build()
        self.assertEqual(path.read_bytes(), original)
        path.write_bytes(b'{broken body-never-copy')
        with self.assertRaisesRegex(ValueError, 'eval build'):
            store.load(cast)
        data = self.build()
        self.assertEqual(data['errors'][0]['reason'], 'invalid_record')
        self.assertEqual(data['cases'], [])
        path.unlink()
        self.assertFalse(self.build()['cases'])

    def test_old_index_cannot_silently_reuse_obsolete_delivery_facts(self):
        self.record()
        self.build()
        db = sqlite3.connect(self.index)
        try:
            db.execute('UPDATE metadata SET facts=?', (json.dumps(dict(schema_version=1,
                       synthetic=False,as_of=100,errors=[])),))
            db.commit()
        finally:
            db.close()
        with self.assertRaisesRegex(ValueError,'eval build'):
            store.load(cast)

    def test_replacing_index_is_atomic_even_on_database_failure(self):
        self.record()
        data = self.build()
        with patch.object(store, '_store', side_effect=sqlite3.OperationalError):
            with self.assertRaises(ValueError):
                store.build(cast)
        self.assertEqual(store.load(cast), data)
        self.assertFalse(list(self.index.parent.glob('*.tmp')))
        self.index.write_bytes(b'broken')
        with self.assertRaisesRegex(ValueError, 'eval build'):
            store.load(cast)

    @skipUnless(os.name == 'posix', 'POSIX file permissions')
    def test_index_perms_links_and_record_links(self):
        self.index.parent.symlink_to(self.folder, target_is_directory=True)
        with self.assertRaises(ValueError):
            store.build(cast)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.index.parent.unlink()
        _, path = self.record()
        path.unlink()
        path.symlink_to(self.config_path)
        self.assertEqual(self.build()['errors'][0]['type'], 'run')
        for path, bits in ((self.index.parent, 0o700), (self.index, 0o600)):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), bits)
            path.chmod(bits | 0o044)
            with self.assertRaises(ValueError):
                store.load(cast)
            with self.assertRaises(ValueError):
                store.build(cast)
            path.chmod(bits)
        self.index.unlink()
        self.index.symlink_to(self.config_path)
        with self.assertRaises(ValueError):
            store.load(cast)

    def test_full_case_join_replay_duplicate_claims_and_replaced_run(self):
        task = self.base/'task.txt'
        task.write_text('prompt-never-copy')
        material = self.folder/'split.py'
        material.write_text('end <= first')
        case = ac_cases.create(cast, self.folder, task, task.read_text())
        cid = case['case_id']
        iid = uid()
        claim = dict(location='split.py:1', severity='high', summary='body-never-copy')
        for member, claims in [('one', [claim,claim]), ('two', [])]:
            payload = dict(result=json.dumps(dict(claims=claims)), total_cost_usd=.1)
            self.add_fake(member, body='import json; print(json.dumps('+repr(payload)+'))')

        def run_group(case, verify):
            spec = dict(to='one' if verify else 'one,two', diff='none', material=[str(material)],
                        strict_read_only=False, verify=verify, retry=False, allow_incomplete=False)
            plan = ac_case_driver.preview(cast, case, spec, str(task))
            if not verify:
                self.assertFalse(self.build()['cases'])
            updated, repeated = ac_case_driver.run_plan(cast, cid, plan['plan_id'],
                                                       plan['plan_digest'], str(task))
            self.assertFalse(repeated)
            self.assertTrue(all(a['delivered'] for a in updated['rounds'][-1]['attempts']), updated)
            return updated

        def decide(case, change):
            change['issue_id'] = iid
            change['evidence'] = [dict(source_digest=case['rounds'][-1]['source_digest'],
                                      location='split.py:1', method='test', observed='evidence-never-copy')]
            ac_findings.apply_decision(case, dict(schema='case-decisions/v1', case_id=cid,
                                                 request_id=uid(), changes=[change]))
            ac_cases.append(cast, case, 'decide')

        case = run_group(case, [])
        # The cutoff is inclusive. The next revision must be on a distinct
        # clock tick even on Windows Python 3.9 with coarse wall time.
        before = time.time()
        limit = time.perf_counter() + 1
        while time.time() <= before and time.perf_counter() < limit:
            time.sleep(.001)
        self.assertGreater(time.time(), before)
        decide(case, dict(claim_ids=list(case['claims']), validity='confirmed', action='fix',
                          severity='high', root_cause='evidence-never-copy'))
        data = self.build()
        self.assertFalse(data['errors'], data)
        self.assertEqual(len(data['cases']), 1)
        group = data['cases'][0]
        self.assertEqual(group['attempts'][0]['claim_issue_ids'], [iid, iid])
        self.assertEqual(group['attempts'][1]['claim_issue_ids'], [])
        self.assertEqual(ac_metrics.compare(data, ['two'], 'one')['increment'], 1)
        early = self.build(before)
        self.assertNotIn(iid, early['cases'][0]['issue_verdicts'])
        self.assertEqual(ac_metrics.compare(early, ['two'], 'one')['paired_cases'], [])
        decide(case, dict(repair='exclude first day'))
        material.write_text('end < first')
        verification = dict(issue_id=iid, prediction='fixed', evidence='evidence-never-copy')
        payload = dict(result=json.dumps(dict(claims=[],verifications=[verification])))
        self.add_fake('one', body='import json; print(json.dumps('+repr(payload)+'))')
        case = run_group(case, [iid])
        decide(case, dict(verification='verified'))
        latest = self.build()
        self.assertFalse(latest['errors'], latest)
        self.assertEqual(latest['verification_items'][0]['independent_label'], 'fixed')
        self.assertEqual(latest['cases'][1]['first_dispatched_at'], group['dispatched_at'])
        self.assertEqual(self.build(before), early)
        rid = group['attempts'][0]['run_id']
        path = self.base/'runs'/rid/'record.json'
        raw = json.loads(path.read_text())
        raw['result']['answer'] = 'different answer'
        path.write_text(json.dumps(raw))
        with self.assertRaisesRegex(ValueError, 'eval build'):
            store.load(cast)
        modified = self.build()
        self.assertEqual(modified['errors'][0]['reason'], 'input_or_answer_mismatch')
        self.assertFalse(modified['cases'][0]['attempts'][0]['delivered'])
        path.unlink()
        missing = self.build()
        self.assertEqual(missing['cases'][0]['attempts'][0]['status'], 'unknown')
        self.assertIsNone(missing['cases'][0]['attempts'][0]['backend_started'])

    def test_queue_timeout_and_bad_child_identity_are_separate(self):
        bid = uid()
        folder = (self.base/'batches'/bid).resolve()
        folder.mkdir(parents=True)
        children = [dict(member=name, folder=str(folder/'children'/str(i)))
                    for i, name in enumerate(('a', 'b', 'c'))]
        children[0].update(status='queue_timed_out', ended_at=11, run_id=None)
        children[1].update(status='cancelled', ended_at=10, run_id=None)
        raw, _ = self.record('other', folder=children[2]['folder'])
        children[2].update(status='succeeded', ended_at=12, started_at=10, run_id=raw['id'], exit_code=0)
        batch = dict(schema_version=1, id=bid, scene='ask', started_at=3, queued_at=7,
                     ended_at=13, children=children)
        (folder/'record.json').write_text(json.dumps(batch))
        data = self.build()
        self.assertEqual(len(data['cases']), 1)
        a, b, c = data['cases'][0]['attempts']
        self.assertEqual(a['timings']['queue'], 4)
        self.assertEqual(a['wall_seconds'], 8)
        self.assertEqual(a['batch_seconds'], 10)
        self.assertIs(a['backend_started'], False)
        self.assertIs(b['backend_started'], False)
        self.assertIsNone(c['backend_started'])
        self.assertEqual(c['status'], 'unknown')
        self.assertIsNone(c['cost_usd'])
        self.assertIn('identity_mismatch', [e['reason'] for e in data['errors']])
        total = ac_metrics.summary(data)['total']
        self.assertEqual(total['terminal'], 2)
        self.assertEqual(total['unknown'], 1)

    def test_case_retry_keeps_first_failure_and_one_planned_slot(self):
        self.add_fake('one', body='import sys; sys.exit(7)')
        task, material = self.base/'task', self.folder/'source'
        task.write_text('inspect')
        material.write_text('new')
        case = ac_cases.create(cast, self.folder, task, task.read_text())
        for retry in (False, True):
            if retry:
                self.add_fake('one', body="""import json
print(json.dumps(dict(result='{"claims":[]}')))""")
            spec = dict(to='one', diff='none', material=[str(material)], retry=retry,
                        strict_read_only=False, verify=[], allow_incomplete=False)
            plan = ac_case_driver.preview(cast, case, spec, str(task))
            case, _ = ac_case_driver.run_plan(cast, case['case_id'], plan['plan_id'],
                                              plan['plan_digest'], str(task))
        data = self.build()
        self.assertFalse(data['errors'])
        a, b = data['cases'][0]['attempts']
        self.assertEqual(a['slot_id'], b['slot_id'])
        self.assertNotEqual(a['batch_id'], b['batch_id'])
        self.assertEqual([a['attempt_no'], b['attempt_no']], [1, 2])
        total = ac_metrics.summary(data)['total']
        self.assertEqual([total[k] for k in ('planned','started','first_delivered','delivered')], [1,2,0,1])
