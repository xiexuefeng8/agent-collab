"""macOS filesystem write confinement, independent of provider permission hints.

This does not isolate the network, account identity, or reads of other files.
Only explicit writable paths are writable; account caches are not granted
implicitly. The caller owns scratch directory lifetime and sets TMPDIR if needed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import stat
import subprocess
import sys
import tempfile
import time


class IsolationError(ValueError):
    """Strict filesystem protection could not be established."""


def _profile(project, writable_paths):
    def quote(value):
        value = os.fspath(value)
        if any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise IsolationError('Isolation paths must be valid Unicode without control characters')
        return json.dumps(value, ensure_ascii=False)
    lines = ['(version 1)', '(allow default)', '(deny file-write*)', '(allow file-write-data (literal "/dev/null"))']
    for path in writable_paths:
        lines.append('(allow file-write* (' + ('subpath' if path.is_dir() else 'literal') + ' ' + quote(path) + '))')
    lines.append('(deny file-write* (subpath ' + quote(project) + '))')
    return '\n'.join(lines)


def strict_capability():
    """Probe actual local enforcement, without starting a model/provider CLI."""
    result = {
        'supported': False,
        'mechanism': 'macOS sandbox-exec',
        'scope': 'filesystem writes; project and all paths except explicit writable paths',
        'network_isolated': False,
        'account_cache_policy': 'readable; writes require explicit writable_paths outside the project',
        'reason': '',
    }
    if platform.system() != 'Darwin' or not Path('/usr/bin/sandbox-exec').is_file():
        result['reason'] = 'Strict filesystem isolation is supported only with working macOS sandbox-exec; refusing an unenforced fallback'
        return result
    try:
        with tempfile.TemporaryDirectory(prefix='agent-collab-isolation-') as raw:
            root = Path(raw).resolve(); project = root / 'project'; scratch = root / 'scratch'
            project.mkdir(); scratch.mkdir()
            probe = project / 'probe'; probe.write_text('original', encoding='utf-8')
            script = "import pathlib,sys; p,s=map(pathlib.Path,sys.argv[1:]); assert p.read_text()=='original'; (s/'ok').write_text('ok')\ntry: p.write_text('bad')\nexcept PermissionError: sys.exit(0)\nsys.exit(9)"
            command = ['/usr/bin/sandbox-exec', '-p', _profile(project, [scratch]), sys.executable, '-B', '-c', script, str(probe), str(scratch)]
            process = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
            if process.returncode != 0 or probe.read_text(encoding='utf-8') != 'original' or not (scratch / 'ok').is_file():
                result['reason'] = 'Local sandbox read/write enforcement probe failed; refusing execution'
                return result
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result['reason'] = 'Local sandbox probe failed: ' + str(error)
        return result
    result['supported'] = True
    result['reason'] = 'Local filesystem enforcement probe passed; network and account identity are not isolated'
    return result


def _no_shared_files(path, guard):
    # Existing hard links could alias a protected inode into a writable cache.
    # Reject them rather than claim that pathname policy isolates such aliases.
    try:
        guard()
        if path.is_file():
            if path.stat().st_nlink != 1:
                raise IsolationError('Strict isolation refuses existing shared hard links: ' + str(path))
            return
        for root, dirs, files in os.walk(path, followlinks=False, onerror=lambda error: (_ for _ in ()).throw(error)):
            guard()
            for name in files:
                guard()
                info = os.lstat(os.path.join(root, name))
                if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                    raise IsolationError('Strict isolation refuses existing shared hard links: ' + os.path.join(root, name))
    except OSError as error:
        raise IsolationError('Cannot inspect isolation boundary: ' + str(error)) from error


def wrap_command(command, project, writable_paths=(), *, check=None, max_files=100000):
    """Return an OS-confined argv or fail closed. Never invoke through a shell."""
    if isinstance(command, (str, bytes)) or not command or not all(isinstance(item, str) and '\x00' not in item for item in command):
        raise IsolationError('A nonempty argument vector is required')
    try:
        project = Path(project).resolve(strict=True)
        if not project.is_dir():
            raise IsolationError('Project must be an existing directory')
        writable = []
        for item in writable_paths:
            path = Path(item).resolve(strict=True)
            if not (path.is_dir() or path.is_file()) or path == project or project in path.parents or path in project.parents:
                raise IsolationError('Writable paths cannot contain, equal, or be inside the project')
            writable.append(path)
    except OSError as error:
        raise IsolationError('Isolation directory is unavailable: ' + str(error)) from error
    capability = strict_capability()
    if not capability['supported']:
        raise IsolationError(capability['reason'])
    count=0
    deadline=time.monotonic()+30
    def guard():
        nonlocal count
        count+=1
        if check: check()
        if count>max_files or time.monotonic()>deadline:
            raise IsolationError('Strict boundary scan exceeded its file/time budget; refusing incomplete isolation checks')
    _no_shared_files(project,guard)
    for path in writable:
        _no_shared_files(path,guard)
    return ['/usr/bin/sandbox-exec', '-p', _profile(project, writable)] + list(command)
