"""Read-only discussion, independent first turns and offline adjudication."""
import hashlib
import json
import os
from datetime import date, timedelta
from unittest.mock import patch

from test_reliability import LocalCase, cast


FAKE = r'''import json,sys
from pathlib import Path
prompt = sys.stdin.read()
assert 'PRIVATE-LEAD' not in prompt and '--resume' not in sys.argv
assert Path('scope.txt').read_text() == 'original'
card = dict(position='choice-%s',assumption='stable workload',evidence='scope.txt',
            alternative='defer',horizon='12 months',falsifier='measure throughput')
if '[交叉质疑]' in prompt:
    assert 'choice-blue' in prompt and 'choice-red' in prompt
    card['assessments'] = {k:dict(strength='simple',objection='latency') for k in ('A','B')}
else:
    assert 'choice-blue' not in prompt and 'choice-red' not in prompt
print(json.dumps(dict(result=json.dumps(card),total_cost_usd=0.02)))
'''


class DiscussionCase(LocalCase):
    def setUp(self):
        super().setUp()
        self.src = self.folder/'scope.txt'
        self.src.write_text('original')
        self.lead = self.base/'opinion.txt'
        self.lead.write_text('PRIVATE-LEAD')
        self.add_fake('North',body=FAKE % 'red')
        self.add_fake('South',body=FAKE % 'blue')
        self.args = ['batch','deliberate',str(self.folder),'choose an architecture',
                     '--to','North,South','--lead-file',str(self.lead),'--blind']

    def request(self, *args, code=0):
        p=self.cli(*args,'--json')
        self.assertEqual(p.returncode,code,p.stderr+p.stdout[:240])
        return json.loads(p.stdout) if p.stdout else {}

    def exchange(self,*args,code=0):
        return self.request(*self.args,*args,code=code)

    def calls(self):
        return list((self.base/'runs').glob('*/record.json'))


