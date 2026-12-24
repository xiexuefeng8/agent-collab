"""Offline tests for batch output completion and safe failure diagnostics."""
import json
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

from test_reliability import LocalCase, ROOT
from test_batch import ENTRY
import ac_batch
from ac_runs import Redactor


class CaptureTests(LocalCase):
    def test_every_split_of_a_known_value_is_redacted_before_writing(self):
        value = 'capture-marker-923856'
        redactor = Redactor({'WRAPPER_API_KEY': value})
        for split in range(1, len(value)):
            with self.subTest(split=split):
                path = self.base / str(split)
                reader, writer = os.pipe()
                capture = ac_batch._Capture(os.fdopen(reader, 'rb'), path, 4096, redactor)
                try:
                    os.write(writer, value[:split].encode())
                    # Don't let the OS combine the two writes into one read.
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        with capture.lock:
                            if len(capture.raw) >= split:
                                break
                        time.sleep(.005)
                    else:
                        self.fail('first chunk was never consumed')
                    self.assertEqual(path.read_bytes(), b'')
                    os.write(writer, value[split:].encode() + b'\n')
                finally:
                    os.close(writer)
                    capture.thread.join(5)
                self.assertFalse(capture.thread.is_alive())
                self.assertIsNone(capture.error)
                self.assertEqual(path.read_bytes(), b'[REDACTED]\n')

    def test_shared_grace_accepts_late_eof_on_either_stream(self):
        # Both readers finish after the old first one-second wait.
        readers, writers = [], []
        for name in ('stdout', 'stderr'):
            reader, writer = os.pipe()
            writers.append(writer)
            readers.append(ac_batch._Capture(os.fdopen(reader, 'rb'), self.base/name, 4096))
        process = SimpleNamespace(returncode=0, stdout=None, stderr=None)
        owned = dict(process=process, captures=readers, deadline=time.monotonic()+10)
        record = dict(status='succeeded', identity={'member':'one'}, folder=str(self.folder))
        api = SimpleNamespace(run_store=lambda: SimpleNamespace(read=lambda rid: record))
        child = dict(member='one', run_id='a'*32, folder=str(self.folder))
        timer = threading.Timer(1.3, lambda: [os.close(fd) for fd in writers])
        timer.start()
        try:
            ac_batch._finish_child(api, child, owned)
        finally:
            timer.join()
            for capture in readers:
                capture.thread.join(5)
        self.assertEqual(child['status'], 'succeeded', child['output'])
        self.assertEqual(child['output']['capture_errors'], [])

    def run_batch(self, injection):
        self.add_fake('one')
        entry = ENTRY.replace('try:\n', injection + '\ntry:\n')
        return subprocess.run([sys.executable, '-c', entry, str(ROOT), 'ask', str(self.folder),
                               'task', '--to', 'one', '--json'], env=self.env,
                              text=True, capture_output=True, timeout=20)

    def test_unfinished_stderr_never_enters_record_cli_or_replay(self):
        secret = 'synthetic-private-fragment' + '-remaining-bytes'
        self.env['WRAPPER_API_KEY'] = secret
        wrapper = self.base/'wrapper.py'
        wrapper.write_text("import os\nos.write(2, os.environ['WRAPPER_API_KEY'][:26].encode())\n")
        # Force the second read to stall after the prefix is buffered. No orphan processes.
        result = self.run_batch(f'''import ac_batch, os, time
cast.__file__ = {str(wrapper)!r}
ac_batch.CAPTURE_GRACE_SECONDS = .2
real_read = os.read
def late_eof(fd, n):
    data = real_read(fd, n)
    if not data and fd == getattr(late_eof, 'delayed', None):
        time.sleep(2)
    if data == os.environ['WRAPPER_API_KEY'][:26].encode():
        late_eof.delayed = fd
    return data
os.read = late_eof''')
        self.assertEqual(result.returncode, 2)
        data = json.loads(result.stdout)
        child = data['children'][0]
        self.assertEqual(child['status'], 'failed')
        record = self.base/'batches'/data['id']/'record.json'
        for text in (result.stdout, result.stderr, record.read_text(encoding='utf-8')):
            self.assertNotIn(secret[:26], text)
        self.assertEqual(child['output']['capture_errors'], ['stderr:timeout'])
        for action in ('status', 'result'):
            replay = self.cli('batch', action, data['id'])
            self.assertEqual(replay.returncode, 0)
            self.assertNotIn(secret[:26], replay.stdout + replay.stderr)
            self.assertIn('stderr:timeout', replay.stderr)

    def test_write_failure_stays_guarded_with_safe_stream_diagnostic(self):
        result = self.run_batch('''import ac_batch
original = ac_batch.secure_file
def deny_capture(path):
    if str(path).endswith('child-0.stdout'):
        raise PermissionError('synthetic-sensitive-error-detail')
    return original(path)
ac_batch.secure_file = deny_capture''')
        self.assertEqual(result.returncode, 2)
        child = json.loads(result.stdout)['children'][0]
        self.assertIn('stdout:storage', result.stderr)
        self.assertNotIn('synthetic-sensitive-error-detail', result.stdout + result.stderr)
        self.assertEqual(child['output']['capture_errors'], ['stdout:storage'])

    def test_capture_timeout_overrides_success_and_keeps_run_id(self):
        result = self.run_batch('''import ac_batch, time
ac_batch.CAPTURE_GRACE_SECONDS = .2
original = ac_batch._Capture.text
def slow(self, limit=None):
    if limit is None and self.path.name.endswith('.stdout'):
        time.sleep(2)
    return original(self, limit)
ac_batch._Capture.text = slow''')
        self.assertEqual(result.returncode, 2)
        child = json.loads(result.stdout)['children'][0]
        self.assertEqual(child['status'], 'guard_failed')
        self.assertEqual(child['error']['category'], 'capture')
        self.assertTrue(child['run_id'])
        self.assertEqual(child['output']['capture_errors'], ['stdout:timeout'])
        self.assertIn('stdout:timeout', result.stderr)

    def test_issue_summary_does_not_echo_legacy_capture_errors(self):
        messages = []
        record = {'children': [
            {'member': 'one', 'status': 'guard_failed',
             'output': {'capture_errors': ['stderr:timeout sensitive-detail']}},
            {'member': 'two', 'status': 'guard_failed', 'output': {'capture_errors': []}},
        ]}
        ac_batch._report_issues(SimpleNamespace(say=messages.append), record)
        self.assertNotIn('sensitive-detail', messages[0])
        self.assertIn('one=guard_failed（日志收集异常）', messages[0])
        self.assertIn('two=guard_failed（子任务检查未通过）', messages[0])
