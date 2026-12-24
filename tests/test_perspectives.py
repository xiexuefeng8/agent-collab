"""Public CLI tests with disposable offline assistants."""
import json

from test_reliability import LocalCase


class Perspectives(LocalCase):
    def setUp(self):
        super().setUp()
        self.add_fake('first')
        self.add_fake('next')

    def invoke(self, *args, ok=True):
        p = self.cli(*args, '--json')
        if not ok:
            self.assertNotEqual(p.returncode, 0, p.stdout)
            return p.stderr
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def prompt(self, rid):
        return (self.base/'runs'/rid/'prompt.txt').read_text(encoding='utf-8')

    def test_preview_binds_perspective_and_records_policy_in_actual_runs_and_followups(self):
        args = ['ask',str(self.folder),'evaluate', '--to','first']
        plan = self.invoke('preview',*args,'--perspective','strategy')
        self.assertEqual(plan['request']['perspective'],'strategy')
        self.assertTrue(plan['request']['judgment_digest'])
        self.invoke('run',*args,'--perspective','cost','--expect',plan['fingerprint'],ok=False)
        self.assertFalse((self.base/'runs').exists())
        run = self.invoke('run',*args,'--perspective','strategy','--expect',plan['fingerprint'])
        self.assertIn('一年',self.prompt(run['id']))
        self.assertEqual(run['perspective'],'strategy')
        reply = self.invoke('resume',run['id'],'reconsider')
        self.assertIn('反证',self.prompt(reply['id']))
        self.assertIn('附和',self.prompt(reply['id']))

    def test_default_group_plan_sends_distinct_lenses_on_same_material(self):
        self.invoke('batch','plan',str(self.folder),'architecture','--to','first,next',
                    '--perspectives','cost,cost',ok=False)
        result = self.invoke('batch','plan',str(self.folder),'architecture','--to','first,next')
        a,b = result['children']
        self.assertEqual(a['input_digest'],b['input_digest'])
        self.assertNotEqual(a.get('perspective'), b.get('perspective'))
        self.assertNotEqual(a['judgment_digest'], b['judgment_digest'])
        self.assertIn('architecture',{a['perspective'],b['perspective']})
        for child in (a,b):
            prompt = self.prompt(child['run_id'])
            self.assertIn('反证',prompt)
            self.assertIn(child['perspective'],prompt)
        self.assertEqual(len(list((self.base/'runs').iterdir())),2)

    def test_explicit_assignment_and_shared_control(self):
        args = ['batch','ask',str(self.folder),'question','--to','next,first']
        result = self.invoke(*args,'--perspectives','strategy,user')
        self.assertEqual([c['perspective'] for c in result['children']], ['strategy','user'])
        control = self.invoke(*args,'--perspectives','shared')
        self.assertTrue(all(c['perspective'] is None for c in control['children']))
        self.assertEqual(len({c['judgment_digest'] for c in control['children']}),1)
        self.invoke(*args,'--perspectives','user',ok=False)
        self.invoke(*args,'--perspectives','user,missing',ok=False)

    def test_mandatory_rules_reach_work_and_review_without_changing_scope(self):
        src = self.folder/'demo.py'
        src.write_text('sample')
        for scene,flags in [('work',[]),('review',['--diff','none','--material',str(src)])]:
            row=self.invoke('run',scene,str(self.folder),'test','--to','first',*flags)
            self.assertEqual(row['write'],scene=='work')
            self.assertIn('附和',self.prompt(row['id']))
            self.assertIn('反证',self.prompt(row['id']))
        self.invoke('batch','review',str(self.folder),'test','--to','first,next',
                    '--perspectives','strategy,user','--diff','none','--material',str(src),ok=False)