class DeliberationTests(DiscussionCase):
    def test_preview_freezes_members_role_round_source_and_lead_without_leaking_it(self):
        p=self.exchange('--dry-run','--rounds','2')
        self.assertEqual((p['model_calls'],p['max_calls'],p['blind']),(0,4,True))
        self.assertEqual(p['lead_sha256'],hashlib.sha256(self.lead.read_bytes()).hexdigest())
        self.assertNotIn('PRIVATE-LEAD',json.dumps(p))
        self.assertFalse((self.base/'batches').exists())
        self.assertEqual(p['fingerprint'],self.exchange('--rounds','2','--dry-run')['fingerprint'])
        self.exchange('--expect',p['fingerprint'],code=1)
        self.exchange('--rounds','2','--perspectives','failure,cost','--expect',p['fingerprint'],code=1)
        self.lead.write_text('replacement')
        self.exchange('--rounds','2','--expect',p['fingerprint'],code=1)
        self.lead.write_text('PRIVATE-LEAD')
        self.src.write_text('different')
        self.exchange('--rounds','2','--expect',p['fingerprint'],code=1)
        self.assertFalse(self.calls())

    def test_private_lead_cannot_be_a_project_file_or_the_task(self):
        self.lead=self.src
        self.args[-2]=str(self.lead)
        self.exchange(code=1)
        self.assertFalse(self.calls())
        self.args[-2]=str(self.base/'opinion.txt')
        self.args[3]='decide PRIVATE-LEAD'
        self.exchange(code=1)
        self.assertFalse(self.calls())

    def test_default_one_round_has_no_cross_sharing_or_vote(self):
        d=self.exchange()
        self.assertEqual(d['status'],'succeeded')
        self.assertEqual(len(d['rounds']),1)
        self.assertIsNone(d['decision'])
        self.assertNotIn('PRIVATE-LEAD',json.dumps(d))
        self.assertEqual(len(self.calls()),2)
        for path in self.calls():
            self.assertNotIn('[交叉质疑]',(path.parent/'prompt.txt').read_text(encoding='utf-8'))
        self.assertEqual(self.request('deliberate','show',d['id']),d)

    def test_two_rounds_send_only_shuffled_ideas_to_new_sessions_and_keep_one_frozen_source(self):
        import ac_batch
        real=ac_batch._execute
        def change_live(request,api,redactor):
            result=real(request,api,redactor)
            self.src.write_text('live edit')
            return result
        with patch.dict(os.environ,self.env), patch.object(ac_batch,'_execute',side_effect=change_live):
            from io import StringIO
            from contextlib import redirect_stdout
            output=StringIO()
            with redirect_stdout(output):
                cast.batch(self.args[1:]+['--rounds','2','--json'])
            d=json.loads(output.getvalue())
        one,two=d['rounds']
        self.assertEqual(one['source_digest'],two['source_digest'])
        self.assertNotEqual(one['batch_id'],two['batch_id'])
        self.assertEqual(len(self.calls()),4)
        self.assertEqual(set(d['candidates']),{'A','B'})
        for item in two['responses']:
            rid=item['run_id']
            prompt=(self.base/'runs'/rid/'prompt.txt').read_text(encoding='utf-8')
            self.assertIn('[交叉质疑]',prompt)
            self.assertNotIn('North',prompt)
            self.assertNotIn('South',prompt)
            self.assertEqual(set(item['card']['assessments']),{'A','B'})
        self.assertEqual(self.request('eval','build')['index_errors'],[])
        report=self.request('eval','summary','--scene','deliberate')
        self.assertEqual(report['total']['started'],4)
        self.assertEqual(self.request('eval','compare','--baseline','North','--add','South')['paired_cases'],[])

    def test_failed_or_incomplete_first_round_stops_cross_review(self):
        self.add_fake('South',body='import json;print(json.dumps(dict(result="partial answer")))')
        d=self.exchange('--rounds','2',code=2)
        self.assertEqual(d['status'],'incomplete')
        self.assertEqual(len(d['rounds']),1)
        self.assertEqual(len(self.calls()),2)
        self.assertIn('unstructured',d['rounds'][0]['responses'][1]['gaps'])
        self.assertIsNone(d['decision'])
        self.request('eval','build')
        stats=self.request('eval','summary','--scene','deliberate')['total']
        self.assertEqual((stats['planned'],stats['delivered']),(2,1))

    def test_no_hidden_rounds_or_write_overrides(self):
        self.exchange('--rounds','3',code=1)
        self.exchange('--rounds','2','--rounds','1',code=1)
        self.request('batch','ask',str(self.folder),'q','--to','North,South','--rounds','2',code=1)
        self.request('batch','deliberate',str(self.folder),'q','--to','North',code=1)
        self.assertFalse(self.calls())

    def test_cross_round_rejects_missing_counterarguments(self):
        self.add_fake('South',body=(FAKE % 'blue').replace("('A','B')","('A',)"))
        d=self.exchange('--rounds','2',code=2)
        self.assertEqual(len(d['rounds']),2)
        self.assertIn('unstructured',d['rounds'][1]['responses'][1]['gaps'])
        self.request('eval','build')
        self.assertEqual(self.request('eval','summary','--scene','deliberate')['total']['delivered'],3)

    def test_duplicate_private_lead_and_symlink_cannot_leak(self):
        (self.folder/'duplicate').write_bytes(self.lead.read_bytes())
        self.exchange(code=1)
        (self.folder/'duplicate').unlink()
        if os.name=='posix':
            self.lead.rename(self.base/'saved')
            self.lead.symlink_to(self.base/'saved')
            self.exchange(code=1)
        self.assertFalse(self.calls())

    def test_deliberate_preview_and_execute_with_expected_digest_do_not_read_environment_during_preview(self):
        self.config['members']['North']['env_file']=str(self.base/'private.env')
        self.write_config()
        p=self.exchange('--dry-run')
        self.assertTrue(p['assignments'][0]['interaction']['channel'])
        (self.base/'private.env').write_text('TEST_KEY=offline\n')
        result=self.exchange('--expect',p['fingerprint'])
        self.assertEqual(result['plan']['fingerprint'],p['fingerprint'])

    def test_failed_first_child_does_not_hide_successful_peer_or_trigger_paid_second_round(self):
        self.add_fake('South',body='import sys;sys.exit(3)')
        d=self.exchange('--rounds','2',code=2)
        self.assertEqual(len(self.calls()),2)
        self.assertTrue(d['rounds'][0]['responses'][0]['card'])
        self.assertIn('incomplete',d['rounds'][0]['responses'][1]['gaps'])
        self.assertEqual(self.request('deliberate','summary')['incomplete'],1)
        self.assertEqual(self.request('deliberate','show',d['id'])['status'],'incomplete')

    def test_malformed_decision_path_is_a_cli_error(self):
        d=self.exchange()
        p=self.cli('deliberate','decide',d['id'],'--file',str(self.base))
        self.assertNotEqual(p.returncode,0)
        self.assertNotIn('Traceback',p.stderr)

    def test_round_two_strips_known_attribution_and_unrequested_fields(self):
        self.add_fake('North',body=(FAKE % 'red').replace("evidence='scope.txt'",
                     "evidence='North Claude scope.txt', scratch='NEVER-FORWARD'"))
        d=self.exchange('--rounds','2')
        for item in d['rounds'][1]['responses']:
            prompt=(self.base/'runs'/item['run_id']/'prompt.txt').read_text(encoding='utf-8')
            for marker in ('North','NEVER-FORWARD','Claude'):
                self.assertNotIn(marker,prompt)

    def test_cross_input_drops_reported_model_and_private_copy_path_without_changing_words(self):
        body=(FAKE % 'red').replace("evidence='scope.txt'",
            "evidence='North Northern SkyModel-27 ' + str(Path.cwd())").replace(
            'total_cost_usd=0.02','model="SkyModel-27",total_cost_usd=0.02')
        self.add_fake('North',body=body)
        d=self.exchange('--rounds','2')
        rid=d['rounds'][1]['responses'][0]['run_id']
        prompt=(self.base/'runs'/rid/'prompt.txt').read_text(encoding='utf-8')
        shared=prompt.split('[交叉质疑]')[-1]
        self.assertIn('Northern',shared)
        self.assertNotIn('SkyModel-27',shared)
        self.assertNotIn(d['id'],shared)

    def test_claims_with_unavailable_cost_never_show_a_cost_per_new_idea(self):
        self.add_fake('South',body=(FAKE % 'blue').replace(',total_cost_usd=0.02',''))
        self.exchange()
        stats=self.request('deliberate','summary')
        self.assertEqual(stats['cost_coverage'],[1,2])
        self.assertIsNone(stats['cost_per_new_usd'])

    def test_new_round_refuses_an_altered_source_snapshot(self):
        import ac_batch
        execute=ac_batch._execute
        def tamper(request,api,redactor):
            result=execute(request,api,redactor)
            (self.base/'batches'/result['id']/'snapshot'/'scope.txt').write_text('changed')
            return result
        with patch.dict(os.environ,self.env), patch.object(ac_batch,'_execute',side_effect=tamper):
            with self.assertRaises(cast.Fail):
                cast.batch(self.args[1:]+['--rounds','2','--json'])
        self.assertEqual(len(self.calls()),2)


