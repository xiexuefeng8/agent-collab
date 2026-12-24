"""Pure offline tests of the review evidence and adjudication contract."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ac_findings as f

ISSUE, SECOND = 'b' * 32, 'c' * 32
OLD, NEW = '1' * 64, '2' * 64
CLAIM = {'location': 'src/split.py:4', 'severity': 'high', 'summary': 'Both sets contain equal date.'}
CHANGES = [{'path': 'src/split.py', 'kind': 'modified'}]


def evidence(source):
    return [{'source_digest': source, 'location': 'src/split.py#train_mask',
             'method': 'test_boundary', 'observed': 'both' if source == OLD else 'only OOT'}]


def adjudicate(ids, key=ISSUE, **changes):
    row = dict(issue_id=key, claim_ids=ids, root_cause='Window overlap', validity='confirmed',
               action='fix', evidence=evidence(OLD), severity='high')
    return dict(row, **changes)


def verdict(state='verified', source=NEW):
    return dict(issue_id=ISSUE, verification=state, evidence=evidence(source))


def predict(state='fixed', key=ISSUE):
    return dict(issue_id=key, prediction=state, evidence='checked train_mask')


class FindingTests(unittest.TestCase):
    def setUp(self):
        self.case = dict(case_id='a'*32, status='open', rounds=[], claims={}, issues={}, verifications=[])
        self.new_round()
        self.number = 0

    def new_round(self, source=OLD, keys=None):
        self.current = dict(round_no=len(self.case['rounds'])+1, source_digest=source,
                            purpose='verification' if keys else 'discovery',
                            omissions=[], target_issue_ids=keys or [], attempts=[])
        self.case['rounds'].append(self.current)

    def answer(self, payload, member='alice', delivered=True, slot=None):
        self.number += 1
        attempt = dict(attempt_id=f'{self.number:032x}', member=member, delivered=delivered,
                       slot_id=slot or f'{self.number:032x}', attempt_no=2 if slot else 1,
                       status='succeeded' if delivered else 'timed_out')
        self.current['attempts'].append(attempt)
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        f.ingest(self.case, self.current, attempt, raw)
        return attempt

    def decide(self, *changes):
        doc = dict(schema='case-decisions/v1', case_id=self.case['case_id'],
                   request_id='d'*32, changes=list(changes))
        f.apply_decision(self.case, doc)
        return doc

    def refuses(self, *changes):
        original = deepcopy(self.case)
        with self.assertRaises(ValueError):
            self.decide(*changes)
        self.assertEqual(self.case, original)

    def ready(self, **kwargs):
        ids = self.answer({'claims': [CLAIM]})['claim_ids']
        self.decide(adjudicate(ids))
        self.decide(dict(issue_id=ISSUE, repair='Use a strict bound', evidence=evidence(OLD), **kwargs))

    def test_duplicate_reports_remain_distinct_and_manual_merge_is_reversible(self):
        ids = self.answer({'claims': [CLAIM, CLAIM]})['claim_ids']
        other = self.answer({'claims': [CLAIM]}, 'bob')['claim_ids']
        self.assertEqual(len(self.case['claims']), 3)
        self.assertEqual(self.case['issues'], {})
        self.decide(adjudicate(ids + other))
        self.assertEqual({c['issue_id'] for c in self.case['claims'].values()}, {ISSUE})
        self.assertEqual({c['member'] for c in self.case['claims'].values()}, {'alice', 'bob'})
        self.refuses(adjudicate(other, SECOND))
        self.refuses(adjudicate(ids))
        self.decide(adjudicate(ids), adjudicate(other, SECOND, root_cause='Different cause'))
        self.assertEqual(self.case['claims'][other[0]]['issue_id'], SECOND)
        self.refuses({'issue_id': SECOND, 'merge_into': ISSUE})
        self.decide({'issue_id': SECOND, 'merge_into': ISSUE}, adjudicate(other + ids))
        self.assertEqual(list(self.case['issues']), [ISSUE])
        self.assertEqual(self.case['issues'][ISSUE]['claim_ids'], other + ids)

    def test_no_findings_replay_unknown_and_empty_are_distinct(self):
        first = self.answer('没有发现问题。')
        self.assertEqual(first['parse_status'], 'no_findings')
        self.assertTrue(first['parsed'])
        f.ingest(self.case, self.current, first, '没有发现问题。')
        with self.assertRaises(ValueError):
            f.ingest(self.case, self.current, first, 'unexpected replacement')
        self.assertEqual(self.answer(' \n ')['parse_status'], 'empty')
        self.assertEqual(self.answer('仍在看')['parse_status'], 'unparsed')
        fragment = self.answer({'claims': [CLAIM]}, delivered=False)
        self.assertEqual(fragment['parse_status'], 'partial')
        self.assertFalse(fragment['parsed'])
        self.assertEqual(len(self.case['claims']), 2)
        self.assertTrue(f.gaps(self.case))

    def test_no_discoveries_allow_closure_when_all_slots_eventually_deliver(self):
        failed = self.answer('', delivered=False)
        self.answer('```json\n{"claims":[]}\n```', slot=failed['slot_id'])
        self.assertFalse(f.gaps(self.case))
        f.close_case(self.case)
        self.assertEqual(self.case['status'], 'closed_verified')

    def test_scene_text_is_a_manual_lead_and_not_a_complete_structured_answer(self):
        result = self.answer('1. [高] a.py:10 same\n 说明\n2. [低] a.py:12 different')
        self.assertEqual(result['parse_status'], 'unparsed')
        one, two = result['claim_ids']
        self.assertEqual(self.case['claims'][two]['location'], 'a.py:12')
        self.assertEqual(self.case['claims'][one]['severity'], 'high')
        self.assertEqual(self.case['claims'][two]['severity'], 'low')
        with self.assertRaises(ValueError):
            f.close_case(self.case, '尚未整理')
        self.decide(adjudicate([one], validity='refuted', action='no_action'),
                    adjudicate([two], SECOND, validity='refuted', action='no_action'))
        with self.assertRaises(ValueError):
            f.close_case(self.case)
        f.close_case(self.case, '只核查了人工解析的两条提议')
        self.assertEqual(self.case['status'], 'closed_with_gaps')

    def test_malformed_json_does_not_create_an_implicit_clean_review(self):
        for answer in ('{}', '{"claims":[],"claims":[]}', '{"claims":[],"notes":"more issues"}',
                       '{"claims":[{"location":"x"}]}', '{"claims":"none"}', '没有发现问题。不过…',
                       {'claims': [], 'verifications': [predict()]}, {'claims': [CLAIM]*129}):
            with self.subTest(answer=str(answer)[:40]):
                self.assertFalse(self.answer(answer)['parsed'])

    def test_invalid_document_or_reference_leaves_group_unchanged(self):
        ids = self.answer({'claims': [CLAIM]})['claim_ids']
        for bad in (adjudicate([]), adjudicate(['f' * 32]), adjudicate(ids*2),
                    adjudicate(ids, evidence=[]), adjudicate(ids, evidence=evidence(NEW)),
                    adjudicate(ids, severity=[]), adjudicate(ids, root_cause=' '),
                    adjudicate(ids, actor='ignored'), adjudicate(ids, validity='refuted'),
                    adjudicate(ids, action='defer'), adjudicate(ids, action='accept_risk'),
                    adjudicate(ids, action='no_action'), adjudicate(ids, key='bad')):
            with self.subTest(change=bad):
                self.refuses(bad)
        self.refuses(adjudicate(ids), verdict())
        self.refuses(adjudicate(ids), adjudicate(['e'*32], SECOND))
        self.assertIsNone(self.case['claims'][ids[0]]['issue_id'])

    def test_deferral_retains_validity_but_precludes_clean_closure(self):
        ids = self.answer({'claims': [CLAIM]})['claim_ids']
        self.decide(adjudicate(ids, action='defer', reason='Needs migration'))
        self.assertEqual(self.case['issues'][ISSUE]['validity'], 'confirmed')
        self.refuses(dict(issue_id=ISSUE, repair='changed', evidence=evidence(OLD)))
        with self.assertRaises(ValueError):
            f.close_case(self.case)
        f.close_case(self.case, 'migration pending')
        self.assertTrue(self.case['gaps'])
        self.refuses(adjudicate(ids))

    def test_only_ready_issues_with_changed_files_enter_review_context(self):
        ids = self.answer({'claims': [CLAIM]})['claim_ids']
        self.decide(adjudicate(ids))
        with self.assertRaises(ValueError):
            f.verification_context(self.case, [ISSUE], CHANGES)
        self.refuses(dict(issue_id=ISSUE, repair='changed', evidence=evidence(NEW)))
        repair = dict(issue_id=ISSUE, repair='apply strict bound', evidence=evidence(OLD))
        self.decide(repair)
        indirect = [{'path': 'src/helper.py', 'kind': 'modified'}]
        for targets, changes in (([ISSUE], []), ([ISSUE], indirect), ([SECOND], CHANGES),
                                 ([ISSUE, ISSUE], CHANGES), ([], CHANGES)):
            with self.assertRaises(ValueError):
                f.verification_context(self.case, targets, changes)
        text = f.verification_context(self.case, [ISSUE], CHANGES)
        for expected in ('apply strict bound', 'test_boundary', 'Window overlap', ISSUE):
            self.assertIn(expected, text)
        self.assertNotIn('alice', text)
        self.decide(dict(repair, relation='train_mask now calls helper.boundary'))
        self.assertIn('helper.boundary', f.verification_context(self.case, [ISSUE], indirect))

    def test_independent_reference_retains_disagreement_and_can_be_revised(self):
        self.ready()
        self.refuses(verdict())
        self.new_round(NEW, [ISSUE])
        self.answer({'claims': [], 'verifications': [predict()]})
        self.answer({'claims': [], 'verifications': [predict('still_open')]}, 'bob')
        self.assertEqual(self.case['issues'][ISSUE]['verification'], 'ready')
        self.assertTrue(all(v['independent_label'] is None for v in self.case['verifications']))
        self.refuses(verdict(source=OLD))
        self.decide(verdict('still_open'))
        self.assertEqual([v['independent_label'] for v in self.case['verifications']], ['still_open'] * 2)
        self.assertTrue(f.gaps(self.case))
        self.decide(verdict())
        self.assertEqual([v['prediction'] for v in self.case['verifications']], ['fixed', 'still_open'])
        self.assertEqual([v['independent_label'] for v in self.case['verifications']], ['fixed'] * 2)
        f.close_case(self.case)
        self.assertEqual(self.case['status'], 'closed_verified')

    def test_retry_reuses_the_prior_context_and_reference_without_disclosing_votes(self):
        self.ready()
        context = f.verification_context(self.case, [ISSUE], CHANGES)
        self.new_round(NEW, [ISSUE])
        self.answer({'claims': [], 'verifications': [predict()]})
        failed = self.answer('', member='bob', delivered=False)
        self.decide(verdict())
        self.assertEqual(context, f.verification_context(self.case, [ISSUE], CHANGES))
        self.assertTrue(f.gaps(self.case))
        self.answer({'claims': [], 'verifications': [predict('still_open')]},
                    member='bob', slot=failed['slot_id'])
        late = self.case['verifications'][-1]
        self.assertEqual((late['prediction'], late['independent_label']), ('still_open', 'fixed'))
        self.assertFalse(f.gaps(self.case))

    def test_unusable_verifications_never_produce_verified(self):
        self.ready()
        self.new_round(NEW, [ISSUE])
        for rows, delivered in (([], True), ([predict(key=SECOND)], True), ([predict(), predict()], True),
                                ([predict()], False), ([predict('unverified')], True)):
            self.answer({'claims': [], 'verifications': rows}, delivered=delivered)
            self.assertEqual(self.case['verifications'][-1]['prediction'], 'unverified')
            self.refuses(verdict())
        self.decide(verdict('unverified'))
        self.assertTrue(f.gaps(self.case))

    def test_same_digest_or_omitted_materials_block_positive_verdict(self):
        self.ready()
        self.new_round(OLD, [ISSUE])
        self.answer({'claims': [], 'verifications': [predict()]})
        self.refuses(verdict(source=OLD))
        self.current['source_digest'] = NEW
        self.current['omissions'] = [{'path': 'src/split.py'}]
        self.answer({'claims': [], 'verifications': [predict()]})
        self.refuses(verdict())
        self.assertTrue(f.gaps(self.case))

    def test_second_round_claims_cannot_be_attributed_to_the_first(self):
        self.ready()
        first = next(iter(self.case['claims']))
        self.new_round(NEW, [ISSUE])
        second = self.answer({'claims': [CLAIM], 'verifications': [predict()]})['claim_ids']
        self.refuses(adjudicate([first]+second, SECOND))
        self.refuses(adjudicate([first]))
        self.refuses(dict(issue_id=ISSUE, repair='changed', evidence=evidence(OLD)))
        self.decide(verdict(), adjudicate(second, SECOND, evidence=evidence(NEW)))
        self.assertEqual(self.case['issues'][SECOND]['introduced_in'], 2)
        with self.assertRaises(ValueError):
            f.close_case(self.case)
        f.close_case(self.case, 'second issue remains')
        self.assertEqual(self.case['status'], 'closed_with_gaps')

    def test_active_attempt_and_no_round_prevent_closure(self):
        attempt = self.answer('no findings')
        attempt['status'] = 'running'
        with self.assertRaises(ValueError):
            f.close_case(self.case, 'cancel requested')
        self.case['rounds'].clear()
        with self.assertRaises(ValueError):
            f.close_case(self.case, 'no round')
