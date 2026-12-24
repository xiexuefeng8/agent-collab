"""Batch orchestration contracts; every backend is a local fake CLI."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import uuid

from test_reliability import LocalCase, ROOT


ENTRY = '''import sys
sys.path.insert(0, sys.argv.pop(1))
import cast
from ac_batch import batch_command
try:
    batch_command(sys.argv[1:], cast)
except cast.Fail as error:
    print(str(error), file=sys.stderr)
    sys.exit(error.code)
'''


class BatchTests(LocalCase):
    def command(self, *args):
        return [sys.executable, str(ROOT/'cast.py'), 'batch', *args]

    def batch(self, *args):
        return subprocess.run(self.command(*args), env=self.env, text=True,
                              capture_output=True, timeout=25)

    def start(self, *args):
        process = subprocess.Popen(self.command(*args), env=self.env, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def cleanup():
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
        self.addCleanup(cleanup)
        return process

    def await_path(self, pattern):
        end = time.monotonic()+8
        while time.monotonic() < end:
            paths = list(self.base.glob(pattern))
            if paths:
                return paths
            time.sleep(.03)
        self.fail('Timed out waiting for '+pattern)

    def test_mixed_results_keep_real_child_run_ids_and_partial_answer(self):
        self.add_fake('good')
        self.add_fake('bad', body='import json,sys;print(json.dumps({"result":"partial evidence"}));sys.exit(7)')
        result = self.batch('ask', str(self.folder), 'original task', '--to', 'good,bad', '--json')
        self.assertEqual(result.returncode, 2, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data['schema_version'], 1)
        self.assertEqual(data['status'], 'partial_failure')
        self.assertEqual(data['original_task'], 'original task')
        self.assertEqual([c['status'] for c in data['children']], ['succeeded', 'failed'])
        self.assertEqual(data['children'][1]['result']['answer'], 'partial evidence')
        for child in data['children']:
            record = json.loads((self.base/'runs'/child['run_id']/'record.json').read_text())
            self.assertEqual(record['identity']['member'], child['member'])
            self.assertEqual(record['status'], child['status'])
        self.assertEqual(data['assessment']['disagreements'], 'unassessed')
        self.assertEqual(data['assessment']['unchecked_scope'], 'unassessed')
        status = self.batch('status', data['id'])
        self.assertEqual(json.loads(status.stdout)['status'], 'partial_failure')
        self.assertEqual(json.loads(self.batch('result', data['id']).stdout)['children'], data['children'])

    def test_invalid_arguments_never_copy_or_call(self):
        self.add_fake('one')
        for tail in (['--to', 'one,one'], ['--to', 'one,missing'], ['--to', ',one'],
                     ['--to', 'one', '--parallel', '0'], ['--to', 'one', '--account-parallel', 'x'],
                     ['--to', 'one', '--parallel', '2', '--parallel', '3'],
                     ['--to', 'one', '--wat'], ['--to', 'one', '--effort', 'unknown'],
                     ['--to', 'one', '--effort', ''],
                     ['--to', 'one', '--resume', 'old'], ['--to', 'one', '--dry-run'],
                     ['--to', 'one', '--material-bundle', 'caller-bundle.json']):
            with self.subTest(tail=tail):
                result = self.batch('ask', str(self.folder), 'task', *tail)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.base/'batches').exists())
                self.assertFalse((self.base/'runs').exists())

    def test_write_children_have_identical_independent_input_and_original_stays_untouched(self):
        (self.folder/'input.txt').write_text('original')
        (self.folder/'binary').write_bytes(b'\x00\xff\x80')
        (self.folder/'binary').chmod(0o751)
        body = '''import json,os
from pathlib import Path
text=Path('input.txt').read_text()
mode=Path('binary').stat().st_mode & 0o777
Path('input.txt').write_text('changed')
print(json.dumps({'result':json.dumps({'input':text,'binary':Path('binary').read_bytes().hex(),'mode':mode})}))
'''
        self.add_fake('one', body=body)
        self.add_fake('two', body=body)
        result = self.batch('work', str(self.folder), 'change input', '--to', 'one,two', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        copies = [Path(c['folder']) for c in data['children']]
        self.assertNotEqual(copies[0], copies[1])
        self.assertEqual((self.folder/'input.txt').read_text(), 'original')
        for child in data['children']:
            expected_mode = 0o751 if os.name == 'posix' else (self.folder/'binary').stat().st_mode & 0o777
            self.assertEqual(json.loads(child['result']['answer']), {'input':'original','binary':'00ff80','mode':expected_mode})
            self.assertEqual((Path(child['folder'])/'input.txt').read_text(), 'changed')
            self.assertEqual(child['input_digest'], data['snapshot']['digest'])

    def test_late_source_changes_cannot_change_later_child_input(self):
        (self.folder/'input.txt').write_text('frozen')
        self.add_fake('one', body='from pathlib import Path;import json;Path('+repr(str(self.folder/'input.txt'))+').write_text("outside edit");print(json.dumps({"result":Path("input.txt").read_text()}))')
        self.add_fake('two', body='from pathlib import Path;import json;print(json.dumps({"result":Path("input.txt").read_text()}))')
        result = self.batch('ask', str(self.folder), 'task', '--to', 'one,two', '--parallel', '1', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual([c['result']['answer'] for c in data['children']], ['frozen','frozen'])
        self.assertEqual((self.folder/'input.txt').read_text(), 'outside edit')

    def test_windows_junctions_are_omitted_including_in_tree_targets(self):
        if os.name != 'nt':
            self.skipTest('native Windows junctions')
        import ac_batch
        inner = self.folder / 'data'
        inner.mkdir()
        (inner / 'file').write_bytes(b'copy once')
        link = self.folder / 'alias'
        command = Path(os.environ['SystemRoot']) / 'System32' / 'cmd.exe'
        subprocess.run([str(command), '/d', '/c', 'mklink', '/J', str(link), str(inner)],
                       capture_output=True, check=True, timeout=15)
        try:
            snap = ac_batch._tree(self.folder, self.base / 'copy')
            self.assertIn('alias', [o['path'] for o in snap['omissions']])
            self.assertFalse((self.base / 'copy' / 'alias').exists())
            self.assertEqual((self.base / 'copy' / 'data' / 'file').read_bytes(), b'copy once')
        finally:
            link.rmdir()

    def test_snapshot_omissions_are_explicit_and_external_symlinks_not_followed(self):
        for directory in ('node_modules', '__pycache__', '.cache'):
            (self.folder/directory).mkdir()
            (self.folder/directory/'secret').write_text('excluded')
        (self.base/'outside').write_text('must not copy')
        try:
            (self.folder/'escape').symlink_to(self.base/'outside')
        except OSError:
            self.skipTest('Symlink creation is unavailable')
        self.add_fake('one')
        result = self.batch('ask', str(self.folder), 'task', '--to', 'one', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        copy = Path(data['children'][0]['folder'])
        for name in ('node_modules', '__pycache__', '.cache', 'escape'):
            self.assertFalse((copy/name).exists())
        self.assertEqual({x['path'] for x in data['snapshot']['manifest']['omissions']}, {'node_modules','__pycache__','.cache','escape'})

    def interval_fake(self, name, account=None):
        output = self.base/(name+'.interval.json')
        self.add_fake(name, body='import json,time;from pathlib import Path;start=time.time();time.sleep(.35);Path('+repr(str(output))+').write_text(json.dumps([start,time.time()]));print(json.dumps({"result":"ok"}))')
        if account:
            self.config['members'][name]['account_label']=account
            self.write_config()
        return output

    def test_same_account_members_queue_despite_available_parallel_slot(self):
        a = self.interval_fake('one', 'shared')
        b = self.interval_fake('two', 'shared')
        result = self.batch('ask', str(self.folder), 'task', '--to', 'one,two', '--parallel', '2', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        first,second = sorted([json.loads(a.read_text()), json.loads(b.read_text())])
        self.assertGreaterEqual(second[0], first[1])

    def test_global_limit_is_shared_between_batches(self):
        a = self.interval_fake('one')
        b = self.interval_fake('two')
        self.config['concurrency']={'total':1, 'per_account':1}
        self.write_config()
        first = self.start('ask', str(self.folder), 'task', '--to', 'one', '--json')
        second = self.start('ask', str(self.folder), 'task', '--to', 'two', '--json')
        for process in (first,second):
            out,err = process.communicate(timeout=15)
            self.assertEqual(process.returncode, 0, err+'\n'+out)
        a,b = sorted([json.loads(a.read_text()),json.loads(b.read_text())])
        self.assertGreaterEqual(b[0], a[1])

    def test_cancel_stops_running_and_pending_members_and_releases_leases(self):
        marker = self.base/'started'
        self.add_fake('one', body='import time;from pathlib import Path;Path('+repr(str(marker))+').touch();time.sleep(20)')
        self.add_fake('two', body='from pathlib import Path;Path('+repr(str(self.base/'unexpected'))+').touch()')
        process = self.start('ask', str(self.folder), 'task', '--to', 'one,two', '--parallel', '1', '--json')
        self.await_path('started')
        record = self.await_path('batches/*/record.json')[0]
        response = self.batch('cancel', record.parent.name)
        self.assertEqual(response.returncode, 0, response.stderr)
        out,err = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 130, err)
        data = json.loads(out)
        self.assertEqual(data['status'], 'cancelled')
        self.assertEqual([c['status'] for c in data['children']], ['cancelled','cancelled'])
        self.assertIsNone(data['children'][1]['run_id'])
        self.assertFalse((self.base/'unexpected').exists())
        self.assertEqual(json.loads((self.base/'coordination'/'leases.json').read_text())['leases'], [])

    def test_git_review_material_is_frozen_before_children_enter_non_git_copies(self):
        def git(*args):
            subprocess.run(['git','-C',str(self.folder),*args], check=True, capture_output=True)
        git('init')
        git('config','user.name','Batch Test')
        git('config','user.email','batch@example.test')
        (self.folder/'code.py').write_text('before\n')
        git('add','code.py')
        git('commit','-m','initial')
        (self.folder/'code.py').write_text('after\n')
        self.add_fake('one', body='import sys,json;print(json.dumps({"result":sys.stdin.read()}))')
        result = self.batch('review', str(self.folder), 'review this', '--to', 'one', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        child = data['children'][0]
        lines = child['result']['answer'].splitlines()
        self.assertIn('-before', lines)
        self.assertIn('+after', lines)
        self.assertNotIn('+-before', lines)
        self.assertNotIn('++after', lines)
        run = json.loads((self.base/'runs'/child['run_id']/'record.json').read_text())
        self.assertEqual(run['material_manifest'], data['snapshot']['material_manifest'])
        self.assertEqual(run['material_fingerprint'], data['snapshot']['material_fingerprint'])
        self.assertFalse((Path(child['folder'])/'.git').exists())

    def test_near_limit_review_reaches_child_without_rendered_diff_omission(self):
        line = 'review-marker-0123456789abcdef\n'
        count = (8 * 1024 * 1024 - 2048) // (len(line) + 1)
        (self.folder/'review.txt').write_bytes(line.encode('utf-8') * count)
        self.add_fake('one', body='import sys,json\n'
            'prompt=sys.stdin.read()\n'
            'print(json.dumps({"result":str(prompt.count("\\n+review-marker-"))}))\n')
        result = self.batch('review', str(self.folder), 'review this', '--to', 'one',
                            '--material', str(self.folder/'review.txt'), '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        child = data['children'][0]
        self.assertEqual(child['result']['answer'], str(count))
        self.assertEqual(child['evidence']['material_manifest']['omissions'], [])

    def test_serialized_review_bundle_counts_against_snapshot_and_aggregate_limits(self):
        (self.folder/'review.txt').write_text('small review\n', encoding='utf-8')
        self.add_fake('one')
        for limits in ({'max_snapshot_bytes': 256}, {'max_copy_bytes': 512}):
            with self.subTest(limits=limits):
                self.config['batch'] = limits
                self.write_config()
                result = self.batch('review', str(self.folder), 'review this', '--to', 'one',
                                    '--material', str(self.folder/'review.txt'), '--json')
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn('aggregate copy byte limit exceeded', result.stderr)
                self.assertFalse((self.base/'batches').exists())
                self.assertFalse((self.base/'runs').exists())

    def test_batch_bundle_keeps_exact_task_file_bytes(self):
        material = self.folder/'review.txt'
        material.write_text('small review\n', encoding='utf-8')
        self.add_fake('one')
        task = '\ufeffreview this\r\nsecond line\nthird line'
        result = self.batch('review', str(self.folder), task, '--to', 'one',
                            '--material', str(material), '--json')
        self.assertEqual(result.returncode, 0, result.stderr+'\n'+result.stdout)
        data = json.loads(result.stdout)
        self.assertEqual(data['children'][0]['evidence']['material_fingerprint'],
                         data['snapshot']['material_fingerprint'])

    def test_distinct_accounts_really_overlap_within_parallel_limit(self):
        a = self.interval_fake('one')
        b = self.interval_fake('two')
        result = self.batch('ask', str(self.folder), 'task', '--to', 'one,two', '--parallel', '2', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        a,b = json.loads(a.read_text()),json.loads(b.read_text())
        self.assertLess(max(a[0],b[0]), min(a[1],b[1]))

    def test_old_heartbeat_does_not_reclaim_live_owner_and_queue_has_deadline(self):
        from ac_batch import ConcurrencyLeases
        self.add_fake('one')
        self.config['concurrency']={'total':1, 'queue_timeout_seconds':.15}
        self.write_config()
        leases = ConcurrencyLeases(self.base, total=1)
        nonce = leases.acquire('occupied', 'a'*32)
        self.addCleanup(lambda: leases.release(nonce))
        path = self.base/'coordination'/'leases.json'
        data = json.loads(path.read_text())
        data['leases'][0]['at'] = 0
        path.write_text(json.dumps(data))
        result = self.batch('ask', str(self.folder), 'task', '--to', 'one', '--json')
        self.assertEqual(result.returncode, 2, result.stderr)
        child = json.loads(result.stdout)['children'][0]
        self.assertEqual(child['status'], 'queue_timed_out')
        self.assertIsNone(child['run_id'])
        self.assertFalse((self.base/'runs').exists())
        self.assertEqual(json.loads(path.read_text())['leases'][0]['nonce'], nonce)

    def test_dead_owner_leases_are_reclaimed_without_signalling(self):
        from ac_batch import ConcurrencyLeases
        child = subprocess.Popen([sys.executable,'-c','pass'])
        child.wait(timeout=5)
        leases = ConcurrencyLeases(self.base, total=1)
        (self.base/'coordination'/'leases.json').write_text(json.dumps({'schema_version':1,'leases':[
            {'owner_pid':child.pid,'nonce':'old','account':'one','at':time.time()}]}))
        nonce = leases.acquire('one', 'a'*32)
        self.assertIsNotNone(nonce)
        leases.release(nonce)
        self.assertEqual(json.loads((self.base/'coordination'/'leases.json').read_text())['leases'], [])

    def test_copy_rejects_existing_and_overlapping_destinations(self):
        from ac_batch import _tree, _distinct
        (self.folder/'input.txt').write_text('unchanged')
        for destination in (self.folder, self.folder/'nested', self.base):
            with self.subTest(destination=destination), self.assertRaises(ValueError):
                _tree(self.folder, destination)
        other = self.base/'other'
        other.mkdir()
        with self.assertRaises(FileExistsError):
            _tree(self.folder, other)
        with self.assertRaises(ValueError):
            _distinct(self.folder, [other, other/'nested'])
        self.assertEqual((self.folder/'input.txt').read_text(), 'unchanged')

    def test_child_capture_is_bounded_and_marks_truncation(self):
        from ac_batch import _Capture
        process = subprocess.Popen([sys.executable,'-c','import sys;sys.stdout.write("x"*100000)'], stdout=subprocess.PIPE)
        capture = _Capture(process.stdout, self.base/'capture', 1024)
        process.wait(timeout=5)
        capture.thread.join(timeout=2)
        self.assertFalse(capture.thread.is_alive())
        self.assertEqual((self.base/'capture').stat().st_size, 1024)
        self.assertTrue(capture.truncated)

    def test_corrupt_zero_exit_without_run_record_cannot_claim_success(self):
        self.add_fake('one')
        fake = self.base/'fake_entry.py'
        fake.write_text('print(\'{"status":"succeeded"}\')')
        entry = ENTRY.replace('try:\n', 'cast.__file__ = '+repr(str(fake))+'\ntry:\n')
        result = subprocess.run([sys.executable,'-c',entry,str(ROOT),
            'ask',str(self.folder),'task','--to','one','--json'],env=self.env,capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode, 2, result.stderr)
        child = json.loads(result.stdout)['children'][0]
        self.assertEqual(child['status'], 'failed')
        self.assertIsNone(child['run_id'])

    def test_status_reports_interrupted_owner_and_cancel_refuses_pid_signalling(self):
        self.add_fake('one')
        result = self.batch('ask', str(self.folder), 'task', '--to', 'one', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        exited = subprocess.Popen([sys.executable,'-c','pass'])
        exited.wait(timeout=5)
        data.update(status='running', owner_pid=exited.pid)
        data['children'][0]['status']='running'
        (self.base/'batches'/data['id']/'record.json').write_text(json.dumps(data))
        observed = json.loads(self.batch('status', data['id']).stdout)
        self.assertEqual(observed['status'], 'interrupted')
        self.assertEqual(observed['children'][0]['status'], 'interrupted')
        self.assertNotEqual(self.batch('cancel', data['id']).returncode, 0)

    def test_wrong_cancel_nonce_is_ignored(self):
        self.interval_fake('one')
        process = self.start('ask',str(self.folder),'task','--to','one','--json')
        record = self.await_path('batches/*/record.json')[0]
        (record.parent/'cancel.json').write_text(json.dumps({'nonce':'wrong'}))
        out,err = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, err)
        self.assertEqual(json.loads(out)['status'], 'succeeded')

    def test_snapshot_byte_limit_rejects_before_copy_or_calls(self):
        self.add_fake('one')
        (self.folder/'large').write_bytes(b'abcdefgh')
        self.config['batch']={'max_snapshot_bytes':4}
        self.write_config()
        result = self.batch('ask',str(self.folder),'task','--to','one','--json')
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.base/'batches').exists())
        self.assertFalse((self.base/'runs').exists())

    def test_total_copy_limit_accounts_for_snapshot_and_each_member(self):
        self.add_fake('one')
        self.add_fake('two')
        (self.folder/'large').write_bytes(b'abcdefgh')
        self.config['batch']={'max_copy_bytes':20}
        self.write_config()
        result = self.batch('ask',str(self.folder),'task','--to','one,two','--json')
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.base/'batches').exists())
        self.assertFalse((self.base/'runs').exists())

    def test_prepare_deadline_prevents_calls_when_capture_exceeds_budget(self):
        self.add_fake('one')
        self.config['batch']={'prepare_timeout_seconds':.000000001}
        self.write_config()
        result = self.batch('ask',str(self.folder),'task','--to','one','--json')
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.base/'runs').exists())

    def test_management_rejects_symlink_record(self):
        self.add_fake('one')
        result = self.batch('ask',str(self.folder),'task','--to','one','--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        record = self.base/'batches'/data['id']/'record.json'
        target = self.base/'other-record.json'
        record.rename(target)
        try:
            record.symlink_to(target)
        except OSError:
            self.skipTest('Symlink creation is unavailable')
        self.assertNotEqual(self.batch('status',data['id']).returncode, 0)

    def test_sigterm_owner_finishes_children_cooperatively_and_records_cancellation(self):
        if os.name != 'posix':
            self.skipTest('POSIX SIGTERM owner cleanup')
        marker = self.base/'started'
        self.add_fake('one',body='from pathlib import Path;import time;Path('+repr(str(marker))+').touch();time.sleep(20)')
        process = self.start('ask',str(self.folder),'task','--to','one','--json')
        self.await_path('started')
        process.send_signal(signal.SIGTERM)
        out,err = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 130, err)
        data = json.loads(out)
        self.assertEqual(data['status'],'cancelled')
        self.assertEqual(data['children'][0]['status'],'cancelled')
        self.assertFalse(data['children'][0]['forced_cleanup'])
        self.assertEqual(json.loads((self.base/'coordination'/'leases.json').read_text())['leases'], [])

    def test_failed_child_stop_preserves_its_live_lease_and_healthy_sibling(self):
        if os.name != 'posix':
            self.skipTest('Test uses POSIX owned process signals')
        marker = self.base/'stop-attempted'
        self.add_fake('stuck')
        self.add_fake('healthy', body=f'''import json,time
from pathlib import Path
marker=Path({str(marker)!r})
while not marker.exists():
    time.sleep(.02)
time.sleep(3.5)
print(json.dumps({{"result":"healthy answer"}}))
''')
        wrapper = self.base/'child-wrapper.py'
        wrapper.write_text(f'''import os,sys,time
if sys.argv[sys.argv.index('--to') + 1] == 'stuck':
    time.sleep(30)
else:
    os.execv(sys.executable,[sys.executable,{str(ROOT/'cast.py')!r},*sys.argv[1:]])
''')
        inject = f'''from pathlib import Path
from types import SimpleNamespace
import ac_batch, subprocess, time
cast.__file__ = {str(wrapper)!r}
real_spawn = subprocess.Popen
real_stop = ac_batch._stop_owned
stuck_children = []
early_deadline = []
def spawn(command, *args, **kwargs):
    process = real_spawn(command, *args, **kwargs)
    if len(command) > 1 and command[1] == cast.__file__ and 'stuck' in command:
        stuck_children.append(process)
        early_deadline.append(100)
    return process
def monotonic():
    return time.monotonic() - (early_deadline.pop() if early_deadline else 0)
def fail_stop(owned):
    if owned['process'] in stuck_children:
        Path({str(marker)!r}).touch()
        raise PermissionError('injected signal denial')
    real_stop(owned)
ac_batch.subprocess.Popen = spawn
ac_batch.time = SimpleNamespace(time=time.time, sleep=time.sleep, monotonic=monotonic)
ac_batch._stop_owned = fail_stop
'''
        cleanup = '''finally:
    for process in stuck_children:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=5)
'''
        result = subprocess.run([sys.executable, '-c', ENTRY.replace('try:\n', inject+'try:\n')+cleanup,
            str(ROOT), 'ask', str(self.folder), 'task', '--to', 'stuck,healthy', '--json'],
            env=dict(self.env, AGENT_CAST_TIMEOUT='1'), text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 2, result.stderr)
        data = json.loads(result.stdout)
        stuck, healthy = data['children']
        self.assertEqual(healthy['status'], 'succeeded', data)
        self.assertEqual(healthy['result']['answer'], 'healthy answer')
        self.assertEqual(stuck['status'], 'interrupted')
        self.assertTrue(any('injected signal denial' in error for error in data['cleanup_errors']))
        self.assertTrue(any('concurrency lease retained' in error for error in data['cleanup_errors']))
        lease, = json.loads((self.base/'coordination'/'leases.json').read_text())['leases']
        self.assertEqual(lease['batch_id'], data['id'])
        self.assertIsNotNone(lease['child_pid'])

    def test_failed_child_finalization_or_lease_release_preserves_healthy_sibling(self):
        for stage in ('finalization', 'lease release'):
            with self.subTest(stage=stage):
                marker = self.base/stage.replace(' ', '-')
                ready = marker.with_suffix('.ready')
                self.add_fake('fast', body=f'''import json,time
from pathlib import Path
ready=Path({str(ready)!r})
end=time.monotonic()+10
while not ready.exists() and time.monotonic()<end:
    time.sleep(.02)
print(json.dumps({{"result":"fast answer"}}))
''')
                self.add_fake('healthy', body=f'''import json,time
from pathlib import Path
marker=Path({str(marker)!r})
Path({str(ready)!r}).touch()
end=time.monotonic()+10
while not marker.exists() and time.monotonic()<end:
    time.sleep(.02)
time.sleep(.3)
print(json.dumps({{"result":"healthy answer" if marker.exists() else "fault did not happen"}}))
''')
                inject = f'''from pathlib import Path
import ac_batch
marker = Path({str(marker)!r})
real_finish = ac_batch._finish_child
real_release = ac_batch.ConcurrencyLeases.release
def finish(api, child, owned, *args, **kwargs):
    if child['member'] == 'fast':
        if {stage!r} == 'finalization':
            marker.touch()
            raise OSError('injected finalization failure')
        failed_nonces.add(owned['lease'])
    return real_finish(api, child, owned, *args, **kwargs)
def release(pool, nonce):
    if nonce in failed_nonces:
        failed_nonces.remove(nonce)
        marker.touch()
        raise OSError('injected lease release failure')
    return real_release(pool, nonce)
failed_nonces = set()
ac_batch._finish_child = finish
ac_batch.ConcurrencyLeases.release = release
'''
                result = subprocess.run([sys.executable, '-c', ENTRY.replace('try:\n', inject+'try:\n'),
                    str(ROOT), 'ask', str(self.folder), 'task', '--to', 'fast,healthy', '--json'],
                    env=self.env, text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 2, result.stderr)
                data = json.loads(result.stdout)
                fast, healthy = data['children']
                self.assertEqual(healthy['status'], 'succeeded', str(healthy['error']))
                self.assertEqual(healthy['result']['answer'], 'healthy answer')
                self.assertEqual(fast['status'], 'interrupted' if stage == 'finalization' else 'succeeded')
                self.assertTrue(any(f'injected {stage} failure' in error for error in data['cleanup_errors']))
                leases = json.loads((self.base/'coordination'/'leases.json').read_text())['leases']
                self.assertEqual(leases, [])

    def test_generated_review_file_does_not_consume_user_source_scan_limit(self):
        self.add_fake('one')
        material = self.folder/'review.txt'
        material.write_text('explicit review material')
        result = self.batch('review',str(self.folder),'task','--to','one','--material',str(material),
                            '--max-scan-files','1','--json')
        self.assertEqual(result.returncode, 0, result.stderr+'\n'+result.stdout)
        self.assertEqual(json.loads(result.stdout)['children'][0]['status'],'succeeded')

    def test_cross_batch_account_cap_queues_even_when_total_slots_are_free(self):
        a = self.interval_fake('one','shared')
        b = self.interval_fake('two','shared')
        first = self.start('ask',str(self.folder),'task','--to','one','--json')
        second = self.start('ask',str(self.folder),'task','--to','two','--json')
        for process in (first,second):
            out,err = process.communicate(timeout=15)
            self.assertEqual(process.returncode,0,err+'\n'+out)
        a,b = sorted([json.loads(a.read_text()),json.loads(b.read_text())])
        self.assertGreaterEqual(b[0],a[1])

    def test_private_metadata_permissions_and_original_modes_are_separate(self):
        if os.name != 'posix':
            self.skipTest('POSIX permission bits; Windows DACL verified by storage helper')
        self.add_fake('one')
        result = self.batch('ask',str(self.folder),'task','--to','one','--json')
        self.assertEqual(result.returncode,0,result.stderr)
        data = json.loads(result.stdout)
        directory = self.base/'batches'/data['id']
        for folder in (directory,directory.parent,self.base/'coordination'):
            self.assertEqual(folder.stat().st_mode & 0o077,0)
        for path in (directory/'record.json',directory/'task.txt',directory/'child-0.stdout',
                     directory/'child-0.stderr',self.base/'coordination'/'leases.json',self.base/'coordination'/'leases.lock'):
            self.assertEqual(path.stat().st_mode & 0o077,0)

    def test_invalid_timeout_configuration_rejected_before_copy_or_child(self):
        self.add_fake('one')
        self.env['AGENT_CAST_TIMEOUT']='nan'
        result = self.batch('ask',str(self.folder),'task','--to','one','--json')
        self.assertNotEqual(result.returncode,0)
        self.assertFalse((self.base/'batches').exists())
        self.assertFalse((self.base/'runs').exists())

    def test_batch_redacts_host_config_and_env_file_secrets_without_changing_child_task(self):
        markers = ['host-marker-91827', 'config-marker-46812', 'file-marker-37281']
        self.env['FAKE_API_KEY'] = markers[0]
        env_file = self.base/'member.env'
        env_file.write_text('PROVIDER_TOKEN='+markers[2]+'\n')
        env_file.chmod(0o600)
        self.add_fake('one',body='import sys,os,json;prompt=sys.stdin.read();print(json.dumps({"result":str(all(os.environ[k] in prompt for k in ["FAKE_API_KEY","CONFIG_SECRET","PROVIDER_TOKEN"]))}))')
        self.config['members']['one'].update(env_file=str(env_file), env={'set':{'CONFIG_SECRET':markers[1]}})
        self.write_config()
        result = self.batch('ask',str(self.folder),'check exact text '+' '.join(markers),'--to','one','--json')
        self.assertEqual(result.returncode,0,result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data['children'][0]['result']['answer'],'True')
        for marker in markers:
            self.assertNotIn(marker,result.stdout)
            self.assertNotIn(marker,result.stderr)
        self.assertIn('[REDACTED]',data['original_task'])
        for path in (self.base/'batches').rglob('*'):
            if path.is_file():
                for marker in markers:
                    self.assertNotIn(marker.encode(),path.read_bytes(),str(path))
        for action in ('status','result'):
            output = self.batch(action,data['id'])
            self.assertEqual(output.returncode,0,output.stderr)
            for marker in markers:
                self.assertNotIn(marker,output.stdout)

    def test_batch_capture_redacts_raw_wrapper_output_split_across_reads(self):
        marker = 'capture-marker-923856'
        self.env['WRAPPER_API_KEY'] = marker
        self.add_fake('one')
        wrapper = self.base/'wrapper.py'
        # Windows execv can return control to the parent while cast.py still owns both pipes.
        wrapper.write_text('import os,sys,time,subprocess\nvalue=os.environ["WRAPPER_API_KEY"].encode()\n'
            'for fd in (1,2):\n os.write(fd,value[:7]);time.sleep(.04);os.write(fd,value[7:]+b"\\n")\n'
            'sys.exit(subprocess.call([sys.executable,'+repr(str(ROOT/'cast.py'))+',*sys.argv[1:]]))\n')
        entry = ENTRY.replace('try:\n','cast.__file__ = '+repr(str(wrapper))+'\ntry:\n')
        result = subprocess.run([sys.executable,'-c',entry,str(ROOT),
            'ask',str(self.folder),'task','--to','one','--json'],env=self.env,text=True,capture_output=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data['children'][0]['output']['capture_errors'], [])
        for stream in ('stdout','stderr'):
            path = Path(data['children'][0]['output'][stream])
            self.assertNotIn(marker,path.read_text())
            self.assertIn('[REDACTED]',path.read_text())

    def prune_fixture(self, status='cancelled', age_days=0):
        batch_id = uuid.uuid4().hex
        directory = self.base/'batches'/batch_id
        (directory/'children'/'0').mkdir(parents=True)
        (directory/'children'/'0'/'work.txt').write_text('retained work')
        (directory/'child-0.stdout').write_text('retained answer')
        exited = subprocess.Popen([sys.executable,'-c','pass'])
        exited.wait(timeout=5)
        data = {'schema_version':1,'id':batch_id,'status':status,'owner_pid':exited.pid,
            'started_at':time.time()-age_days*86400,'ended_at':time.time()-age_days*86400,
            'children':[{'member':'one','folder':str(directory/'children'/'0'),
                         'run_id':None,'status':'cancelled','exit_code':None,'result':None}]}
        (directory/'record.json').write_text(json.dumps(data))
        return directory,data

    def test_prune_removes_only_eligible_terminal_batches_by_count_and_age(self):
        oldest,_ = self.prune_fixture(age_days=40)
        middle,_ = self.prune_fixture(age_days=2)
        latest,_ = self.prune_fixture(age_days=0)
        for status in ('running','interrupted','unknown-future-status'):
            self.prune_fixture(status=status,age_days=90)
        result = self.batch('prune','--keep','1','--days','30')
        self.assertEqual(result.returncode,0,result.stderr)
        removed = json.loads(result.stdout)['removed']
        self.assertEqual(set(removed),{oldest.name,middle.name})
        self.assertFalse(oldest.exists())
        self.assertFalse(middle.exists())
        self.assertTrue(latest.exists())
        self.assertEqual(len(list((self.base/'batches').iterdir())),4)

    def test_prune_preserves_live_owner_child_and_lease_and_unknown_child_record(self):
        from ac_batch import ConcurrencyLeases
        live_owner,owner_data = self.prune_fixture()
        owner_data['owner_pid']=os.getpid()
        (live_owner/'record.json').write_text(json.dumps(owner_data))
        live_child,child_data = self.prune_fixture()
        run_id = uuid.uuid4().hex
        child_data['children'][0].update(run_id=run_id,status='succeeded')
        (live_child/'record.json').write_text(json.dumps(child_data))
        run_dir = self.base/'runs'/run_id
        run_dir.mkdir(parents=True)
        run_record = {'schema_version':1,'id':run_id,'status':'running','owner_pid':os.getpid(),
            'started_at':time.time(),'folder':str(live_child/'children'/'0'),'identity':{'member':'one'}}
        (run_dir/'record.json').write_text(json.dumps(run_record))
        leased,_ = self.prune_fixture()
        leases = ConcurrencyLeases(self.base)
        nonce = leases.acquire('one',leased.name)
        self.addCleanup(lambda:leases.release(nonce))
        missing,missing_data = self.prune_fixture()
        missing_data['children'][0].update(run_id=uuid.uuid4().hex,status='succeeded')
        (missing/'record.json').write_text(json.dumps(missing_data))
        result = self.batch('prune','--keep','0','--days','0')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['removed'],[])
        for directory in (live_owner,live_child,leased,missing):
            self.assertTrue((directory/'children'/'0'/'work.txt').exists())
        self.assertTrue((run_dir/'record.json').exists())

    def test_prune_refuses_unsafe_symlink_trees_and_preserves_external_target(self):
        directory,_ = self.prune_fixture()
        outside = self.base/'outside'
        outside.mkdir()
        (outside/'sentinel').write_text('keep')
        try:
            (directory/'children'/'0'/'escape').symlink_to(outside,target_is_directory=True)
            (self.base/'batches'/uuid.uuid4().hex).symlink_to(outside,target_is_directory=True)
        except OSError:
            self.skipTest('Symlink creation is unavailable')
        result = self.batch('prune','--keep','0','--days','0')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['removed'],[])
        self.assertEqual((outside/'sentinel').read_text(),'keep')
        self.assertTrue(directory.exists())

    def test_windows_prune_read_only_detached_file(self):
        if os.name != 'nt':
            self.skipTest('Windows read-only attributes')
        directory, data = self.prune_fixture()
        target = directory/'children'/'0'/'work.txt'
        target.chmod(0o400)
        result = self.batch('prune', '--keep', '0', '--days', '0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['removed'], [data['id']])
        self.assertFalse(directory.exists())

    def test_prune_deletes_read_only_copies_without_changing_source(self):
        if os.name != 'posix':
            self.skipTest('POSIX read-only directory permissions')
        source = self.folder/'read-only'
        source.mkdir()
        (source/'input').write_text('source')
        source.chmod(0o555)
        self.addCleanup(source.chmod, 0o755)
        self.add_fake('one')
        result = self.batch('ask', str(self.folder), 'task', '--to', 'one', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        result = self.batch('prune', '--keep', '0', '--days', '0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['removed'], [data['id']])
        self.assertEqual(list((self.base/'batches').iterdir()), [])
        self.assertEqual(source.stat().st_mode & 0o777, 0o555)
        self.assertEqual((source/'input').read_text(), 'source')

    def test_non_descriptor_prune_recovers_read_only_tree_and_refuses_links(self):
        if os.name != 'posix' or os.geteuid() == 0:
            self.skipTest('Non-root POSIX directory permissions')
        directory, _ = self.prune_fixture()
        child = directory/'children'/'0'
        child.chmod(0o555)
        (directory/'children').chmod(0o555)
        unsafe, _ = self.prune_fixture()
        outside = self.base/'outside'
        outside.mkdir()
        outside.chmod(0o555)  # mkdir alone is subject to the process umask.
        self.addCleanup(outside.chmod, 0o755)
        (unsafe/'children'/'0'/'outside').symlink_to(outside, target_is_directory=True)
        inject = 'import ac_batch\nac_batch.PRUNE_DIR_FD = False\n'
        result = subprocess.run([sys.executable, '-c', ENTRY.replace('try:\n', inject+'try:\n'),
            str(ROOT), 'prune', '--keep', '0', '--days', '0'],
            env=self.env, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['removed'], [directory.name])
        self.assertTrue((unsafe/'children'/'0'/'outside').is_symlink())
        self.assertEqual(outside.stat().st_mode & 0o777, 0o555)

    def test_prune_does_not_follow_detached_root_replaced_by_link(self):
        if os.name != 'posix':
            self.skipTest('POSIX directory descriptor cleanup')
        directory, _ = self.prune_fixture()
        outside = self.base/'outside'
        outside.mkdir()
        (outside/'sentinel').write_text('keep')
        displaced = self.base/'displaced'
        inject = f'''from pathlib import Path
import ac_batch
original_plain_tree = ac_batch._plain_tree
def swap_after_validation(path):
    identity = original_plain_tree(path)
    if identity is not None and path.name.startswith('.pruning-'):
        path.rename(Path({str(displaced)!r}))
        path.symlink_to(Path({str(outside)!r}), target_is_directory=True)
    return identity
ac_batch._plain_tree = swap_after_validation
'''
        result = subprocess.run([sys.executable, '-c', ENTRY.replace('try:\n', inject+'try:\n'),
            str(ROOT), 'prune', '--keep', '0', '--days', '0'],
            env=self.env, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['removed'], [])
        self.assertTrue((displaced/'record.json').exists())
        self.assertFalse(directory.exists())
        self.assertTrue((outside/'sentinel').is_file())

    def test_prune_resumes_detached_cleanup_and_protects_evidence_until_then(self):
        self.add_fake('one')
        result = self.batch('ask', str(self.folder), 'task', '--to', 'one', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        run_id = data['children'][0]['run_id']
        run_record = self.base/'runs'/run_id/'record.json'
        # Emulate a finished child whose parent had not read its run ID yet.
        data['children'][0]['run_id'] = None
        (self.base/'batches'/data['id']/'record.json').write_text(json.dumps(data))
        inject = '''from pathlib import Path
import ac_batch
original_rmtree = ac_batch.shutil.rmtree
original_open = ac_batch.os.open
def fail_on_copy(path, *args, **kwargs):
    if Path(path).name == 'children' or Path(path).name.startswith('.pruning-'):
        raise PermissionError('injected interrupted copy cleanup')
    return original_rmtree(path, *args, **kwargs)
def fail_anchored_copy(path, *args, **kwargs):
    if path == 'children' and kwargs.get('dir_fd') is not None:
        raise PermissionError('injected interrupted copy cleanup')
    return original_open(path, *args, **kwargs)
ac_batch.shutil.rmtree = fail_on_copy
ac_batch.os.open = fail_anchored_copy
'''
        result = subprocess.run([sys.executable, '-c', ENTRY.replace('try:\n', inject+'try:\n'),
            str(ROOT), 'prune', '--keep', '0', '--days', '0'],
            env=self.env, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['removed'], [])
        detached, = list((self.base/'batches').glob('.pruning-*'))
        self.assertTrue((detached/'record.json').exists())
        self.assertTrue((detached/'children'/'0').exists())
        code = ('import sys;sys.path.insert(0,sys.argv[1]);import cast;'
                'from ac_batch import protected_run_ids;print(sorted(protected_run_ids(cast)))')
        protected = subprocess.run([sys.executable, '-c', code, str(ROOT)],
                                   env=self.env, text=True, capture_output=True, timeout=10)
        self.assertEqual(protected.returncode, 0, protected.stderr)
        self.assertIn(run_id, protected.stdout)
        self.assertTrue(run_record.exists())
        terminal = json.loads(run_record.read_text())
        active = dict(terminal, status='running', owner_pid=os.getpid(),
                      folder=str(detached/'children'/'0'))
        run_record.write_text(json.dumps(active))
        result = self.batch('prune', '--keep', '0', '--days', '0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['removed'], [])
        self.assertTrue((detached/'children'/'0').exists())
        run_record.write_text(json.dumps(terminal))
        result = self.cli('prune', '--keep', '0', '--days', '0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['removed_batches'], [data['id']])
        self.assertFalse(detached.exists())
        self.assertFalse(run_record.exists())

    def test_empty_detached_remnant_does_not_block_normal_prune(self):
        self.add_fake('one')
        run = self.cli('run', 'ask', str(self.folder), 'task', '--to', 'one', '--json')
        self.assertEqual(run.returncode, 0, run.stderr)
        run_directory, = (self.base/'runs').iterdir()
        detached = self.base/'batches'/('.pruning-'+uuid.uuid4().hex+'-'+uuid.uuid4().hex)
        detached.mkdir(parents=True)
        result = self.cli('prune', '--keep', '0', '--days', '0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(run_directory.exists())

    def test_recordless_legacy_remnant_preserves_related_run_during_normal_prune(self):
        self.add_fake('one')
        batch = self.batch('ask', str(self.folder), 'task', '--to', 'one', '--json')
        self.assertEqual(batch.returncode, 0, batch.stderr)
        data = json.loads(batch.stdout)
        related = self.base/'runs'/data['children'][0]['run_id']
        standalone = self.cli('run', 'ask', str(self.folder), 'other task', '--to', 'one', '--json')
        self.assertEqual(standalone.returncode, 0, standalone.stderr)
        unrelated, = [path for path in (self.base/'runs').iterdir() if path != related]
        directory = self.base/'batches'/data['id']
        detached = directory.with_name('.pruning-'+data['id']+'-'+uuid.uuid4().hex)
        directory.rename(detached)
        (detached/'record.json').unlink()
        result = self.cli('prune', '--keep', '0', '--days', '0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(detached.name, result.stderr)
        self.assertFalse(unrelated.exists())
        self.assertTrue((related/'record.json').exists())
        self.assertTrue((detached/'children'/'0').exists())

    def test_prune_keeps_normal_run_records_and_rejects_bad_arguments(self):
        self.add_fake('one')
        result = self.batch('ask',str(self.folder),'task','--to','one','--json')
        self.assertEqual(result.returncode,0,result.stderr)
        data = json.loads(result.stdout)
        directory = self.base/'batches'/data['id']
        for args in (['--keep','-1'],['--days','nan'],['--keep','0','--keep','1'],['--unknown']):
            invalid = self.batch('prune',*args)
            self.assertNotEqual(invalid.returncode,0)
            self.assertTrue(directory.exists())
        result = self.batch('prune','--keep','0','--days','0')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['removed'],[data['id']])
        self.assertFalse(directory.exists())
        self.assertTrue((self.base/'runs'/data['children'][0]['run_id']/'record.json').exists())

    def test_normal_prune_preserves_child_evidence_for_retained_interrupted_batch(self):
        self.add_fake('one')
        result = self.batch('ask',str(self.folder),'task','--to','one','--json')
        self.assertEqual(result.returncode,0,result.stderr)
        data = json.loads(result.stdout)
        data['status']='interrupted'
        record = self.base/'batches'/data['id']/'record.json'
        record.write_text(json.dumps(data))
        result = self.cli('prune','--keep','0','--days','0')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertTrue(record.exists())
        self.assertTrue((self.base/'runs'/data['children'][0]['run_id']/'record.json').exists())

    def test_protected_run_ids_fail_closed_on_unknown_batch_record(self):
        directory,data = self.prune_fixture()
        data['schema_version']=999
        (directory/'record.json').write_text(json.dumps(data))
        code = 'import sys;sys.path.insert(0,sys.argv[1]);import cast;from ac_batch import protected_run_ids;print(sorted(protected_run_ids(cast)))'
        result = subprocess.run([sys.executable,'-c',code,str(ROOT)],env=self.env,capture_output=True,text=True,timeout=10)
        self.assertNotEqual(result.returncode,0)
        self.assertTrue(directory.exists())

    def test_normal_prune_protects_finished_child_before_parent_records_its_id(self):
        self.add_fake('one')
        result = self.batch('ask',str(self.folder),'task','--to','one','--json')
        self.assertEqual(result.returncode,0,result.stderr)
        data = json.loads(result.stdout)
        run_id = data['children'][0]['run_id']
        data.update(status='running',owner_pid=os.getpid())
        data['children'][0].update(run_id=None,status='pending')
        (self.base/'batches'/data['id']/'record.json').write_text(json.dumps(data))
        result = self.cli('prune','--keep','0','--days','0')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertTrue((self.base/'runs'/run_id/'record.json').exists())

    def test_cancel_removes_transient_original_task_and_keeps_only_redacted_logs(self):
        marker = 'cancel-task-marker-496831'
        self.env['CANCEL_API_KEY']=marker
        self.add_fake('one',body='from pathlib import Path;import time;Path('+repr(str(self.base/'started'))+').touch();time.sleep(20)')
        process = self.start('ask',str(self.folder),'task '+marker,'--to','one','--json')
        self.await_path('started')
        record = self.await_path('batches/*/record.json')[0]
        response = self.batch('cancel',record.parent.name)
        self.assertEqual(response.returncode,0,response.stderr)
        out,err = process.communicate(timeout=10)
        self.assertEqual(process.returncode,130,err)
        self.assertNotIn(marker,out)
        self.assertFalse(list(record.parent.glob('.task-input-*')))
        for path in record.parent.rglob('*'):
            if path.is_file():
                self.assertNotIn(marker.encode(),path.read_bytes(),str(path))
