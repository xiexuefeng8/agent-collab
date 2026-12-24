"""Process exit races seen with real macOS Node ACP servers."""
import errno
import os
import signal
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from test_reliability import cast


@unittest.skipIf(os.name == 'nt', 'POSIX process groups')
class ProcessCleanupTests(unittest.TestCase):
    def test_exit_confirmed_immediately_after_retry_window_is_not_a_failure(self):
        proc = Mock(pid=123456789)
        now = [0.0]
        probes = [0]
        def signal_group(pid, sig):
            if sig == 0:
                probes[0] += 1
                if probes[0] == 1:
                    raise PermissionError(errno.EPERM, 'exiting')
                raise ProcessLookupError(errno.ESRCH, 'exited')
        def advance(seconds):
            now[0] += .31
        with patch.object(cast.os, 'killpg', signal_group), \
             patch.object(cast.time, 'monotonic', lambda: now[0]), \
             patch.object(cast.time, 'sleep', advance):
            try:
                cast._terminate_process(proc)
            except cast.Fail as error:
                self.fail('Final exit should be rechecked: ' + str(error))
        self.assertEqual(probes[0], 2)

    def test_denied_final_kill_is_a_structured_cleanup_failure(self):
        proc = Mock(pid=123456789)
        def signal_group(pid, sig):
            if sig == signal.SIGKILL:
                raise PermissionError(errno.EPERM, 'denied')
        with patch.object(cast.os, 'killpg', signal_group):
            try:
                cast._terminate_process(proc)
            except Exception as error:
                self.assertIsInstance(error, cast.Fail)
                self.assertEqual(error.category, 'cleanup')
            else:
                self.fail('Denied kill must not be reported as cleanup success')

    def test_transient_permission_error_waits_for_confirmed_group_exit(self):
        proc = subprocess.Popen(
            [sys.executable, '-u', '-c',
             'import time; print("ready"); time.sleep(30)'],
            stdout=subprocess.PIPE, text=True, start_new_session=True)
        real_killpg = os.killpg
        injected = False

        def killpg(pid, sig):
            nonlocal injected
            if sig == 0 and not injected:
                injected = True
                raise PermissionError(errno.EPERM, 'process is exiting')
            return real_killpg(pid, sig)

        try:
            self.assertEqual(proc.stdout.readline().strip(), 'ready')
            with patch.object(cast.os, 'killpg', killpg):
                cast._terminate_process(proc)
            self.assertIsNotNone(proc.poll())
            with self.assertRaises(ProcessLookupError):
                real_killpg(proc.pid, 0)
        finally:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
            finally:
                proc.stdout.close()

    def test_persistent_permission_error_remains_a_cleanup_failure(self):
        proc = Mock(pid=123456789)
        proc.poll.return_value = None

        def killpg(pid, sig):
            if sig == 0:
                raise PermissionError(errno.EPERM, 'cannot inspect process group')
            if sig != signal.SIGTERM:
                self.fail('Unverified group must not be reported as cleaned up')

        with patch.object(cast.os, 'killpg', killpg):
            with self.assertRaises(cast.Fail) as error:
                cast._terminate_process(proc)
        self.assertEqual(error.exception.category, 'cleanup')

    def test_denied_termination_is_not_treated_as_an_exit_race(self):
        proc = Mock(pid=123456789)
        with patch.object(cast.os, 'killpg', side_effect=PermissionError(errno.EPERM, 'denied')):
            with self.assertRaises(cast.Fail) as error:
                cast._terminate_process(proc)
        self.assertEqual(error.exception.category, 'cleanup')
