"""Explicit independent batches, private input copies and local concurrency leases.

No model is called here: each owned child uses the normal recorded ``run`` CLI.
Copies isolate ordinary project writes; they are not an operating-system sandbox.
"""
from __future__ import annotations

from contextlib import contextmanager, redirect_stderr
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from ac_private import secure_directory, secure_file
import ac_perspectives

ACTIVE = {'preparing', 'running', 'cancelling'}
CHILD_ACTIVE = {'pending', 'running'}
TERMINAL = {'succeeded', 'partial_failure', 'failed', 'cancelled'}
RUN_TERMINAL = {'succeeded', 'failed', 'cancelled', 'timed_out', 'guard_failed'}
EXCLUDED = {'.git', 'node_modules', '__pycache__', '.cache', '.pytest_cache',
            '.mypy_cache', '.ruff_cache', '.hypothesis'}
CAPTURE_BYTES = 8 * 1024 * 1024
CAPTURE_GRACE_SECONDS = 5.0
CAPTURE_ERROR = re.compile(r'(stdout|stderr):(timeout|storage|read|redaction|write|close)')
ID = re.compile(r'[0-9a-f]{32}')
DETACHED = re.compile(r'\.pruning-([0-9a-f]{32})-[0-9a-f]{32}')
PRUNE_DIR_FD = (hasattr(os, 'O_NOFOLLOW') and hasattr(os, 'O_DIRECTORY') and hasattr(os, 'fchmod')
                and os.listdir in os.supports_fd
                and {os.open, os.stat, os.unlink, os.rmdir} <= os.supports_dir_fd)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=True).encode()).hexdigest()


