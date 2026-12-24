"""Independent host check for tests that require actual macOS enforcement."""
import os
import platform
import subprocess
import unittest


def host_permits_sandbox():
    if platform.system() != 'Darwin':
        return False
    # Do not use the product's profile, probe, or reported capabilities here.
    # An unexpected failure (including a broken invocation) must fail the test.
    probe = subprocess.run(
        ['/usr/bin/sandbox-exec', '-p', '(version 1) (allow default) (deny file-write*)',
         '/usr/bin/true'],
        env=dict(os.environ, LC_ALL='C'), capture_output=True, timeout=10,
    )
    if (probe.returncode == 71 and
            probe.stderr.strip() == b'sandbox-exec: sandbox_apply: Operation not permitted'):
        return False
    probe.check_returncode()
    return True


def require_sandbox():
    if platform.system() != 'Darwin':
        raise unittest.SkipTest('real macOS enforcement')
    if not host_permits_sandbox():
        raise unittest.SkipTest('host denied independent sandbox-exec probe (sandbox_apply EPERM)')
