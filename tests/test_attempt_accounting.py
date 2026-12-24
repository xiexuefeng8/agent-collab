"""Offline launch accounting and result visibility at the public CLI."""
import json
from test_reliability import LocalCase


class AccountingTests(LocalCase):
    def setUp(self):
        super().setUp()
        self.add_fake('one')
        self.env['AGENT_CAST_RETRY_COOLDOWN'] = '300'
        self.config['members']['one']['limits'] = {'daily_calls': 1, 'daily_seconds': 20}
        self.write_config()

    def request(self, scene, *args):
        return self.cli('run', scene, str(self.folder), 'task', '--to', 'one', '--json', *args)

    def check_refund(self):
        state = json.loads((self.base / 'state.json').read_text())
        self.assertNotIn('one', state['failed'])
        budget = next(iter(state['budgets'].values()))['one']
        self.assertEqual(budget, {'calls': 0, 'reserved': {}, 'seconds': 0})
        retry = self.request('ask')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertTrue(json.loads(retry.stdout)['backend_started'])

    def test_local_scan_error_does_not_cool_down_or_count(self):
        for name in ('a', 'b'):
            (self.folder/name).write_text('x')
        res = self.request('ask', '--max-scan-files', '1')
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(json.loads(res.stdout)['error']['category'], 'incomplete_scan')
        self.check_refund()

    def test_preparation_failure_does_not_count(self):
        res = self.request('review')
        self.assertIn('没有待审改动', res.stderr)
        self.check_refund()

    def test_failed_record_creation_does_not_strand_reservation(self):
        marker = self.base / 'runs'
        marker.write_text('occupied')
        res = self.request('ask')
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn('Traceback', res.stderr)
        marker.unlink()
        self.check_refund()

    def test_missing_executable_is_not_a_launch(self):
        original = self.config['members']['one']['cmd']
        self.config['members']['one']['cmd'] = [str(self.base / 'missing')]
        self.write_config()
        res = self.request('ask')
        self.assertNotEqual(res.returncode, 0)
        self.config['members']['one']['cmd'] = original
        self.write_config()
        self.check_refund()

    def test_started_failure_is_counted_and_partial_answer_is_marked(self):
        self.add_fake('one', body='import json,sys;print(json.dumps({"result":"some evidence"}));sys.exit(3)')
        self.config['members']['one']['limits'] = {'daily_calls': 1}
        self.write_config()
        res = self.request('ask')
        info = json.loads(res.stdout)
        self.assertEqual(info['status'], 'failed')
        self.assertTrue(info['backend_started'])
        self.assertIn('backend_pid', info['progress'])
        text = self.cli('result', info['id']).stdout
        self.assertIn('failed', text)
        self.assertIn('部分', text)
        self.assertIn('some evidence', text)
        self.assertEqual(json.loads(self.cli('result', info['id'], '--json').stdout), info)
        self.assertIn('每日调用次数', self.request('ask', '--force').stderr)

    def test_omissions_visible_on_run_and_result(self):
        data = self.folder / 'raw'
        data.write_bytes(b'\x00')
        res = self.cli('run','review',str(self.folder),'inspect','--material',str(data),'--to','one')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('材料不完整', res.stdout)
        rid = next((self.base/'runs').iterdir()).name
        self.assertIn('材料不完整', self.cli('result',rid).stdout)
        self.assertFalse(json.loads(self.cli('result',rid,'--json').stdout)['materials_complete'])

    def test_local_git_error_does_not_cool_down_or_count(self):
        res = self.request('review', '--diff', 'HEAD~1..HEAD')
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(json.loads(res.stdout)['backend_started'])
        self.check_refund()

    def test_preview_refuses_dirty_work_before_reserving(self):
        import subprocess
        for cmd in (['init'], ['commit','--allow-empty','-m','base']):
            subprocess.run(['git','-c','user.name=test','-c','user.email=test@example.invalid',*cmd],
                           cwd=self.folder, check=True, capture_output=True)
        (self.folder/'draft').write_text('local')
        p = self.request('work','--dry-run')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('未提交改动', p.stderr)
        self.assertFalse((self.base/'runs').exists())
        failed=self.request('work')
        self.assertIn('未提交改动',failed.stderr)
        self.check_refund()
