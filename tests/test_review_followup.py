"""Never silently use the batch copy as evidence for a subsequent fix."""
import json
import subprocess
from pathlib import Path
from test_reliability import LocalCase

ECHO = '''import json, sys
from pathlib import Path
print(json.dumps({"session_id":"example","result":Path("source").read_text()+"::"+sys.stdin.read()}))
'''


class ReviewFollowupTests(LocalCase):
    def setUp(self):
        super().setUp()
        self.add_fake('one', body=ECHO)
        self.source = self.folder / 'source'
        self.source.write_text('original')

    def batch_child(self):
        p = self.cli('batch','review',str(self.folder),'inspect','--material',str(self.source),'--to','one','--json')
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)['children'][0]

    def test_batch_resume_requires_explicit_snapshot_and_labels_it(self):
        child = self.batch_child()
        self.source.write_text('fix-after-review')
        args = ('resume',child['run_id'],'verify','--json')
        for flags in ([], ['--force'], ['--diff','HEAD'], ['--original-snapshot','--diff','HEAD']):
            p = self.cli(*args,*flags)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn('批次', p.stderr)
        direct = self.cli('run','review',child['folder'],'verify','--resume','one:example')
        self.assertNotEqual(direct.returncode, 0)
        self.assertEqual(len(list((self.base/'runs').glob('*/record.json'))), 1)
        p = self.cli(*args,'--original-snapshot')
        self.assertEqual(p.returncode, 0, p.stderr)
        record = json.loads(p.stdout)
        self.assertEqual(record['review_scope'], 'original_batch_copy')
        self.assertIn('原批次副本', record['result']['answer'])
        self.assertNotIn('No changes in the requested scope', record['result']['answer'])
        self.assertNotIn('fix-after-review',record['result']['answer'])
        self.assertIn('原批次副本', self.cli('result',record['id']).stdout)
        self.assertEqual(self.source.read_text(), 'fix-after-review')

    def test_original_copy_changed_refuses_another_call(self):
        child = self.batch_child()
        (Path(child['folder'])/'source').write_text('different')
        p = self.cli('resume',child['run_id'],'clarify','--original-snapshot')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('副本已变化', p.stderr)
        self.assertEqual(len(list((self.base/'runs').glob('*/record.json'))), 1)

    def test_regular_resume_can_explicitly_review_current_diff(self):
        def git(*args):
            subprocess.run(['git','-c','user.name=test','-c','user.email=test@example.invalid',*args],
                           cwd=self.folder, check=True,capture_output=True)
        git('init');git('add','source');git('commit','-m','base')
        self.source.write_text('first change\n')
        p = self.cli('run','review',str(self.folder),'inspect','--to','one','--json')
        rid = json.loads(p.stdout)['id']
        self.source.write_text('latest fix\n')
        args = ('resume',rid,'verify','--diff','HEAD','--json')
        preview = self.cli(*args,'--dry-run')
        self.assertEqual(preview.returncode,0,preview.stderr)
        desc = json.loads(preview.stdout)
        p = self.cli(*args,'--expect',desc['fingerprint'])
        self.assertEqual(p.returncode,0,p.stderr)
        record=json.loads(p.stdout)
        self.assertIn('+latest fix',record['result']['answer'])
        self.assertEqual(record['review_scope'],'current_materials')
        self.assertEqual(record['round'],2)

    def test_regular_resume_with_material_and_without_diff_marked_separately(self):
        start = self.cli('run','review',str(self.folder),'inspect','--to','one',
                         '--material',str(self.source),'--json')
        rid = json.loads(start.stdout)['id']
        args = ('resume',rid,'clarify','--json')
        preview = self.cli(*args,'--dry-run')
        self.assertEqual(json.loads(preview.stdout)['request']['review_scope'], 'discussion_only')
        self.source.write_text('updated')
        p = self.cli(*args,'--material',str(self.source))
        self.assertEqual(p.returncode, 0, p.stderr)
        record=json.loads(p.stdout)
        self.assertIn('+updated',record['result']['answer'])
        self.assertEqual(record['review_scope'], 'current_materials')

    def test_non_batch_cannot_request_frozen_copy(self):
        p = self.cli('run','ask',str(self.folder),'inspect','--to','one','--json')
        rid = json.loads(p.stdout)['id']
        rejected = self.cli('resume',rid,'discuss','--original-snapshot')
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(len(list((self.base/'runs').glob('*/record.json'))), 1)

    def test_read_only_batches_without_automatic_git_diff_still_use_a_copy(self):
        for scene in ('check','ask'):
            with self.subTest(scene=scene):
                self.add_fake(scene, body=ECHO)
                self.source.write_text('first version')
                args = ('--material',str(self.source)) if scene == 'check' else ()
                p = self.cli('batch', scene, str(self.folder), 'inspect', '--to',scene,'--json',*args)
                self.assertEqual(p.returncode,0,p.stderr)
                rid = json.loads(p.stdout)['children'][0]['run_id']
                self.source.write_text('replacement')
                follow = ('resume', rid, 'clarify', '--json')
                rejected = self.cli(*follow)
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn('--original-snapshot', rejected.stderr)
                reply = self.cli(*follow,'--original-snapshot')
                self.assertEqual(reply.returncode,0,reply.stderr)
                record=json.loads(reply.stdout)
                self.assertEqual(record['review_scope'],'original_batch_copy')
                self.assertIn('原批次副本',record['result']['answer'])
                self.assertNotIn('对方已按上一轮清单改了方案',record['result']['answer'])

    def test_original_discussion_cannot_erase_material_omissions(self):
        self.source.write_bytes(b'raw\x00')
        child = self.batch_child()
        args = ('resume',child['run_id'],'clarify','--original-snapshot','--json')
        preview = self.cli(*args,'--dry-run')
        self.assertEqual(preview.returncode,0,preview.stderr)
        desc = json.loads(preview.stdout)
        self.assertFalse(desc['materials_complete'])
        p = self.cli(*args,'--expect',desc['fingerprint'])
        self.assertEqual(p.returncode,0,p.stderr)
        record = json.loads(p.stdout)
        self.assertFalse(record['materials_complete'])
        self.assertEqual(record['review_origin']['run_id'],child['run_id'])
        self.assertEqual(record['review_origin']['omission_count'],1)
        self.assertIn('原批次材料不完整',record['result']['answer'])
        self.assertIn('原批次材料不完整',self.cli('result',record['id']).stdout)
