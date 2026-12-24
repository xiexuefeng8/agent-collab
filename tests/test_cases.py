"""Offline public CLI contracts for source-bound review."""
from pathlib import Path
import json
import os
import subprocess
import sys
import uuid
from unittest.mock import patch

from test_reliability import LocalCase, ROOT, cast
import ac_cases
import ac_case_driver


ISSUE = '1'*32
ANSWER = '''from pathlib import Path
import os, json
assert 'AGENT_COLLAB_DISPATCH' not in os.environ
text = Path("split.py").read_text()
if text == "before":
    reply = {"claims":[{"location":"split.py:1","severity":"high","summary":"overlap"}]}
else:
    reply = {"claims":[],"verifications":[{"issue_id":"%s","prediction":"fixed","evidence":text}]}
print(json.dumps({"result":json.dumps(reply)}))
''' % ISSUE


class Cases(LocalCase):
    def setUp(self):
        super().setUp()
        self.src = self.folder/'split.py'
        self.src.write_text('before')
        self.task = self.base/'task.md'
        self.task.write_text('Check cutoff date')
        self.add_fake('A', body=ANSWER)
        self.add_fake('B', body=ANSWER)
        data = self.cmd('create', str(self.folder), '--task-file', str(self.task))
        self.cid = data['case_id']

    def cmd(self, *args, code=0):
        result = self.cli('case', *args, '--json')
        self.assertEqual(result.returncode, code, result.stderr+result.stdout[:600])
        return json.loads(result.stdout)

    def plan(self, *args, members='A,B'):
        return self.cmd('preview', self.cid, '--to', members, '--diff', 'none',
                        '--material', str(self.src), *args)

    def invoke(self, plan, code=0):
        return self.cmd('run', self.cid, '--plan', plan['plan_id'], '--expect',
                        plan['plan_digest'], code=code)

    def decide(self, data, change):
        doc = dict(schema='case-decisions/v1', case_id=self.cid, request_id=uuid.uuid4().hex, changes=[change])
        path = self.base/'decisions.json'
        path.write_text(json.dumps(doc))
        args = ['decide',self.cid,'--file',str(path),'--if-rev',str(data['revision'])]
        out = self.cmd(*args)
        self.assertEqual(out['revision'], data['revision']+1)
        self.assertEqual(self.cmd(*args), out)
        return out

    def review(self):
        first = self.plan()
        self.assertEqual(first['model_calls'],0)
        self.assertFalse((self.base/'runs').exists())
        self.assertEqual(first['plan_digest'], self.plan()['plan_digest'])
        result = self.invoke(first)
        self.assertEqual(result['live_source'],'same')
        self.assertTrue(self.invoke(first)['replayed'])
        self.assertEqual(len(list((self.base/'runs').iterdir())),2)
        rnd = result['rounds'][0]
        self.assertEqual(len(result['claims']),2)
        self.assertTrue(all(a['delivered'] and a['parsed'] for a in rnd['attempts']))
        self.assertEqual(len({a['prompt_sha256'] for a in rnd['attempts']}),2)
        self.assertEqual(rnd['source_digest'],first['source_digest'])
        return result

    def test_acp_review_only_uses_text_after_last_tool(self):
        for name, first, final in [('A','checking',None), ('B','{"claims":[]}',None),
                                   ('C','checking','{"claims":[]}')]:
            updates = [dict(sessionUpdate='agent_message_chunk',content=dict(type='text',text=first)),
                       dict(sessionUpdate='tool_call',kind='read',toolCallId='1')]
            if final:
                updates.append(dict(sessionUpdate='agent_message_chunk',content=dict(type='text',text=final)))
            body = """import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get('method')
    result = {}
    if method == 'initialize':
        result = {'agentCapabilities':{}}
    elif method == 'session/new':
        result = {'sessionId':'s'}
    elif method == 'session/prompt':
        for update in %r:
            print(json.dumps({'method':'session/update','params':{'update':update}}),flush=True)
        result = {'stopReason':'end_turn'}
    print(json.dumps({'id':msg['id'],'result':result}),flush=True)
""" % updates
            self.add_fake(name, 'acp', body=body)
        result = self.invoke(self.plan(members='A,B,C'), code=2)
        a,b,c = result['rounds'][0]['attempts']
        for attempt in (a,b):
            self.assertFalse(attempt['delivered'])
            self.assertTrue(attempt['retryable'])
            self.assertEqual(attempt['claim_ids'],[])
            run = json.loads((self.base/'runs'/attempt['run_id']/'record.json').read_text())
            self.assertTrue(run['result']['answer'])
            self.assertIsNone(run['result']['final_answer'])
        self.assertEqual((c['delivered'],c['parse_status']), (True,'no_findings'))
        built = json.loads(self.cli('eval','build','--json').stdout)
        self.assertFalse(built['index_errors'])
        report = json.loads(self.cli('eval','compare','--baseline','B','--add','C','--json').stdout)
        self.assertEqual(report['paired_cases'],[])
        self.assertEqual(report['delivery']['delivered'],1)

    def test_failed_verification_slot_cannot_hide_a_false_fixed_on_retry(self):
        first = self.invoke(self.plan(members='A'))
        proof = [dict(source_digest=first['rounds'][0]['source_digest'],location='split.py:1',
                      method='test', observed='fails')]
        confirmed = self.decide(first,dict(issue_id=ISSUE,claim_ids=list(first['claims']),
                                root_cause='overlap',validity='confirmed',action='fix',evidence=proof))
        self.decide(confirmed,dict(issue_id=ISSUE,repair='boundary change',evidence=proof))
        self.src.write_text('after')
        self.add_fake('A',body='import sys; sys.exit(1)')
        self.invoke(self.plan('--verify',ISSUE,members='A'),code=2)
        self.add_fake('A',body=ANSWER)
        retry = self.invoke(self.plan('--retry',members='A'))
        proof[0].update(source_digest=retry['rounds'][1]['source_digest'])
        self.decide(retry,dict(issue_id=ISSUE,verification='still_open',evidence=proof))
        self.assertFalse(json.loads(self.cli('eval','build','--json').stdout)['index_errors'])
        q = json.loads(self.cli('eval','summary','--json').stdout)['verification']
        self.assertEqual(q['false_fixed'],[1,1])
        self.assertEqual(q['unverified'],0)
        self.assertEqual(q['agreed_over_labeled_predictions'],[0,1])

    def test_explain_retains_manual_claim_links_without_pairing_partial_answers(self):
        for name,code in (('A',0),('B',1)):
            self.add_fake(name,body='import json,sys;print(json.dumps({"result":"1. [中] split.py:1 issue"}));sys.exit(%d)' % code)
        first = self.invoke(self.plan(),code=2)
        proof = [dict(source_digest=first['rounds'][0]['source_digest'],location='split.py:1',
                      method='test',observed='fails')]
        self.decide(first,dict(issue_id=ISSUE,claim_ids=list(first['claims']),root_cause='boundary',
                               validity='confirmed',action='undecided',evidence=proof))
        self.assertFalse(json.loads(self.cli('eval','build','--json').stdout)['index_errors'])
        for opts in ([],['--issue',ISSUE]):
            detail = json.loads(self.cli('eval','explain','--case',self.cid,*opts,'--json').stdout)
            links = {c['claim_id']:c['issue_id'] for a in detail['rounds'][0]['attempts'] for c in a['claims']}
            self.assertEqual(links,{key:ISSUE for key in first['claims']})
            self.assertEqual(len(links),2)
        report = json.loads(self.cli('eval','compare','--baseline','A','--add','B','--json').stdout)
        self.assertIn('unparsed',report['excluded'][self.cid])
        self.assertEqual(report['delivery']['quality']['confirmed'],0)

    def test_two_fresh_rounds_decisions_protection_and_archive(self):
        data = self.review()
        s1 = data['rounds'][0]['source_digest']
        proof = [dict(source_digest=s1, location='split.py:1', method='test', observed='fails')]
        data = self.decide(data,dict(issue_id=ISSUE,claim_ids=list(data['claims']),root_cause='overlap',
                                     validity='confirmed',action='fix',severity='high',evidence=proof))
        self.assertNotEqual(self.cli('case','close',self.cid,'--if-rev',str(data['revision'])).returncode,0)
        data = self.decide(data,dict(issue_id=ISSUE,repair='exclude first day',evidence=proof))
        stale = self.cli('case','preview',self.cid,'--to','A','--verify',ISSUE,'--diff','none','--material',str(self.src))
        self.assertNotEqual(stale.returncode,0)
        self.src.write_text('after')
        plan = self.plan('--verify',ISSUE)
        self.assertNotEqual(s1, plan['source_digest'])
        self.assertEqual(plan['changes'][0]['path'],'split.py')
        out = self.invoke(plan)
        self.assertEqual(out['issues'][ISSUE]['verification'],'ready')
        self.assertEqual([v['prediction'] for v in out['verifications']],['fixed','fixed'])
        for item in out['rounds'][1]['attempts']:
            folder = self.base/'runs'/item['run_id']
            prompt = (folder/'prompt.txt').read_text()
            self.assertIn('exclude first day',prompt)
            self.assertIn('after',prompt)
            self.assertIsNone(json.loads((folder/'record.json').read_text())['resume_session'])
        proof[0].update(source_digest=plan['source_digest'], observed='passes')
        out = self.decide(out,dict(issue_id=ISSUE,verification='verified',evidence=proof))
        self.assertEqual([v['independent_label'] for v in out['verifications']],['fixed','fixed'])
        self.assertFalse(out['gaps'])
        self.src.write_text('drift')
        self.assertNotEqual(self.cli('case','close',self.cid,'--if-rev',str(out['revision'])).returncode,0)
        self.src.write_text('after')
        out = self.cmd('close',self.cid,'--if-rev',str(out['revision']))
        self.assertEqual(out['status'],'closed_verified')
        with patch.dict(os.environ,self.env):
            history = ac_cases.load_case(cast,self.cid,as_of=data['updated_at'])
            self.assertEqual(len(history['rounds']),1)
        def prune():
            p = self.cli('prune','--keep','0','--days','0')
            self.assertEqual(p.returncode,0,p.stderr)
            return json.loads(p.stdout)
        self.assertEqual(prune(),{'removed':[],'removed_batches':[]})
        archived = self.cmd('archive',self.cid,'--if-rev',str(out['revision']))
        self.assertTrue(archived['archived_at'])
        removed = prune()
        self.assertEqual(len(removed['removed_batches']),2)
        self.assertEqual(len(removed['removed']),4)
        self.assertEqual(self.cmd('show',self.cid)['issues'],out['issues'])

    def test_changes_after_preview_do_not_launch(self):
        plan = self.plan()
        args = ['case','run',self.cid,'--plan',plan['plan_id'],'--expect',plan['plan_digest']]
        self.src.write_text('other')
        self.assertIn('stale_plan',self.cli(*args).stderr)
        self.src.write_text('before')
        self.task.write_text('new question')
        self.assertIn('stale_plan',self.cli(*args).stderr)
        self.task.write_text('Check cutoff date')
        self.config['members']['A']['model']='changed'
        self.write_config()
        self.assertIn('stale_plan',self.cli(*args).stderr)
        self.assertFalse((self.base/'runs').exists())
        self.assertEqual(self.cmd('show',self.cid)['rounds'],[])

    def test_retry_blocked_before_preview_or_run_keeps_original_attempt(self):
        self.env['AGENT_CAST_RETRY_COOLDOWN'] = '300'
        backend = self.add_fake('A', body='import sys; sys.exit("network error")')
        self.config['members']['A']['limits'] = {'daily_calls':2}
        self.write_config()
        first = self.invoke(self.plan(members='A'), code=2)
        self.assertTrue(first['rounds'][0]['attempts'][0]['retryable'])
        args = ('case','preview',self.cid,'--to','A','--diff','none','--material',str(self.src),'--retry')
        blocked = self.cli(*args)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn('冷却', blocked.stderr)
        with patch.dict(os.environ, self.env):
            state = cast.load_state()
            state['failed'].clear()
            cast.save_state(state)
            plan = self.plan('--retry', members='A')
            state['paused'] = {'A':{'until':None}}
            cast.save_state(state)
            blocked = self.cli('case','run',self.cid,'--plan',plan['plan_id'],'--expect',plan['plan_digest'])
            self.assertIn('暂停', blocked.stderr)
            state['paused'].clear()
            day = next(iter(state['budgets'].values()))
            day['A']['calls'] = 2
            cast.save_state(state)
            self.assertIn('本地每日调用次数上限', self.cli(*args).stderr)
            day['A']['calls'] = 1
            cast.save_state(state)
        self.assertEqual(self.cmd('show',self.cid)['rounds'], first['rounds'])
        backend.write_text(ANSWER)
        last = self.invoke(self.plan('--retry',members='A'))['rounds'][0]['attempts']
        self.assertEqual(len(last), 2)
        self.assertTrue(last[-1]['delivered'])

    def test_new_pause_while_queued_leaves_proven_unstarted_retryable_run(self):
        import ac_batch
        self.add_fake('A', body='import sys; sys.exit(7)')
        self.invoke(self.plan(members='A'), code=2)
        self.add_fake('A', body=ANSWER)
        plan = self.plan('--retry', members='A')
        execute = ac_batch._execute
        def pause_then_dispatch(*args):
            state = cast.load_state()
            state['paused'] = {'A':{'until':None}}
            cast.save_state(state)
            return execute(*args)
        with patch.dict(os.environ, self.env), patch.object(ac_batch,'_execute',side_effect=pause_then_dispatch):
            case, _ = ac_case_driver.run_plan(cast,self.cid,plan['plan_id'],plan['plan_digest'],None)
            last = case['rounds'][0]['attempts'][-1]
            self.assertIs(last['backend_started'], False)
            self.assertTrue(last['retryable'])
            run = cast.run_store().read(last['run_id'])
            self.assertEqual(run['error']['category'], 'paused')
            self.assertTrue(run['change_check_complete'])
            state = cast.load_state()
            self.assertEqual(next(iter(state['budgets'].values()))['A']['calls'], 1)
            state['paused'].clear()
            cast.save_state(state)
        retried = self.invoke(self.plan('--retry',members='A'))
        self.assertTrue(retried['rounds'][0]['attempts'][-1]['delivered'])

    def test_retry_preserves_slot_and_first_failure(self):
        self.add_fake('B',body='import sys;sys.exit(7)')
        self.add_fake('C',body='import sys;sys.exit(7)')
        data = self.invoke(self.plan(members='A,B,C'),code=2)
        before = data['rounds'][0]['attempts']
        self.assertTrue(before[1]['retryable'])
        self.add_fake('B',body=ANSWER)
        out = self.invoke(self.plan('--retry',members='B'))
        group = out['rounds'][0]
        self.assertEqual(group['status'],'partial_failure')
        after = group['attempts']
        self.assertEqual(before,after[:3])
        self.assertTrue(after[3]['delivered'])
        self.assertEqual(after[3]['slot_id'],before[1]['slot_id'])
        self.assertEqual(after[3]['attempt_no'],2)
        self.assertNotEqual(after[3]['batch_id'],before[1]['batch_id'])
        self.assertNotEqual(self.cli('case','preview',self.cid,'--to','B','--retry').returncode,0)

    def test_damaged_history_prevents_pruning_and_dispatch(self):
        plan=self.plan()
        event=self.base/'cases'/self.cid/'events'/'00000001.json'
        payload=json.loads(event.read_text())
        payload['set']['status']='closed_verified'
        event.write_text(json.dumps(payload))
        self.assertNotEqual(self.cli('case','run',self.cid,'--plan',plan['plan_id'],'--expect',plan['plan_digest']).returncode,0)
        self.assertIn('error',self.cmd('list')['cases'][0])
        self.assertFalse((self.base/'runs').exists())

    def test_two_simultaneous_run_requests_dispatch_only_once(self):
        plan=self.plan(members='A')
        args=[sys.executable,str(ROOT/'cast.py'),'case','run',self.cid,'--json',
              '--plan',plan['plan_id'],'--expect',plan['plan_digest']]
        procs=[subprocess.Popen(args,env=self.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
               for _ in range(2)]
        results=[p.communicate(timeout=20) for p in procs]
        self.assertEqual([p.returncode for p in procs],[0,0],str(results)[:1300])
        self.assertEqual(sorted(json.loads(out)['replayed'] for out,err in results),[False,True])
        self.assertEqual(len(list((self.base/'runs').iterdir())),1)

    def test_preview_only_does_not_read_private_environment_or_create_a_run(self):
        self.config['members']['A']['env_file']=str(self.base/'absent.env')
        self.write_config()
        self.assertEqual(self.plan()['max_calls'],2)
        self.assertFalse((self.base/'batches').exists())
        self.assertFalse((self.base/'runs').exists())

    def test_copy_limits_enforced_before_dispatch(self):
        self.config['batch']={'max_copy_bytes':50}
        self.write_config()
        p=self.cli('case','preview',self.cid,'--to','A','--diff','none','--material',str(self.src))
        self.assertNotEqual(p.returncode,0)
        self.assertFalse((self.base/'batches').exists())

    def test_reconcile_after_parent_interrupted_never_replays(self):
        plan = self.plan(members='A')
        with patch.dict(os.environ,self.env):
            import ac_batch
            real = ac_batch._execute
            def interrupt(*args):
                real(*args)
                raise KeyboardInterrupt()
            with patch.object(ac_batch,'_execute',side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                ac_case_driver.run_plan(cast,self.cid,plan['plan_id'],plan['plan_digest'],None)
            self.assertTrue(ac_cases.load_case(cast,self.cid)['active'])
            with patch.object(ac_batch,'_known_dead',return_value=True):
                result=ac_case_driver.finish(cast,self.cid)
            self.assertIsNone(result['active'])
            self.assertTrue(result['rounds'][0]['attempts'][0]['delivered'])
            self.assertTrue(self.invoke(plan)['replayed'])
        self.assertEqual(len(list((self.base/'runs').iterdir())),1)