def _write(path, value):
    path = Path(path)
    secure_directory(path.parent)
    if path.exists() or path.is_symlink():
        secure_file(path)
    fd, temporary = tempfile.mkstemp(prefix='.tmp-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            secure_file(temporary)
            json.dump(value, stream, ensure_ascii=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _private_dir(path):
    secure_directory(path)


def _windows_alive(pid):
    """Windows os.kill(pid, 0) is not a portable signal-zero liveness probe."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)  # Query only; never terminate.
    if not handle:
        return ctypes.get_last_error() != 87  # Access denied/unknown stays live.
    try:
        code = wintypes.DWORD()
        return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
    finally:
        kernel.CloseHandle(handle)


def _alive(pid):
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or pid > 0xffffffff:
        return False
    if os.name == 'nt':
        return _windows_alive(pid)
    try:
        # Signal zero only probes liveness. Persisted PIDs are never signalled.
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OverflowError:
        return False
    except (PermissionError, OSError):
        return True  # Uncertain ownership/liveness must not free capacity.


def _inside(path, parent):
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _distinct(source, destinations):
    paths = [Path(source).resolve()] + [Path(p).resolve() for p in destinations]
    for index, path in enumerate(paths):
        for other in paths[:index]:
            if _inside(path, other) or _inside(other, path):
                raise ValueError('Batch source and copy destinations must not overlap')


def _tree(source, destination=None, max_files=100000, check=lambda: None,
          max_bytes=256 * 1024 * 1024):
    """Inventory and optionally copy regular bytes with anchored, no-follow reads.

    Symlinks and special files are omitted explicitly, including internal links.
    POSIX directory descriptors protect against a source ancestor becoming a link.
    """
    source = Path(source).resolve()
    destination = Path(destination) if destination is not None else None
    if destination is not None:
        _distinct(source, [destination])
        destination.mkdir(mode=0o700)  # No merging into existing destinations.
    files, omissions = [], []
    count, total_bytes = 0, 0
    anchored = os.open in os.supports_dir_fd and os.scandir in os.supports_fd

    def visit(relative, parent_fd=None):
        nonlocal count, total_bytes
        check()
        current = source/relative
        fd = None
        try:
            if anchored:
                flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
                fd = os.open(str(source) if parent_fd is None else Path(relative).name,
                             flags, dir_fd=parent_fd)
                info = os.fstat(fd)
            else:
                if _is_link(current.lstat()) or not _inside(current.resolve(), source):
                    raise ValueError('Source directory changed during capture')
                info = current.stat()
            mode = stat.S_IMODE(info.st_mode)
            files.append({'path': relative or '.', 'type': 'directory', 'mode': mode})
            if destination is not None and relative:
                (destination/relative).mkdir(mode=0o700)
            with os.scandir(fd if anchored else current) as iterator:
                names = []
                for entry in iterator:
                    check()
                    names.append(entry.name)
                    if len(names)+count > max_files:
                        raise ValueError('Batch snapshot scan limit exceeded; no child started')
                names.sort()
            for name in names:
                check()
                count += 1
                if count > max_files:
                    raise ValueError('Batch snapshot scan limit exceeded; no child started')
                rel = '/'.join(p for p in (relative, name) if p)
                entry = os.stat(name, dir_fd=fd, follow_symlinks=False) if anchored else (source/rel).lstat()
                if name in EXCLUDED and (stat.S_ISDIR(entry.st_mode) or name == '.git'):
                    omissions.append({'path': rel, 'reason': 'excluded metadata, dependency or cache directory'})
                elif _is_link(entry):
                    omissions.append({'path': rel, 'reason': 'symlink not followed'})
                elif stat.S_ISDIR(entry.st_mode):
                    visit(rel, fd)
                elif not stat.S_ISREG(entry.st_mode):
                    omissions.append({'path': rel, 'reason': 'special file not copied'})
                else:
                    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
                    item_fd = os.open(name, flags, dir_fd=fd) if anchored else os.open(str(source/rel), flags)
                    output = None
                    try:
                        before = os.fstat(item_fd)
                        if not stat.S_ISREG(before.st_mode) or (entry.st_dev, entry.st_ino) != (before.st_dev, before.st_ino):
                            raise ValueError('Source file changed during capture: '+rel)
                        if before.st_size+total_bytes > max_bytes:
                            raise ValueError('Batch snapshot byte limit exceeded: '+rel)
                        if destination is not None:
                            output = (destination/rel).open('xb')
                        sha, size = hashlib.sha256(), 0
                        with os.fdopen(item_fd, 'rb') as stream:
                            item_fd = None
                            while True:
                                check()
                                block = stream.read(1024 * 1024)
                                if not block:
                                    break
                                if len(block)+total_bytes > max_bytes:
                                    raise ValueError('Batch snapshot byte limit exceeded: '+rel)
                                total_bytes += len(block)
                                sha.update(block)
                                size += len(block)
                                if output is not None:
                                    output.write(block)
                            after = os.fstat(stream.fileno())
                        attrs = ('st_size', 'st_mtime_ns', 'st_ctime_ns', 'st_mode', 'st_ino', 'st_dev')
                        if any(getattr(before, key) != getattr(after, key) for key in attrs):
                            raise ValueError('Source file changed during capture: '+rel)
                        item_mode = stat.S_IMODE(before.st_mode)
                        if output is not None:
                            output.close()
                            output = None
                            os.chmod(destination/rel, item_mode)
                        files.append({'path': rel, 'type': 'file', 'mode': item_mode,
                                      'size': size, 'sha256': sha.hexdigest()})
                    finally:
                        if item_fd is not None:
                            os.close(item_fd)
                        if output is not None:
                            output.close()
            if destination is not None:
                os.chmod(destination/relative, mode)
        finally:
            if fd is not None:
                os.close(fd)
    visit('')
    return {'files': sorted(files, key=lambda x: x['path']),
            'omissions': sorted(omissions, key=lambda x: x['path'])}


class ConcurrencyLeases:
    """Cross-process admission. Heartbeat age never invalidates a live owner.

    A live orphan child also keeps its slot. No process is killed by this store.
    Only the nonce returned to an owner can release or update its lease.
    """
    def __init__(self, root, total=4, per_account=1):
        self.root = Path(root)/'coordination'
        self.total, self.per_account = total, per_account
        _private_dir(self.root)
        self.path = self.root/'leases.json'

    @contextmanager
    def _locked(self):
        lock_path = self.root/'leases.lock'
        secure_file(lock_path)
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(fd, 'r+b') as stream:
            if os.name == 'nt':
                import msvcrt
                # Locking past EOF is supported. Reading a byte already locked by
                # another worker would fail before entering the retry loop.
                stream.seek(0)
                def lock():
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                def unlock():
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                def lock():
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                def unlock():
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            deadline = time.monotonic()+5
            while True:
                try:
                    lock()
                    break
                except (BlockingIOError, OSError):
                    if time.monotonic() >= deadline:
                        raise ValueError('Timed out waiting for batch concurrency lock')
                    time.sleep(.025)
            try:
                if self.path.is_symlink():
                    raise ValueError('Concurrency lease file cannot be a symlink')
                if self.path.exists():
                    data = json.loads(self.path.read_text(encoding='utf-8'))
                    if data.get('schema_version') != 1 or not isinstance(data.get('leases'), list):
                        raise ValueError('Invalid concurrency lease record')
                    leases = data['leases']
                else:
                    leases = []
                leases[:] = [item for item in leases if _alive(item.get('owner_pid')) or _alive(item.get('child_pid'))]
                yield leases
                _write(self.path, {'schema_version': 1, 'leases': leases})
            finally:
                unlock()

    def acquire(self, account, batch_id):
        with self._locked() as leases:
            if len(leases) >= self.total or sum(x.get('account') == account for x in leases) >= self.per_account:
                return None
            nonce = uuid.uuid4().hex
            leases.append({'nonce': nonce, 'owner_pid': os.getpid(), 'child_pid': None,
                           'batch_id': batch_id, 'account': account, 'at': time.time()})
            return nonce

    def child(self, nonce, pid):
        with self._locked() as leases:
            for item in leases:
                if item['nonce'] == nonce and item['owner_pid'] == os.getpid():
                    item.update(child_pid=pid, at=time.time())

    def release(self, nonce):
        with self._locked() as leases:
            leases[:] = [x for x in leases if not (x['nonce'] == nonce and x['owner_pid'] == os.getpid())]


class _Capture:
    def __init__(self, pipe, path, limit, redactor=None):
        self.pipe, self.path, self.limit = pipe, Path(path), limit
        self.redactor = redactor
        self.raw = bytearray()
        self.lock = threading.Lock()
        self.abandoned = threading.Event()
        self.truncated, self.error = False, None
        self.thread = threading.Thread(target=self._drain, daemon=True)
        self.thread.start()

    def _drain(self):
        fd = None
        stage = 'storage'
        try:
            fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            secure_file(self.path)
            with os.fdopen(fd, 'wb') as stream:
                fd = None
                stage = 'read'
                while True:
                    block = os.read(self.pipe.fileno(), 65536)
                    if self.abandoned.is_set():
                        return
                    if not block:
                        break
                    with self.lock:
                        room = max(0, self.limit-len(self.raw))
                        if len(block) > room:
                            self.truncated = True
                        self.raw.extend(block[:room])
                # Raw bytes remain bounded in memory, never in retained logs.
                # Redact once after complete capture so chunk boundaries cannot leak keys.
                stage = 'redaction'
                safe = self.text().encode('utf-8')
                if self.abandoned.is_set():
                    return
                stage = 'write'
                stream.write(safe[:self.limit].decode('utf-8', 'ignore').encode('utf-8'))
        except Exception:
            # Exception messages can contain raw child output or private paths.
            self.error = stage
        finally:
            try:
                if fd is not None:
                    os.close(fd)
            except OSError:
                self.error = self.error or 'close'
            try:
                self.pipe.close()
            except (OSError, ValueError):
                self.error = self.error or 'close'

    def text(self, limit=None):
        with self.lock:
            text = bytes(self.raw).decode('utf-8', 'replace')
        if self.redactor is not None:
            if self.truncated:
                # A cut token could contain only a prefix of a known credential.
                text = text.rpartition('\n')[0]+'\n[truncated incomplete line omitted]\n'
            text = self.redactor.text(text)
        return text[:limit] if limit is not None else text


def _batch_redactor(api, config, members):
    """Union the same effective secret values used by each ordinary child."""
    redactor = api.Redactor(os.environ)
    values = set(redactor.values)
    for name in members:
        member = config.get('members', {}).get(name)
        if member is not None:
            # Environment resolution can emit a path warning before its secrets
            # are known; the normal child will surface its own applicable warning.
            with redirect_stderr(io.StringIO()):
                values.update(api.Redactor(api.environment(member)).values)
    redactor.values = sorted(values, key=len, reverse=True)
    return redactor


def _positive(value, name):
    if isinstance(value, bool):
        raise ValueError(name+' must be a positive integer')
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(name+' must be a positive integer')
    if number <= 0 or str(number) != str(value):
        raise ValueError(name+' must be a positive integer')
    return number


def _parse(args, api):
    forwarded, limits, discussion = [], {}, {}
    index, literal = 0, False
    while index < len(args):
        value = args[index]
        index += 1
        if value == '--':
            literal = True
        if not literal and value in ('--rounds', '--lead-file', '--blind'):
            key = value[2:].replace('-', '_')
            if key in discussion:
                raise ValueError('重复研讨参数 ' + value)
            if value == '--blind':
                discussion[key] = True
            else:
                if index == len(args) or args[index].startswith('--'):
                    raise ValueError('研讨参数缺少值 ' + value)
                discussion[key] = args[index]
                index += 1
        elif not literal and value in ('--parallel', '--account-parallel', '--perspectives'):
            if value in limits or index == len(args):
                raise ValueError('Duplicate or missing batch limit: '+value)
            limits[value] = args[index] if value == '--perspectives' else _positive(args[index], value)
            index += 1
        else:
            forwarded.append(value)
    positional, extra, switched = api.parse_request(forwarded)
    unsupported = set(extra) & {'resume', 'from_run', 'me', 'material_bundle', 'perspective'}
    if positional[0] != 'deliberate':
        unsupported |= set(discussion) | (set(extra) & {'expect'}) | (switched & {'dry_run'})
    else:
        if extra.get('material') or 'diff' in extra or 'allow_dirty' in switched:
            raise ValueError('研讨只读取目录副本和中立任务，不接受额外差异、材料或写权限')
    if unsupported:
        raise ValueError('Unsupported batch options: '+', '.join(sorted(unsupported)))
    members = [name.strip() for name in extra.get('to', '').split(',')]
    if not members or any(not name for name in members) or len(set(members)) != len(members):
        raise ValueError('Batch requires explicit, distinct members: --to a,b')
    config = api.load()
    for member in members:
        if member not in config['members']:
            raise ValueError('Unknown batch member: '+member)
        if config['members'][member].get('enabled', True) is False or member in config.get('removed_members', []):
            raise ValueError('Disabled batch member: '+member)
        api.checked_program(config['members'][member])
    if 'effort' in extra and (not extra['effort'] or extra['effort'] not in api.VALID_EFFORTS):
        raise ValueError('Invalid effort: '+extra['effort'])
    scene = api.scene_of(positional[0])
    perspectives = ac_perspectives.assign(scene['id'], positional[2], members, limits.get('--perspectives'))
    folder = Path(positional[1]).expanduser().resolve()
    if not folder.is_dir():
        raise ValueError('Project directory does not exist: '+str(folder))
    if 'strict_read_only' in switched:
        from ac_isolation import strict_capability
        if scene['write']:
            raise ValueError('Write scenes cannot use strict read-only mode')
        capability = strict_capability()
        if not capability.get('supported'):
            raise ValueError(capability.get('reason') or 'Strict read-only mode is unavailable')
    concurrency = config.get('concurrency') or {}
    if not isinstance(concurrency, dict):
        raise ValueError('concurrency must be an object')
    total = _positive(concurrency.get('total', 4), 'concurrency.total')
    per_account = _positive(concurrency.get('per_account', 1), 'concurrency.per_account')
    try:
        queue_timeout = float(concurrency.get('queue_timeout_seconds', 300))
    except (TypeError, ValueError, OverflowError):
        raise ValueError('concurrency.queue_timeout_seconds must be finite and positive')
    if not math.isfinite(queue_timeout) or queue_timeout <= 0:
        raise ValueError('concurrency.queue_timeout_seconds must be finite and positive')
    batch = config.get('batch') or {}
    if not isinstance(batch, dict):
        raise ValueError('batch configuration must be an object')
    max_snapshot_bytes = _positive(batch.get('max_snapshot_bytes', 256*1024*1024), 'batch.max_snapshot_bytes')
    max_copy_bytes = _positive(batch.get('max_copy_bytes', 1024*1024*1024), 'batch.max_copy_bytes')
    try:
        prepare_timeout = float(batch.get('prepare_timeout_seconds', 300))
    except (TypeError, ValueError, OverflowError):
        raise ValueError('batch.prepare_timeout_seconds must be finite and positive')
    if not math.isfinite(prepare_timeout) or prepare_timeout <= 0:
        raise ValueError('batch.prepare_timeout_seconds must be finite and positive')
    root = Path(api.config_path()).resolve().parent
    _distinct(folder, [root/'batches'])
    run_timeout = api.timeout_minutes()*60
    return dict(scene=scene, folder=folder, task=positional[2], extra=extra, switched=switched,
                members=members, perspectives=perspectives, discussion=discussion,
                config=config, root=root, total=total, per_account=per_account,
                parallel=limits.get('--parallel', 2), account_parallel=limits.get('--account-parallel', 1),
                queue_timeout=queue_timeout, max_snapshot_bytes=max_snapshot_bytes,
                max_copy_bytes=max_copy_bytes, prepare_timeout=prepare_timeout, run_timeout=run_timeout)


def _directory(root, batch_id):
    if not isinstance(batch_id, str) or not ID.fullmatch(batch_id):
        raise ValueError('Invalid batch ID')
    path = root/'batches'/batch_id
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('Batch directory cannot be a symlink')
    return path


class _RecordReplaced(ValueError):
    """A reader raced the batch owner's atomic record update."""


def _read(root, batch_id):
    directory = _directory(root, batch_id)
    if _is_link(directory.parent.lstat()):
        raise ValueError('Batch root cannot be a link')
    # An owner may atomically replace its heartbeat record between stat and
    # open. Read a fresh version once; never use stale data for a mutation.
    try:
        data = _prune_record(directory, batch_id)
    except _RecordReplaced:
        data = _prune_record(directory, batch_id)
    if data.get('status') in ACTIVE and not _alive(data.get('owner_pid')):
        data['status'] = 'interrupted'
        data['error'] = 'Batch owner stopped; child side effects require inspection'
        for child in data['children']:
            if child['status'] in CHILD_ACTIVE:
                child['status'] = 'interrupted'
    return data


def _material_omissions(record):
    manifest = (record.get('snapshot') or {}).get('material_manifest')
    omissions = manifest.get('omissions') if isinstance(manifest, dict) else None
    return len(omissions) if isinstance(omissions, list) else None


def _batch_list(api, as_json, redactor):
    """Project each record immediately so large replies don't accumulate."""
    root = Path(api.config_path()).resolve().parent
    batches = root/'batches'
    if os.path.lexists(batches) and _is_link(batches.lstat()):
        raise ValueError('Batch root cannot be a link')
    summaries = []
    paths = batches.iterdir() if batches.exists() else ()
    for path in paths:
        if not ID.fullmatch(path.name):
            continue  # Includes detached .pruning-* directories.
        try:
            data = _read(root, path.name)
            started = data['started_at']
            if not math.isfinite(started) or not isinstance(data['status'], str):
                raise ValueError('Invalid batch metadata')
            if not as_json:
                time.localtime(started)  # Reject out-of-range display timestamps per record.
            summaries.append({
                'id': path.name, 'status': data['status'], 'scene': data['scene'],
                'started_at': started, 'ended_at': data.get('ended_at'),
                'material_omissions': _material_omissions(data),
                'children': [{'member': c['member'], 'status': c['status'], 'run_id': c.get('run_id')}
                             for c in data['children']],
            })
        except FileNotFoundError:
            continue  # Not yet saved or concurrently pruned.
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            api.say('批次记录不可读，已跳过 '+path.name)
    summaries.sort(key=lambda item: (item['status'] not in ACTIVE, -item['started_at'], item['id']))
    summaries = redactor.clean(summaries)
    if as_json:
        api.print_json(summaries)
        return
    for item in summaries:
        members = ', '.join(f"{c['member']}={c['status']}" for c in item['children'])
        omitted = item['material_omissions']
        note = f'  材料遗漏 {omitted} 项' if omitted else ''
        started = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(item['started_at']))
        print(f"{item['id']}  {started}  {item['status']}  {item['scene']}  {members}{note}")


def _report_issues(api, record):
    omissions = _material_omissions(record)
    if omissions:
        api.say(f'审阅材料遗漏 {omissions} 项，请检查 snapshot.material_manifest.omissions')
    issues = []
    for child in record['children']:
        if child['status'] in CHILD_ACTIVE or child['status'] == 'succeeded':
            continue
        issue = f"{child['member']}={child['status']}"
        errors = (child.get('output') or {}).get('capture_errors')
        if errors:
            # Legacy records can contain arbitrary exception text.
            codes = [e for e in errors if isinstance(e, str) and CAPTURE_ERROR.fullmatch(e)]
            issue += '（日志收集异常' + (' ' + ', '.join(codes) if codes else '') + '）'
        elif child['status'] == 'guard_failed':
            issue += '（子任务检查未通过）'
        issues.append(issue)
    if issues:
        api.say('以下子任务未正常完成，回答可能不完整：'+', '.join(issues))


def _retention(keep, days):
    if isinstance(keep, bool):
        raise ValueError('keep must be a nonnegative integer')
    try:
        count = int(keep)
        age = float(days)
    except (ValueError, TypeError, OverflowError):
        raise ValueError('keep and days must be nonnegative retention limits')
    if count < 0 or str(count) != str(keep) or isinstance(days, bool) or not math.isfinite(age) or age < 0:
        raise ValueError('keep and days must be nonnegative retention limits')
    return count, age


def _known_dead(pid):
    return isinstance(pid, int) and not isinstance(pid, bool) and 0 < pid <= 0xffffffff and not _alive(pid)


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def _raise_walk_error(error):
    raise error


def _plain_tree(path):
    """Deletion eligibility excludes symlinks, junctions, hard links and devices."""
    try:
        top = path.lstat()
        owner = os.geteuid() if hasattr(os, 'geteuid') else top.st_uid
        if not stat.S_ISDIR(top.st_mode) or _is_link(top) or top.st_uid != owner:
            return None
        for directory, directories, files in os.walk(str(path), followlinks=False, onerror=_raise_walk_error):
            for name in directories+files:
                item = (Path(directory)/name).lstat()
                if _is_link(item) or item.st_dev != top.st_dev or item.st_uid != owner:
                    return None
                if stat.S_ISDIR(item.st_mode):
                    continue
                if not stat.S_ISREG(item.st_mode) or item.st_nlink != 1:
                    return None
        return top.st_dev, top.st_ino
    except OSError:
        return None


def _prune_record(directory, batch_id):
    info = directory.lstat()
    path = directory/'record.json'
    if not stat.S_ISDIR(info.st_mode) or _is_link(info):
        raise ValueError('Unsafe record directory')
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or _is_link(info) or info.st_nlink != 1:
        raise ValueError('Unsafe record file')
    fd = os.open(str(path), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'r', encoding='utf-8') as stream:
        current = os.fstat(stream.fileno())
        if not os.path.samestat(info, current) or current.st_nlink != 1:
            raise _RecordReplaced('Record file changed while opening')
        data = json.load(stream)
    if not isinstance(data, dict) or data.get('schema_version') != 1 or data.get('id') != batch_id:
        raise ValueError('Unknown or invalid record')
    return data


def _run_inventory(root):
    """A malformed run might hide an active folder, so retain on uncertainty."""
    directory = root/'runs'
    if os.path.lexists(directory) and _is_link(directory.lstat()):
        return None
    if not directory.exists():
        return {}
    records = {}
    for path in directory.iterdir():
        if not ID.fullmatch(path.name):
            continue
        try:
            data = _prune_record(path, path.name)
            if not isinstance(data.get('folder'), str):
                return None
            records[path.name] = data
        except (OSError, ValueError, TypeError, AttributeError):
            return None
    return records


def _prunable(data, path, runs, leases, detached=None):
    if data.get('status') not in TERMINAL or not _known_dead(data.get('owner_pid')):
        return False
    ended = data.get('ended_at')
    if isinstance(ended, bool) or not isinstance(ended, (int, float)) or not math.isfinite(ended):
        return False
    if any(lease.get('batch_id') == data['id'] for lease in leases):
        return False
    children = data.get('children')
    if not isinstance(children, list):
        return False
    for child in children:
        if not isinstance(child, dict) or child.get('status') not in RUN_TERMINAL | {'queue_timed_out'}:
            return False
        try:
            folder = Path(child['folder']).resolve()
        except (KeyError, TypeError, OSError, RuntimeError):
            return False
        if not _inside(folder, path):
            return False
        rid = child.get('run_id')
        if rid is not None:
            run = runs.get(rid)
            if not run or run.get('status') not in RUN_TERMINAL or not _known_dead(run.get('owner_pid')):
                return False
            if Path(run['folder']).resolve() != folder or (run.get('identity') or {}).get('member') != child.get('member'):
                return False
    # A standalone resumed run can occupy a child copy without appearing in
    # the original batch's child list. Ordinary run creation shares state_lock.
    for run in runs.values():
        folder = Path(run['folder']).resolve()
        if any(_inside(folder, location) or _inside(location, folder)
               for location in (path, detached or path)) and (
                run.get('status') not in RUN_TERMINAL or not _known_dead(run.get('owner_pid'))):
            return False
    return True


def _remove_contents(fd, device, owner, flags, keep_record=False):
    mode = stat.S_IMODE(os.fstat(fd).st_mode)
    if mode & 0o700 != 0o700:
        os.fchmod(fd, mode | 0o700)
    for name in os.listdir(fd):
        if keep_record and name == 'record.json':
            continue
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if _is_link(info) or info.st_dev != device or info.st_uid != owner:
            raise ValueError('Detached batch tree changed during cleanup')
        if stat.S_ISDIR(info.st_mode):
            child = os.open(name, flags, dir_fd=fd)
            try:
                if not os.path.samestat(info, os.fstat(child)):
                    raise ValueError('Detached batch copy changed during cleanup')
                _remove_contents(child, device, owner, flags)
                if not os.path.samestat(info, os.stat(name, dir_fd=fd, follow_symlinks=False)):
                    raise ValueError('Detached batch copy changed during cleanup')
                os.rmdir(name, dir_fd=fd)
            finally:
                os.close(child)
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            os.unlink(name, dir_fd=fd)
        else:
            raise ValueError('Detached batch tree changed during cleanup')


def _clear_windows_readonly(path, expected):
    """Change only the read-only bit on a pinned, verified detached copy."""
    import ctypes
    from ctypes import wintypes as w
    import msvcrt

    class BasicInfo(ctypes.Structure):
        _fields_ = [('times', ctypes.c_longlong * 4), ('attributes', w.DWORD)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    open_handle = kernel.CreateFileW
    open_handle.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    open_handle.restype = w.HANDLE
    # FILE_READ_ATTRIBUTES | FILE_WRITE_ATTRIBUTES, no delete sharing,
    # OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT.
    handle = open_handle(str(path), 0x180, 3, None, 3, 0x02200000, None)
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except BaseException:
        kernel.CloseHandle(w.HANDLE(handle))
        raise
    try:
        pinned = os.fstat(fd)
        if not os.path.samestat(expected, pinned) or pinned.st_nlink != expected.st_nlink:
            raise ValueError('Detached batch item changed during permission repair')
        info = BasicInfo()
        def file_info(method):
            method.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
            method.restype = w.BOOL
            if not method(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
                raise ctypes.WinError(ctypes.get_last_error())
        file_info(kernel.GetFileInformationByHandleEx)
        if info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('Refusing to change a reparse point')
        info.attributes = (info.attributes & ~stat.FILE_ATTRIBUTE_READONLY) or stat.FILE_ATTRIBUTE_NORMAL
        file_info(kernel.SetFileInformationByHandle)
    finally:
        os.close(fd)


def _restore_prune_permissions(path, root, directory):
    info = path.lstat()
    valid_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid_type or _is_link(info) or info.st_dev != root.st_dev or info.st_uid != root.st_uid:
        raise ValueError('Detached batch tree changed before permission repair')
    required = 0o700 if directory and os.name == 'posix' else stat.S_IWUSR
    mode = stat.S_IMODE(info.st_mode)
    if mode & required == required:
        return
    if os.name == 'nt':
        _clear_windows_readonly(path, info)
    elif hasattr(os, 'O_NOFOLLOW') and hasattr(os, 'fchmod'):
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
        if directory:
            flags |= getattr(os, 'O_DIRECTORY', 0)
        fd = os.open(str(path), flags)
        try:
            if not os.path.samestat(info, os.fstat(fd)):
                raise ValueError('Detached batch tree changed during permission repair')
            os.fchmod(fd, mode | required)
        finally:
            os.close(fd)
    elif os.chmod in os.supports_follow_symlinks:
        os.chmod(path, mode | required, follow_symlinks=False)
    else:
        raise PermissionError('Cannot safely restore write permissions without no-follow support')


def _remove_detached(path, identity):
    if _plain_tree(path) != identity:
        raise ValueError('Detached batch tree changed before cleanup')
    if PRUNE_DIR_FD:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(str(path.parent), flags)
        try:
            fd = os.open(path.name, flags, dir_fd=parent)
            try:
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) != identity or info.st_uid != os.geteuid():
                    raise ValueError('Detached batch tree changed before cleanup')
                _remove_contents(fd, info.st_dev, info.st_uid, flags, keep_record=True)
                if not os.path.samestat(info, os.stat(path.name, dir_fd=parent, follow_symlinks=False)):
                    raise ValueError('Detached batch tree changed during cleanup')
                # Retain the record until all copies and logs have been removed.
                os.unlink('record.json', dir_fd=fd)
                os.rmdir(path.name, dir_fd=parent)
            finally:
                os.close(fd)
        finally:
            os.close(parent)
        return
    root = path.lstat()
    if _is_link(root) or (root.st_dev, root.st_ino) != identity:
        raise ValueError('Detached batch tree changed during cleanup')
    for folder, _, files in os.walk(path, followlinks=False, onerror=_raise_walk_error):
        _restore_prune_permissions(Path(folder), root, directory=True)
        # POSIX unlinks read-only files using their parent's permissions.
        if os.name == 'nt':
            for name in files:
                _restore_prune_permissions(Path(folder)/name, root, directory=False)
    if not os.path.samestat(root, path.lstat()):
        raise ValueError('Detached batch tree changed during cleanup')
    for item in path.iterdir():
        if item.name == 'record.json':
            continue
        info = item.lstat()
        if _is_link(info) or info.st_dev != identity[0]:
            raise ValueError('Detached batch tree changed during cleanup')
        if stat.S_ISDIR(info.st_mode):
            shutil.rmtree(item)
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            item.unlink()
        else:
            raise ValueError('Detached batch tree changed during cleanup')
    # Keep evidence until all copies and logs have been removed. An interruption
    # after this unlink can leave only an empty directory.
    (path/'record.json').unlink()
    path.rmdir()


def prune_batches(api, keep=50, days=30):
    """Delete eligible terminal batch artifacts only; return removed batch IDs.

    Call before normal run pruning so child metadata can still be verified.
    Interrupted/unknown records and live owners, children or leases are retained.
    """
    keep, days = _retention(keep, days)
    root = Path(api.config_path()).resolve().parent
    batches = root/'batches'
    if os.path.lexists(batches) and _is_link(batches.lstat()):
        raise ValueError('Batch root cannot be a symlink')
    if not batches.exists():
        return []
    removed = []
    with api.state_lock():
        from ac_cases import protected_batches
        # Case dispatch and archival use the same lock. An unreadable case
        # must stop pruning before any evidence is detached or unlinked.
        protected = protected_batches(api)
        pool = ConcurrencyLeases(root)
        with pool._locked() as leases:
            runs = _run_inventory(root)
            if runs is None:
                return []
            eligible = []
            for path in batches.iterdir():
                try:
                    detached = DETACHED.fullmatch(path.name)
                    if (detached[1] if detached else path.name) in protected:
                        continue
                    if detached:
                        original = batches/detached[1]
                        if os.path.lexists(original):
                            continue
                        identity = _plain_tree(path)
                        if (identity is not None
                                and _prunable(_prune_record(path, original.name), original, runs, leases, path)):
                            _remove_detached(path, identity)
                            removed.append(original.name)
                    elif ID.fullmatch(path.name):
                        data = _prune_record(path, path.name)
                        if _prunable(data, path, runs, leases) and _plain_tree(path) is not None:
                            eligible.append(data)
                except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
                    continue
            eligible.sort(key=lambda item: (item['ended_at'], item['id']), reverse=True)
            for index, data in enumerate(eligible):
                if index < keep and time.time()-data['ended_at'] <= days*86400:
                    continue
                # Recheck under both locks immediately before detaching the tree.
                try:
                    path = _directory(root, data['id'])
                    identity = _plain_tree(path)
                    if identity is None or not _prunable(_prune_record(path, data['id']), path, runs, leases):
                        continue
                    detached = batches/('.pruning-'+data['id']+'-'+uuid.uuid4().hex)
                    path.rename(detached)
                    info = detached.lstat()
                    if not stat.S_ISDIR(info.st_mode) or _is_link(info) or (info.st_dev, info.st_ino) != identity:
                        if not os.path.lexists(path):
                            detached.rename(path)
                        continue
                    _remove_detached(detached, identity)
                    removed.append(data['id'])
                except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
                    # A later pass can retry from the detached record.
                    continue
    return removed


def protected_run_ids(api):
    """Return run IDs whose evidence belongs to remaining batch artifacts.

    No lock is acquired here. Hold api.state_lock across this read and ordinary
    RunStore.prune so a child cannot appear between protection and deletion.
    Unknown records raise ValueError: ordinary run pruning must then stop.
    """
    root = Path(api.config_path()).resolve().parent
    batches = root/'batches'
    if os.path.lexists(batches) and _is_link(batches.lstat()):
        raise ValueError('Cannot protect child evidence through a linked batch root')
    if not batches.exists():
        return set()
    protected, folders = set(), []
    for path in batches.iterdir():
        info = path.lstat()
        if _is_link(info):
            raise ValueError('Cannot determine child evidence for an unsafe batch directory')
        if not stat.S_ISDIR(info.st_mode):
            continue
        detached = DETACHED.fullmatch(path.name)
        original = batches/detached[1] if detached else path
        try:
            if detached and not os.path.lexists(path/'record.json') and _plain_tree(path) is not None:
                if any(path.iterdir()):
                    # Older cleanup could unlink its record first. An earlier
                    # prune required each referenced run to match the copy path.
                    print(f'Retained detached batch without a record: {path.name}', file=sys.stderr)
                    folders.extend((original, path))
                continue
            data = _prune_record(path, original.name)
            if not ID.fullmatch(original.name) or not isinstance(data.get('children'), list):
                raise ValueError('Unknown batch record; retain normal run evidence')
            for child in data['children']:
                run_id = child.get('run_id')
                if run_id is not None:
                    if not isinstance(run_id, str) or not ID.fullmatch(run_id):
                        raise ValueError('Unknown batch child ID; retain normal run evidence')
                    protected.add(run_id)
            folders.extend((original, path) if detached else (path,))
        except (OSError, TypeError, ValueError, AttributeError) as exc:
            raise ValueError(f'Cannot determine retained batch child evidence for {path.name}') from exc
    if folders:
        runs = _run_inventory(root)
        if runs is None:
            raise ValueError('Unknown run inventory; retain batch child evidence')
        # A child can finish before its parent observes/logs the run ID. Its
        # recorded copy directory still establishes the batch association.
        for run_id, run in runs.items():
            folder = Path(run['folder']).resolve()
            if any(_inside(folder, batch_folder) for batch_folder in folders):
                protected.add(run_id)
    return protected


def _prune_options(args):
    options = {}
    index = 0
    while index < len(args):
        option = args[index]
        if option not in ('--keep', '--days') or option in options or index+1 == len(args):
            raise ValueError('Usage: batch prune [--keep N] [--days D]')
        options[option] = args[index+1]
        index += 2
    return _retention(options.get('--keep', 50), options.get('--days', 30))


def _run_record(api, child, captures):
    # A case has an id reserved before Popen. Resolve it even if the owner
    # missed stderr, but do not claim a run was created until it matches.
    rid = child.get('planned_run_id') or child.get('run_id')
    if not rid and len(captures) >= 2:
        match = re.search(r'运行 ID：[ ]*([0-9a-f]{32})', captures[1].text(262144))
        if match:
            rid = match.group(1)
    if rid:
        try:
            data = api.run_store().read(rid)
            if data.get('folder') != child['folder'] or (data.get('identity') or {}).get('member') != child['member']:
                return None
            child['run_id'] = rid
            return data
        except (OSError, ValueError, KeyError):
            return None
    return None


def _capture_deadline(owned):
    """One bounded grace period for both streams, starting at observed exit."""
    if 'capture_deadline' not in owned:
        owned['capture_deadline'] = min(owned['deadline'], time.monotonic() + CAPTURE_GRACE_SECONDS)
    return owned['capture_deadline']


def _finish_child(api, child, owned, cancelled=False, forced=False):
    process, captures = owned['process'], owned['captures']
    deadline = _capture_deadline(owned)
    for capture in captures:
        capture.thread.join(timeout=max(0, deadline - time.monotonic()))
    errors = []
    for stream, capture in zip(('stdout', 'stderr'), captures):
        if capture.thread.is_alive():
            capture.abandoned.set()
            errors.append(stream + ':timeout')
        elif capture.error:
            errors.append(stream + ':' + capture.error)
    record = _run_record(api, child, captures)
    code = process.returncode
    if record is not None:
        child.update(result=record.get('result'), evidence={'identity': record.get('identity'),
                     'changes': record.get('changes'), 'change_check_complete': record.get('change_check_complete'),
                     'material_manifest': record.get('material_manifest'),
                     'material_fingerprint': record.get('material_fingerprint'), 'problems': record.get('problems'),
                     'cleanup_errors': record.get('cleanup_errors')}, error=record.get('error'))
        status = record.get('status')
        if status not in {'succeeded', 'failed', 'cancelled', 'timed_out', 'guard_failed'}:
            status = 'cancelled' if cancelled else 'interrupted'
        elif status == 'succeeded' and code != 0:
            status = 'failed'
            child['error'] = {'category': 'child_exit', 'message': 'Child process exited unsuccessfully after recording success'}
    else:
        status = 'cancelled' if cancelled else 'failed'
        # A partial stderr buffer can end in a secret prefix the redactor cannot match.
        child['error'] = {'category': 'child_exit', 'message': 'Child did not produce a normal run record'}
    if status == 'succeeded' and errors:
        status = 'guard_failed'
        child['error'] = {'category': 'capture', 'message': 'Child output capture did not finish cleanly'}
    child.update(status=status, exit_code=code, ended_at=time.time(),
                 output={'stdout': str(captures[0].path) if captures else None,
                         'stderr': str(captures[1].path) if len(captures) >= 2 else None,
                         'truncated': any(c.truncated for c in captures),
                         'capture_errors': errors},
                 forced_cleanup=forced)
    for pipe in (process.stdout, process.stderr):
        if pipe is not None and not any(c.pipe is pipe for c in captures):
            pipe.close()


def _finish_exited_child(api, child, owned, leases, cleanup_errors, cancelled, forced):
    """Record completion and reconcile this process's lease independently."""
    try:
        _finish_child(api, child, owned, cancelled, forced)
    except Exception as exc:
        cleanup_errors.append(child['member']+': child finalization failed: '+str(exc))
        child.update(status='interrupted', exit_code=owned['process'].returncode,
                     ended_at=time.time(), forced_cleanup=forced,
                     error={'category': 'cleanup', 'message': str(exc)})
    # A transient state-write failure should not occupy the slot all batch.
    # The process has exited, so one idempotent retry can safely free its lease.
    for _ in range(2):
        try:
            leases.release(owned['lease'])
            break
        except Exception as exc:
            cleanup_errors.append(child['member']+': lease cleanup failed: '+str(exc))


def _stop_owned(owned):
    """Only ever signal Popen objects created and still owned by this parent."""
    process = owned['process']
    if process.poll() is not None:
        return
    if os.name == 'posix':
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    elif os.name == 'nt':
        from ac_resources import terminate_windows_tree
        terminate_windows_tree(process)
        return
    else:
        process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        if os.name == 'posix':
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            process.kill()
        process.wait(timeout=2)


def _task_bytes(task):
    # read_text consumes one leading UTF-8 signature. Keep an intentional BOM
    # in the task itself, and avoid platform newline conversion in child input.
    return task.encode('utf-8-sig' if task.startswith('\ufeff') else 'utf-8')


def _case_inputs(request, dispatch):
    """Only internal, read-only review requests may supply a frozen tree."""
    scene = request['scene']
    if not isinstance(dispatch, dict) or scene['id'] != 'review' or scene['write'] or scene['exec']:
        raise ValueError('Case dispatch requires a read-only review')
    ids = dispatch.get('run_ids')
    if (not isinstance(ids, list) or len(ids) != len(request['members'])
            or not all(isinstance(rid, str) and ID.fullmatch(rid)
                       for rid in [dispatch.get('batch_id'), dispatch.get('case_id'), *ids])
            or len(set(ids)) != len(ids)):
        raise ValueError('Missing, invalid or duplicate case dispatch IDs')
    for key in ('source_digest', 'review_input_digest', 'config_digest'):
        value = dispatch.get(key)
        if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
            raise ValueError('Invalid case dispatch digest: '+key)
    source = request.get('case_source')
    materials = request.get('case_bundle')
    if source is None or not isinstance(materials, dict):
        raise ValueError('Case dispatch requires a frozen tree and review bundle')
    source = Path(source)
    if _is_link(source.lstat()) or not source.is_dir():
        raise ValueError('Invalid case snapshot directory')
    _distinct(source, [request['root']/'batches'])
    manifest = materials.get('manifest')
    if (not isinstance(manifest, dict)
            or manifest.get('task_sha256') != hashlib.sha256(request['task'].encode()).hexdigest()):
        raise ValueError('Case review bundle does not match task')
    return source, materials


def _execute(request, api, redactor):
    from ac_materials import build_materials, encode_material_bundle
    root, folder = request['root'], request['folder']
    members, extra, scene = request['members'], request['extra'], request['scene']
    maximum = extra.get('max_scan_files', 100000)
    prepare_deadline = time.monotonic()+request['prepare_timeout']
    max_bytes = request['max_snapshot_bytes']
    def prepare_check():
        if time.monotonic() >= prepare_deadline:
            raise ValueError('Batch preparation deadline exceeded; no child started')
    def material_runner(args, **kwargs):
        prepare_check()
        kwargs['timeout'] = min(kwargs.get('timeout', 30), prepare_deadline-time.monotonic())
        result = api.local_command(args, **kwargs)
        prepare_check()
        return result
    # Validate original material semantics before creating any batch directories.
    dispatch = request.get('case_dispatch')
    source, materials = (folder, None) if dispatch is None else _case_inputs(request, dispatch)
    discussion = request.get('round_binding')
    if discussion and discussion['round_no'] == 2:
        source = _directory(root, discussion['first_batch'])/'snapshot'
        if _is_link(source.lstat()):
            raise ValueError('研讨快照路径发生变化')
    initial = _tree(source, max_files=maximum, max_bytes=max_bytes, check=prepare_check)
    if discussion and (_digest(initial['files']) != discussion['source_digest']
                       or (discussion['round_no'] == 2 and initial['omissions'])):
        raise ValueError('研讨输入已改变，停止派发')
    if dispatch is None and (scene['diff'] or 'diff' in extra or extra.get('material')):
        materials = build_materials(str(folder), request['task'],
            diff_spec=extra.get('diff') if scene['diff'] or 'diff' in extra else 'none',
            explicit_files=extra.get('material', ()), max_files=maximum,
            runner=material_runner, check=prepare_check)
    if materials is not None and materials['empty']:
        raise ValueError('No review material; specify --diff or --material')
    snapshot_bytes = sum(item.get('size', 0) for item in initial['files'])
    bundle = encode_material_bundle(materials).encode('utf-8') if materials is not None else None
    if bundle is not None:
        snapshot_bytes += len(bundle)
    if snapshot_bytes > max_bytes or snapshot_bytes*(len(members)+1) > request['max_copy_bytes']:
        raise ValueError('Batch snapshot or aggregate copy byte limit exceeded; no child started')
    prepare_check()
    batch_id = dispatch['batch_id'] if dispatch is not None else uuid.uuid4().hex
    _private_dir(root/'batches')
    directory = _directory(root, batch_id)
    directory.mkdir(mode=0o700)
    secure_directory(directory)
    record = {'schema_version': 1, 'id': batch_id, 'status': 'preparing',
              'scene': scene['id'], 'original_folder': str(folder), 'original_task': request['task'],
              'original_task_sha256': hashlib.sha256(request['task'].encode()).hexdigest(),
              'task_storage': 'redacted retained text; exact child input is private and transient',
              'owner_pid': os.getpid(), 'cancel_nonce': uuid.uuid4().hex,
              'started_at': time.time(), 'ended_at': None, 'snapshot': None, 'cleanup_errors': [],
              'limits': {key: request[key] for key in ('parallel', 'account_parallel', 'total', 'per_account',
                  'queue_timeout', 'max_snapshot_bytes', 'max_copy_bytes', 'prepare_timeout', 'run_timeout')},
              'assessment': {'answers': 'independent original child results', 'disagreements': 'unassessed',
                             'unchecked_scope': 'unassessed', 'verification': 'unassessed',
                             'account_grouping': 'configured account_label or member name; not billing identity'},
              'children': []}
    if dispatch is not None:
        record.update({key: dispatch[key] for key in ('case_id', 'source_digest', 'review_input_digest')})
    if discussion:
        record['discussion'] = discussion
    for index, member in enumerate(members):
        record['children'].append({'member': member, 'account': request['config']['members'][member].get('account_label') or member,
            'folder': str(directory/'children'/str(index)), 'run_id': None, 'status': 'pending',
            'exit_code': None, 'result': None, 'evidence': None, 'error': None})
        record['children'][-1].update(ac_perspectives.metadata(request['perspectives'][index]))
        if dispatch is not None:
            record['children'][-1]['planned_run_id'] = dispatch['run_ids'][index]
    def save():
        record['heartbeat_at'] = time.time()
        _write(directory/'record.json', redactor.clean(record))
    def cancelled():
        try:
            return json.loads((directory/'cancel.json').read_text(encoding='utf-8')).get('nonce') == record['cancel_nonce']
        except (OSError, ValueError, AttributeError):
            return False
    def check():
        prepare_check()
        if cancelled():
            raise KeyboardInterrupt()
    save()
    live, leases, transient_task = {}, None, None
    cancelling, caught, last_save = False, None, 0
    try:
        api.say('批次 ID：'+batch_id)
        frozen = directory/'snapshot'
        captured = _tree(source, frozen, maximum, check, max_bytes)
        if captured != initial:
            raise ValueError('Source changed during material capture; no child started')
        if dispatch is not None:
            from ac_case_source import source_digest
            check()
            verified = source_digest(api, frozen, max_files=maximum, max_bytes=max_bytes,
                                     max_seconds=prepare_deadline-time.monotonic())
            if captured['omissions'] or verified != dispatch['source_digest']:
                raise ValueError('Case source digest mismatch; no child started')
            check()
        material_name = None
        if bundle is not None:
            material_name = '.agent-collab-material-'+batch_id+'.json'
            root_mode = stat.S_IMODE(frozen.stat().st_mode)
            os.chmod(frozen, root_mode | 0o700)
            try:
                fd = os.open(str(frozen/material_name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as stream:
                    secure_file(frozen/material_name)
                    stream.write(bundle)
            finally:
                os.chmod(frozen, root_mode)
            injected = _tree(frozen, max_files=maximum+1, check=check, max_bytes=max_bytes)
            if dispatch is not None:
                plain = [item for item in injected['files'] if item['path'] != material_name]
                control = next((item for item in injected['files'] if item['path'] == material_name), {})
                if (injected['omissions'] or plain != captured['files']
                        or control.get('sha256') != hashlib.sha256(bundle).hexdigest()):
                    raise ValueError('Case source changed during bundle injection; no child started')
            captured['files'] = injected['files']
        record['snapshot'] = {'path': str(frozen), 'manifest': captured, 'digest': _digest(captured),
                              'material_manifest': materials['manifest'] if materials else None,
                              'material_fingerprint': materials['fingerprint'] if materials else None}
        _private_dir(directory/'children')
        destinations = [child['folder'] for child in record['children']]
        _distinct(frozen, destinations)
        for child in record['children']:
            copy = _tree(frozen, child['folder'], maximum+1, check, max_bytes)
            if copy['files'] != captured['files'] or (dispatch is not None and copy['omissions']):
                raise ValueError('Child copy failed content/mode verification')
            child['input_digest'] = record['snapshot']['digest']
            if dispatch is not None:
                child['dispatch_input_digest'] = _digest(copy['files'])
        task_path = directory/'task.txt'
        safe_task = redactor.text(request['task'])
        fd = os.open(str(task_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            secure_file(task_path)
            stream.write(_task_bytes(safe_task))
        if safe_task != request['task']:
            fd, transient_task = tempfile.mkstemp(prefix='.task-input-', dir=str(directory))
            with os.fdopen(fd, 'wb') as stream:
                secure_file(transient_task)
                stream.write(_task_bytes(request['task']))
            task_path = Path(transient_task)
        leases = ConcurrencyLeases(root, request['total'], request['per_account'])
        env = dict(os.environ, AGENT_CAST_CONFIG=str(Path(api.config_path()).resolve()))
        env.pop('AGENT_COLLAB_DISPATCH', None)
        record['status'] = 'running'
        queued_at = time.monotonic()
        record['queued_at'] = time.time()
        save()
        while (any(not owned.get('stop_failed') for owned in live.values())
               or any(c['status'] == 'pending' for c in record['children'])):
            now = time.monotonic()
            if cancelled():
                cancelling = True
            if cancelling:
                record['status'] = 'cancelling'
                for child in record['children']:
                    if child['status'] == 'pending':
                        child.update(status='cancelled', ended_at=time.time())
            for index, owned in list(live.items()):
                child = record['children'][index]
                _run_record(api, child, owned['captures'])
                if owned['process'].poll() is not None:
                    # Keep servicing other children while the last pipe bytes arrive.
                    if (any(c.thread.is_alive() for c in owned['captures'])
                            and time.monotonic() < _capture_deadline(owned)):
                        continue
                    _finish_exited_child(api, child, owned, leases, record['cleanup_errors'],
                                         cancelling, owned.get('forced', False))
                    del live[index]
                    save()
                    continue
                if not owned.get('stop_failed') and (cancelling or now > owned['deadline']):
                    owned.setdefault('stop_requested', now)
                    if child['run_id'] and not owned.get('cooperative'):
                        try:
                            api.run_store().cancel(child['run_id'])
                            owned['cooperative'] = True
                        except (ValueError, OSError):
                            pass
                    if now-owned['stop_requested'] >= 3:
                        owned['forced'] = True
                        try:
                            _stop_owned(owned)
                        except Exception as exc:
                            # Keep counting this process until it really exits,
                            # but let other children finish independently.
                            owned['stop_failed'] = True
                            record['cleanup_errors'].append(child['member']+': '+str(exc))
                            child.update(status='interrupted', ended_at=time.time(), forced_cleanup=True,
                                         error={'category': 'cleanup', 'message': str(exc)})
                            save()
            if not cancelling:
                for index, child in enumerate(record['children']):
                    if child['status'] != 'pending':
                        continue
                    if now-queued_at >= request['queue_timeout']:
                        child.update(status='queue_timed_out', ended_at=time.time(),
                                     error={'category': 'queue_timeout', 'message': 'No concurrency slot before queue deadline'})
                        continue
                    if len(live) >= request['parallel']:
                        break
                    if sum(record['children'][i]['account'] == child['account'] for i in live) >= request['account_parallel']:
                        continue
                    lease = leases.acquire(_digest(child['account']), batch_id)
                    if lease is None:
                        continue
                    command = [sys.executable, api.__file__, 'run', scene['id'], child['folder'],
                               '--task-file', str(task_path), '--to', child['member'], '--json']
                    if child['perspective']:
                        command += ['--perspective', child['perspective']]
                    for key in ('model', 'effort', 'max_output_bytes'):
                        if key in extra:
                            command += ['--'+key.replace('_', '-'), str(extra[key])]
                    for flag in ('allow_dirty', 'force', 'strict_read_only'):
                        if flag in request['switched']:
                            command.append('--'+flag.replace('_', '-'))
                    if material_name:
                        command += ['--material-bundle', material_name]
                    if material_name or 'max_scan_files' in extra:
                        # The generated control file is outside the user source budget.
                        child_scan_limit = maximum + int(bool(material_name))
                        command += ['--max-scan-files', str(child_scan_limit)]
                        child['scan_limit'] = child_scan_limit
                    try:
                        child_env = env
                        if discussion:
                            child_env = dict(env, AGENT_COLLAB_DISCUSSION=_digest([
                                discussion['config_digest'], child['member'], child['judgment_digest'],
                                record['original_task_sha256']]))
                        if dispatch is not None:
                            intent = {'case_id': dispatch['case_id'], 'batch_id': batch_id,
                                      'run_id': child['planned_run_id'], 'member': child['member'],
                                      'folder': child['folder'], 'config_digest': dispatch['config_digest'],
                                      'task_sha256': record['original_task_sha256'],
                                      'input_digest': child['dispatch_input_digest']}
                            child_env = dict(env, AGENT_COLLAB_DISPATCH=json.dumps(intent, ensure_ascii=True))
                        process = subprocess.Popen(command, env=child_env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=os.name == 'posix',
                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0)
                        owned = {'process': process, 'lease': lease, 'captures': [],
                                 'deadline': time.monotonic()+request['run_timeout']+15}
                        live[index] = owned
                        leases.child(lease, process.pid)
                        owned['captures'].append(_Capture(process.stdout, directory/('child-'+str(index)+'.stdout'), CAPTURE_BYTES, redactor))
                        owned['captures'].append(_Capture(process.stderr, directory/('child-'+str(index)+'.stderr'), CAPTURE_BYTES, redactor))
                        child.update(status='running', started_at=time.time())
                        save()
                    except Exception:
                        if index not in live:
                            leases.release(lease)
                        raise
            if now-last_save >= 1:
                save()
                last_save = now
            time.sleep(.04)
    except (KeyboardInterrupt, SystemExit):
        cancelling = True
    except Exception as exc:
        caught = str(exc)
    finally:
        for index, owned in list(live.items()):
            child = record['children'][index]
            forced = owned.get('forced', False)
            try:
                if owned['process'].poll() is None and not owned.get('stop_failed'):
                    _run_record(api, child, owned['captures'])
                    if child['run_id']:
                        try:
                            api.run_store().cancel(child['run_id'])
                        except (ValueError, OSError):
                            pass
                    try:
                        owned['process'].wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        forced = True
                        _stop_owned(owned)
            except Exception as exc:
                record['cleanup_errors'].append(child['member']+': '+str(exc))
                child.update(status='interrupted', exit_code=owned['process'].poll())
            finally:
                # An unkillable owned process keeps capacity until it exits.
                if owned['process'].poll() is None:
                    record['cleanup_errors'].append(child['member']+': child still alive; concurrency lease retained')
                else:
                    _finish_exited_child(api, child, owned, leases, record['cleanup_errors'], cancelling, forced)
        for child in record['children']:
            if child['status'] in CHILD_ACTIVE:
                child.update(status='cancelled' if cancelling else 'failed', ended_at=time.time(),
                             error={'category': 'batch_preparation', 'message': caught} if caught else None)
        if transient_task is not None:
            try:
                os.unlink(transient_task)
            except OSError as exc:
                record['cleanup_errors'].append('Transient task cleanup failed: '+str(exc))
        if discussion:
            from ac_discussion import check_round
            check_round(record['children'], discussion['round_no'])
        statuses = [child['status'] if not child.get('discussion_gaps') else 'failed'
                    for child in record['children']]
        record['status'] = ('cancelled' if cancelling else 'failed' if caught or record['cleanup_errors'] else
                            'succeeded' if all(s == 'succeeded' for s in statuses) else
                            'partial_failure' if 'succeeded' in statuses else 'failed')
        record.update(ended_at=time.time(), error=caught)
        save()
    output = redactor.clean(record)
    _report_issues(api, output)
    if dispatch is not None or discussion:
        return output
    api.print_json(output)
    if record['status'] != 'succeeded':
        raise api.Fail('Batch '+record['status']+': '+batch_id, 130 if cancelling else 2)


def batch_command(args, api):
    """Dispatch explicit batches and their read-only management commands."""
    redactor = api.Redactor(os.environ)
    try:
        if args and args[0] == 'list':
            if args[1:] not in ([], ['--json']):
                raise ValueError('Usage: batch list [--json]')
            _batch_list(api, '--json' in args, redactor)
            return
        if args and args[0] == 'prune':
            keep, days = _prune_options(args[1:])
            api.print_json({'removed': prune_batches(api, keep, days)})
            return
        if args and args[0] in ('status', 'result', 'cancel'):
            if len(args) != 2:
                raise ValueError('Usage: batch '+args[0]+' <id>')
            root = Path(api.config_path()).resolve().parent
            data = _read(root, args[1])
            redactor = _batch_redactor(api, api.load(required=False),
                                      [child.get('member') for child in data.get('children', [])])
            if args[0] == 'cancel':
                if data['status'] not in ACTIVE:
                    raise ValueError('Batch has ended or its owner is interrupted')
                _write(_directory(root, args[1])/'cancel.json', {'nonce': data['cancel_nonce'], 'at': time.time()})
                api.print_json({'id': args[1], 'status': 'cancellation_requested',
                                'mechanism': 'owner-cooperative; no persisted PID signal'})
            else:
                output = redactor.clean(data)
                _report_issues(api, output)
                api.print_json(output)
            return
        request = _parse(list(args), api)
        if request['scene']['id'] == 'deliberate':
            from ac_discussion import deliberate
            return deliberate(api, request)
        redactor = _batch_redactor(api, request['config'], request['members'])
        _execute(request, api, redactor)
    except (ValueError, OSError, TypeError) as exc:
        raise api.Fail(redactor.text(str(exc)), 1)
    except api.Fail as exc:
        raise api.Fail(redactor.text(str(exc)), exc.code, exc.category, redactor.clean(exc.result))