class Decisions(DiscussionCase):
    def setUp(self):
        super().setUp()
        self.data=self.exchange()
        self.uid=self.data['id']
        runs=[r['run_id'] for r in self.data['rounds'][0]['responses']]
        self.doc=dict(discussion_id=self.uid, fingerprint=self.data['plan']['fingerprint'],
                      conclusion='delay release', changed=True, reason='measured migration cost',
                      findings=[dict(id='F1',sources=runs,issue='migration too expensive',
                              kind='correction',dissent=True,verdict='confirmed',action='adopt',
                              evidence='benchmark 8s vs budget 3s',reason='exceeds budget')],
                      predictions=[dict(id='P1',finding='F1',claim='slow migration',
                              criterion='time exceeds 3s',due=date.today().isoformat())])

    def write(self,command,doc,code=0):
        path=self.base/'entry.json'
        path.write_text(json.dumps(doc))
        extra=['--lead-file',str(self.lead)] if command=='decide' else []
        return self.request('deliberate',command,self.uid,'--file',str(path),*extra,code=code)

    def stats(self):
        return self.request('deliberate','summary')

    def test_committed_opinion_and_all_contributions_must_be_accounted_for(self):
        self.lead.write_text('changed opinion')
        self.write('decide',self.doc,code=1)
        self.lead.write_text('PRIVATE-LEAD')
        row=self.doc['findings'][0]
        for change in (dict(sources=['missing']),dict(sources=row['sources'][:1]),
                       dict(reason=''),dict(evidence=''),dict(verdict='unknown',action='reject')):
            self.write('decide',dict(self.doc,findings=[dict(row,**change)]),code=1)
        self.assertEqual(self.stats()['decided'],0)
        result=self.write('decide',self.doc)
        self.assertNotIn('PRIVATE-LEAD',json.dumps(result))
        self.assertEqual(result,self.write('decide',self.doc))
        self.write('decide',dict(self.doc,conclusion='bury dissent'),code=1)
        stats=self.stats()
        self.assertEqual(stats['verified_dissent'],[1,1])
        self.assertEqual(stats['assumption_corrections'],[1,1])
        self.assertEqual(stats['confirmed_new'],1)
        self.assertAlmostEqual(stats['cost_per_new_usd'],.04)
        self.assertEqual(stats['improvement'],[0,0])
        self.assertEqual(len(self.calls()),2)

    def test_validation_is_separate_from_adoption_and_forecasts_are_not_immediate_credit(self):
        data=self.write('decide',self.doc)
        self.assertEqual(self.stats()['forecast_accuracy'],[0,0])
        for kind,target,outcome in [('prediction','P1','supported'),('impact','decision','worse'),
                                    ('blind_spot','late','confirmed')]:
            obs=dict(discussion_id=self.uid, decision_digest=data['decision_digest'],kind=kind,
                     target=target,outcome=outcome,evidence='repeatable measurement')
            self.write('observe',dict(obs,decision_digest='wrong'),code=1)
            seen=self.write('observe',obs)
            self.assertEqual(seen,self.write('observe',obs))
        stats=self.stats()
        self.assertEqual(stats['forecast_accuracy'],[1,1])
        self.assertEqual(stats['improvement'],[0,1])
        self.assertEqual(stats['blind_spots'],1)
        self.assertEqual(len(self.calls()),2)

    def test_early_prediction_and_repeated_evidence_are_refused_but_dissent_can_reopen(self):
        self.doc['predictions'][0]['due']=(date.today()+timedelta(days=60)).isoformat()
        self.doc['findings'][0].update(action='reject',verdict='refuted')
        data=self.write('decide',self.doc)
        obs=dict(discussion_id=self.uid,decision_digest=data['decision_digest'],
                 kind='prediction',target='P1',outcome='supported',evidence='observed')
        self.write('observe',obs,code=1)
        self.assertEqual(self.stats()['verified_dissent'],[0,1])
        old=self.doc['findings'][0]['evidence']
        obs.update(kind='recheck',target='F1',outcome='confirmed',evidence=old)
        self.write('observe',obs,code=1)
        current=self.write('observe',dict(obs,evidence='new larger data set'))
        self.assertEqual(current['decision']['findings'][0]['verdict'],'refuted')
        self.assertEqual(self.stats()['verified_dissent'],[1,1])
        self.assertEqual(self.stats()['rejected_confirmed'],1)

    def test_without_lead_baseline_no_credit_for_correcting_lead(self):
        d=self.request('batch','deliberate',str(self.folder),'another task','--to','North,South')
        self.doc.update(discussion_id=d['id'], fingerprint=d['plan']['fingerprint'])
        row=self.doc['findings'][0]
        row['sources']=[r['run_id'] for r in d['rounds'][0]['responses']]
        path=self.base/'missing.json'
        args=['deliberate','decide',d['id'],'--file',str(path)]
        path.write_text(json.dumps(self.doc))
        self.request(*args,code=1)
        self.doc.update(changed=None)
        row.update(kind='alternative',dissent=None)
        path.write_text(json.dumps(self.doc))
        self.request(*args)
        stats=self.stats()
        self.assertEqual(stats['verified_dissent'],[0,0])
        self.assertEqual(stats['confirmed_new'],0)
        self.assertEqual(stats['confirmed_alternatives'],1)
        self.assertIsNone(stats['cost_per_new_usd'])
