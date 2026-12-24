"""Bounded, folder-relative review materials and fail-closed snapshots.

The manifest is JSON-serializable with ensure_ascii=True (surrogateescape preserves
POSIX filename bytes). Text uses quoted paths and is always valid UTF-8. No file
content is read through a symlink. A supplied runner must honor subprocess.run's
env, input, text=False and timeout arguments and reject truncated output.
"""
from __future__ import annotations

import difflib
import hashlib
import io
import json
import math
import os
import re
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager


VERSION = 1
MATERIAL_BUNDLE_MAX_BYTES = 64 * 1024 * 1024
_BUNDLE_VERSION = 1
_GIT_OUTPUT_MAX_BYTES = 64 * 1024 * 1024


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'))


def _limits(max_files, max_bytes=None):
    if isinstance(max_files, bool) or not isinstance(max_files, int) or max_files < 1:
        raise ValueError('max_files must be a positive integer')
    if max_bytes is not None and (isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 256):
        raise ValueError('max_bytes must be an integer of at least 256')


class _Guard:
    """One operation's cooperative deadline/cancellation state; never global."""
    def __init__(self, callback, max_seconds):
        if (isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float))
                or not math.isfinite(max_seconds) or max_seconds <= 0):
            raise ValueError('max_seconds must be a positive finite number')
        if callback is not None and not callable(callback):
            raise ValueError('check must be callable')
        self.callback = callback
        self.started = time.monotonic()
        self.deadline = self.started + max_seconds
        if not math.isfinite(self.deadline):
            raise ValueError('max_seconds is outside the supported deadline range')
        self()

    def __call__(self):
        if time.monotonic() >= self.deadline:
            raise ValueError('Material operation time limit exceeded; scan incomplete')
        if self.callback is not None:
            self.callback()
        if time.monotonic() >= self.deadline:
            raise ValueError('Material operation time limit exceeded; scan incomplete')

    def remaining(self):
        self()
        return max(0.000001, self.deadline - time.monotonic())


def _folder(folder):
    root = os.path.realpath(os.path.abspath(os.fspath(folder)))
    if not os.path.isdir(root):
        raise ValueError('Material folder does not exist: ' + repr(root))
    return root


def _git_env():
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT='0', GIT_OPTIONAL_LOCKS='0', GIT_NO_REPLACE_OBJECTS='1',
               LC_ALL='C')
    return env


def _default_run(args, *, capture_output=True, text=False, env=None, input=None, timeout=30, output_limit=33554432, check=None):
    # Spool and monitor output while running; never buffer an unlimited pipe.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr, tempfile.TemporaryFile() as stdin:
        if input is not None:
            stdin.write(input)
            stdin.seek(0)
        process = subprocess.Popen(args, stdin=stdin, stdout=stdout, stderr=stderr, env=env)
        deadline = time.monotonic() + timeout
        try:
            while True:
                if check is not None:
                    check()
                if os.fstat(stdout.fileno()).st_size > output_limit or os.fstat(stderr.fileno()).st_size > output_limit:
                    raise ValueError('Git output limit exceeded; material scan incomplete')
                left = deadline - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(args, timeout)
                try:
                    code = process.wait(timeout=min(0.01, left))
                    break
                except subprocess.TimeoutExpired:
                    continue
            if os.fstat(stdout.fileno()).st_size > output_limit or os.fstat(stderr.fileno()).st_size > output_limit:
                raise ValueError('Git output limit exceeded; material scan incomplete')
        except BaseException:
            process.kill()
            process.wait()
            raise
        stdout.seek(0)
        stderr.seek(0)
        return subprocess.CompletedProcess(args, code, stdout.read(), stderr.read())


class _Git:
    def __init__(self, folder, runner, max_files, guard):
        self.guard = guard
        self.folder = folder
        self.runner = runner
        self.env = _git_env()
        self.limit = min(_GIT_OUTPUT_MAX_BYTES, max(1024 * 1024, max_files * 1024))
        result = self.run(['rev-parse', '--show-toplevel'], check=False)
        if result.returncode:
            # Git errors other than "not a repository" must not become clean scans.
            if b'not a git repository' not in result.stderr.lower():
                raise ValueError('Cannot inspect Git repository: ' + result.stderr.decode('utf-8', 'replace')[:500])
            self.root = None
            self.prefix = ''
            self.head = None
            return
        self.root = os.path.realpath(os.fsdecode(result.stdout[:-1] if result.stdout.endswith(b'\n') else result.stdout))
        self.prefix = os.path.relpath(folder, self.root).replace(os.sep, '/')
        if self.prefix == '.':
            self.prefix = ''
        self.folder = self.root
        head = self.run(['rev-parse', '--verify', '--quiet', 'HEAD^{commit}'], check=False)
        self.head = head.stdout.decode('ascii').strip() if head.returncode == 0 else None

    def run(self, args, *, input=None, check=True, output_limit=None):
        limit = self.limit if output_limit is None else output_limit
        command = ['git', '--no-optional-locks', '-C', self.folder,
                   '-c', 'core.quotePath=true', '-c', 'core.fsmonitor=false',
                   '-c', 'core.untrackedCache=false', '-c', 'core.hooksPath=' + os.devnull,
                   '-c', 'core.attributesFile=' + os.devnull, '-c', 'status.relativePaths=false'] + args
        kwargs = dict(capture_output=True, text=False, env=self.env, input=input, timeout=min(30, self.guard.remaining()))
        try:
            result = self.runner(command, **kwargs) if self.runner else _default_run(command, output_limit=limit, check=self.guard, **kwargs)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError('Git material command failed: ' + str(exc)) from exc
        self.guard()
        if not isinstance(result.stdout, bytes) or not isinstance(result.stderr, bytes):
            raise ValueError('Material runner must return bytes and honor text=False')
        if len(result.stdout) > limit or len(result.stderr) > limit:
            raise ValueError('Git output limit exceeded; material scan incomplete')
        if check and result.returncode:
            raise ValueError('Git material command failed: ' + result.stderr.decode('utf-8', 'replace')[:500])
        return result

    def paths(self):
        return ['--', ':(literal)' + self.prefix + '/'] if self.prefix else ['--', '.']

    def relative(self, path):
        name = path.decode('utf-8', 'surrogateescape') if os.name == 'nt' else os.fsdecode(path)
        prefix = self.prefix + '/' if self.prefix else ''
        if not name.startswith(prefix):
            raise ValueError('Git returned a path outside the requested folder')
        return _relative(name[len(prefix):])

    def resolve(self, name):
        if not name or name.startswith('-') or '\0' in name or '\n' in name:
            raise ValueError('Invalid Git revision: ' + repr(name))
        return self.run(['rev-parse', '--verify', '--end-of-options', name + '^{commit}']).stdout.decode('ascii').strip()


def _relative(path):
    if not isinstance(path, str) or not path or '\0' in path or os.path.isabs(path):
        raise ValueError('Expected a folder-relative material path: ' + repr(path))
    path = path.replace(os.sep, '/')
    if any(part in ('', '.', '..') for part in path.split('/')):
        raise ValueError('Material path escapes or ambiguously names the folder: ' + repr(path))
    return path


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0))


@contextmanager
def _parent_fd(folder, rel, check=None):
    """Pin each directory and refuse symlink ancestors on POSIX."""
    if check is not None:
        check()
    parts = _relative(rel).split('/')
    fds = []
    parent_ready = False
    try:
        if os.name == 'posix' and hasattr(os, 'O_NOFOLLOW'):
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            fd = os.open(folder, flags)
            fds.append(fd)
            for part in parts[:-1]:
                if check is not None:
                    check()
                fd = os.open(part, flags, dir_fd=fd)
                fds.append(fd)
            parent_ready = True
            yield fd, parts[-1]
        else:
            current = folder
            for part in parts[:-1]:
                if check is not None:
                    check()
                current = os.path.join(current, part)
                if _linked(os.lstat(current)):
                    raise ValueError('Symlink ancestor is outside the material boundary: ' + repr(rel))
            parent_ready = True
            yield None, os.path.join(current, parts[-1])
    except OSError as exc:
        if not parent_ready and isinstance(exc, FileNotFoundError):
            raise _MissingParent('Material parent directory no longer exists: ' + repr(rel)) from exc
        raise ValueError('Cannot safely read material path ' + repr(rel) + ': ' + str(exc)) from exc
    finally:
        for fd in reversed(fds):
            os.close(fd)


class _MissingParent(ValueError):
    pass


def _read(folder, path, limit=None, check=None):
    try:
        return _read_existing(folder, path, limit, check)
    except _MissingParent:
        return dict(mode='000000', size=0, sha256=_digest(b''), data=b'', mtime_ns=None)


def _file_state(info):
    return (info.st_mode, info.st_dev, info.st_ino, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _same_open_file(path_info, handle_info):
    # Windows stat and fstat can report different ctime and permission bits.
    # Check the shared identity across APIs and compare full snapshots within each.
    if os.name != 'nt':
        return _file_state(path_info) == _file_state(handle_info)
    return (stat.S_ISREG(handle_info.st_mode) and os.path.samestat(path_info, handle_info)
            and path_info.st_size == handle_info.st_size
            and path_info.st_mtime_ns == handle_info.st_mtime_ns
            and path_info.st_nlink == handle_info.st_nlink)


def _read_existing(folder, path, limit=None, check=None):
    with _parent_fd(folder, path, check) as (parent, name):
        kw = {'dir_fd': parent} if parent is not None else {}
        try:
            before = os.stat(name, follow_symlinks=False, **kw)
        except FileNotFoundError:
            return dict(mode='000000', size=0, sha256=_digest(b''), data=b'', mtime_ns=None)
        mode = before.st_mode
        if stat.S_ISLNK(mode):
            data = os.fsencode(os.readlink(name, **kw))
            return dict(mode='120000', size=len(data), sha256=_digest(data), data=data, mtime_ns=before.st_mtime_ns)
        if stat.S_ISDIR(mode):
            return dict(mode='040000', size=0, sha256=None, data=None, mtime_ns=before.st_mtime_ns, reason='directory or submodule content not expanded')
        if not stat.S_ISREG(mode):
            raise ValueError('Unsupported special file: ' + repr(path))
        digest = hashlib.sha256()
        chunks = []
        size = 0
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        fd = os.open(name, flags, **kw)
        with os.fdopen(fd, 'rb') as source:
            opened = os.fstat(source.fileno())
            if not _same_open_file(before, opened):
                raise ValueError('Material changed while opening: ' + repr(path))
            while True:
                if check is not None:
                    check()
                chunk = source.read(65536)
                if check is not None:
                    check()
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
                if limit is not None and size <= limit:
                    chunks.append(chunk)
            after = os.fstat(source.fileno())
        if (size != before.st_size or _file_state(opened) != _file_state(after)
                or _file_state(before) != _file_state(os.stat(name, follow_symlinks=False, **kw))):
            raise ValueError('Material changed while reading: ' + repr(path))
        return dict(mode='100755' if mode & 0o111 else '100644', size=size,
                    sha256=digest.hexdigest(), data=b''.join(chunks) if limit is not None and size <= limit else None,
                    mtime_ns=before.st_mtime_ns)


def _baseline(git, spec):
    base = {'kind': 'uncommitted', 'spec': spec, 'head': git.head}
    if spec is None or spec == 'HEAD':
        base['from'] = git.head or git.run(['hash-object', '-t', 'tree', '--stdin'], input=b'').stdout.decode('ascii').strip()
        base['to'] = 'working-tree'
        return base
    if not isinstance(spec, str) or spec.count('...') > 1 or '....' in spec:
        raise ValueError('Invalid Git diff range')
    delimiter = '...' if '...' in spec else '..' if '..' in spec else None
    if delimiter:
        parts = spec.split(delimiter)
        if len(parts) != 2 or not all(parts):
            raise ValueError('Git diff ranges must contain two explicit revisions')
        left, right = (git.resolve(p) for p in parts)
        base['kind'] = 'range-three-dot' if delimiter == '...' else 'range-two-dot'
    else:
        if not git.head:
            raise ValueError('A committed baseline requires an existing HEAD')
        left, right = git.resolve(spec), git.head
        base['kind'] = 'base'
    if delimiter == '...' or delimiter is None:
        left = git.run(['merge-base', left, right]).stdout.decode('ascii').strip()
    base.update({'from': left, 'to': right})
    return base


def _changes(git, baseline):
    args = ['diff', '--raw', '-z', '--no-renames', '--abbrev=64', '--no-ext-diff', '--no-textconv', baseline['from']]
    if baseline['to'] != 'working-tree':
        args.append(baseline['to'])
    raw = git.run(args + git.paths()).stdout.split(b'\0')
    changes = {}
    for i in range(0, len(raw) - 1, 2):
        git.guard()
        if not raw[i]:
            continue
        fields = raw[i].decode('ascii').split()
        if len(fields) != 5 or not fields[0].startswith(':'):
            raise ValueError('Malformed Git raw diff; material scan incomplete')
        path = git.relative(raw[i + 1])
        status = 'U' if fields[4] == 'U' or changes.get(path, {}).get('status') == 'U' else fields[4]
        changes[path] = dict(path=path, old_mode=fields[0][1:], new_mode=fields[1],
                             old_oid=fields[2].strip('0') and fields[2] or None,
                             new_oid=fields[3].strip('0') and fields[3] or None, status=status)
    if baseline['to'] == 'working-tree':
        conflicts = git.run(['ls-files', '--unmerged', '-z'] + git.paths()).stdout
        for conflict in conflicts.split(b'\0'):
            git.guard()
            if conflict:
                metadata, path = conflict.split(b'\t', 1)
                rel = git.relative(path)
                if rel not in changes:
                    changes[rel] = dict(path=rel, old_mode='000000', new_mode=None, old_oid=None, new_oid=None)
                changes[rel]['status'] = 'U'
        untracked = git.run(['ls-files', '--others', '--exclude-standard', '-z'] + git.paths()).stdout
        for path in untracked.split(b'\0'):
            git.guard()
            if path:
                rel = git.relative(path)
                changes[rel] = dict(path=rel, old_mode='000000', new_mode=None, old_oid=None, new_oid=None, status='?')
    return changes


def _objects(git, changes, max_bytes):
    ids = sorted({f[k] for f in changes for k in ('old_oid', 'new_oid') if f.get(k) and f.get(k.replace('oid', 'mode')) != '160000'})
    if not ids:
        return {}
    payload = ('\n'.join(ids) + '\n').encode('ascii')
    checked = git.run(['cat-file', '--batch-check=%(objectname) %(objecttype) %(objectsize)'], input=payload).stdout
    objects = {}
    # The file-count budget bounds path metadata. Blob responses use a separate
    # byte budget that includes Git's header and newline for each object.
    batch_limit = min(_GIT_OUTPUT_MAX_BYTES, max_bytes + 4096)
    batch = []
    batch_size = 0
    budget = max_bytes * 2
    lines = checked.splitlines()
    if len(lines) != len(ids):
        raise ValueError('Malformed Git blob metadata response')
    for expected, line in zip(ids, lines):
        git.guard()
        parts = line.decode('ascii').split()
        if len(parts) != 3 or parts[:2] != [expected, 'blob'] or not parts[2].isdigit():
            raise ValueError('Cannot read Git blob; material scan incomplete')
        oid, _, size_text = parts
        size = int(size_text)
        objects[oid] = {'size': size, 'data': None, 'oid': oid}
        framed = len(line) + size + 2
        if size > min(budget, max_bytes) or framed > batch_limit:
            continue
        if batch_size + framed > batch_limit:
            _read_blob_batch(git, batch, objects, batch_limit)
            batch = []
            batch_size = 0
        batch.append(oid)
        batch_size += framed
        budget -= size
    if batch:
        _read_blob_batch(git, batch, objects, batch_limit)
    return objects


def _read_blob_batch(git, batch, objects, limit):
    payload = ('\n'.join(batch) + '\n').encode('ascii')
    data = git.run(['cat-file', '--batch'], input=payload, output_limit=limit).stdout
    pos = 0
    for oid in batch:
        git.guard()
        size = objects[oid]['size']
        header = f'{oid} blob {size}\n'.encode('ascii')
        if not data.startswith(header, pos):
            raise ValueError('Malformed Git blob response')
        start = pos + len(header)
        end = start + size
        if data[end:end + 1] != b'\n':
            raise ValueError('Truncated Git blob response')
        value = data[start:end]
        objects[oid].update(data=value, sha256=_digest(value))
        pos = end + 1
    if pos != len(data):
        raise ValueError('Malformed Git blob response')


def _patch(path, old, new, old_mode, new_mode, check):
    check()
    label = _json(path)
    header = 'diff --git ' + _json('a/' + path) + ' ' + _json('b/' + path) + '\n'
    if old_mode != new_mode:
        header += 'old mode ' + old_mode + '\nnew mode ' + new_mode + '\n'
    for value in (old, new):
        if b'\0' in value:
            return header + 'Binary content omitted for ' + label + '\n', 'binary content'
    try:
        left, right = old.decode('utf-8'), new.decode('utf-8')
    except UnicodeDecodeError:
        return header + 'Non-UTF-8 content omitted for ' + label + '\n', 'non-UTF-8 content'
    lines = difflib.unified_diff(left.splitlines(keepends=True), right.splitlines(keepends=True),
                                 fromfile='/dev/null' if old_mode == '000000' else _json('a/' + path),
                                 tofile='/dev/null' if new_mode == '000000' else _json('b/' + path))
    chunks = [header]
    for line in lines:
        check()
        chunks.append(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n')
    return ''.join(chunks), None


def _working_tree_context(folder, item, baseline, max_bytes, available, guard):
    """An explicit file overlapping a patch is context, not another diff."""
    path = item['path']
    value = _read(folder, path, max_bytes, guard)
    if value['mode'] == '000000':
        raise ValueError('Explicit material file disappeared: ' + repr(path))
    if baseline['to'] == 'working-tree' and (
            item['sha256'] != value['sha256'] or item['size'] != value['size']
            or (item['new_mode'] != '160000' and item['new_mode'] != value['mode'])):
        raise ValueError('Material changed between patch and context: ' + repr(path))
    context = {key: value[key] for key in ('mode', 'size', 'sha256')}
    data = value['data']
    reason, text = None, ''
    if value['mode'] == '040000':
        reason = 'submodule or directory content not expanded'
    elif data is None:
        reason = 'content exceeds material byte budget'
    elif b'\0' in data:
        reason = 'binary content'
    else:
        try:
            text = ('# Working-tree context (--material), outside the patch: ' + _json(path) + '\n'
                    + data.decode('utf-8') + '\n# End working-tree context\n')
            if len(text.encode('utf-8')) > available:
                text, reason = '', 'rendered context exceeds material byte budget'
        except UnicodeDecodeError:
            reason = 'non-UTF-8 content'
    context.update(included=reason is None, reason=reason)
    item['working_tree_context'] = context
    return text


def build_materials(folder, task, diff_spec=None, explicit_files=(), runner=None,
                    max_bytes=8388608, max_files=100000, check=None, max_seconds=30):
    """Return declared material text, stable content fingerprint and omissions.

    None/HEAD compares HEAD (or the empty tree) to working files plus untracked
    files. A single base compares merge-base(base, HEAD) to HEAD. A..B compares
    endpoints; A...B compares merge-base(A,B) to B. 'none' disables automatic
    diffs while retaining explicit_files. Overlaps keep the selected patch
    and a separately labeled working-tree context under one path. Binary and undecodable bodies
    are hashed and marked omitted. A partial manifest is never complete.
    The whole operation has a cooperative monotonic max_seconds budget (30s by
    default). Optional check() runs between traversal/read/render steps and may
    raise the caller's cancellation exception, which propagates unchanged.
    """
    guard = _Guard(check, max_seconds)
    started = guard.started
    _limits(max_files, max_bytes)
    folder = _folder(folder)
    if not isinstance(task, str):
        raise ValueError('task must be text')
    git = _Git(folder, runner, max_files, guard)
    scope = {'folder': folder, 'repository': git.root, 'relative_folder': git.prefix,
             'coverage': 'tracked changes and non-ignored untracked files' if git.root else 'explicit files only'}
    omissions = []
    if diff_spec == 'none':
        scope['coverage'] = 'explicit files only'
        baseline = {'kind': 'none', 'spec': 'none', 'head': git.head, 'from': None, 'to': None}
        changes = {}
    elif git.root:
        baseline = _baseline(git, diff_spec)
        changes = _changes(git, baseline)
    else:
        if diff_spec is not None:
            raise ValueError('An explicit Git diff requires a repository')
        baseline = {'kind': 'non-git', 'spec': None, 'head': None, 'from': None, 'to': None}
        changes = {}
    overlaps = set()
    for value in explicit_files:
        guard()
        name = os.fspath(value)
        if os.path.isabs(name):
            name = os.path.relpath(name, folder)
        name = _relative(name)
        # Validate missing paths and symlink ancestors even if the manifest limit is hit.
        with _parent_fd(folder, name, guard) as (fd, leaf):
            if not os.path.lexists(os.path.join(folder, name)):
                raise ValueError('Explicit material file does not exist: ' + repr(name))
        if name not in changes:
            changes[name] = dict(path=name, old_mode='000000', new_mode=None, old_oid=None, new_oid=None, status='explicit')
        elif changes[name]['status'] != 'explicit':
            overlaps.add(name)
    files = [changes[k] for k in sorted(changes)]
    if len(files) > max_files:
        omissions.append({'reason': 'file limit exceeded', 'count': len(files) - max_files,
                          'paths': [f['path'] for f in files[max_files:]]})
        files = files[:max_files]
    scanned = time.monotonic()
    objects = _objects(git, files, max_bytes) if git.root else {}
    parts = []
    used = 0
    for item in files:
        guard()
        old = objects.get(item['old_oid'], {'size': 0, 'data': b'', 'sha256': _digest(b'')})
        if baseline['to'] == 'working-tree' or item['status'] == 'explicit':
            new = _read(folder, item['path'], max_bytes, guard)
            # A native Windows stat cannot represent Unix execute permissions.
            # Keep the mode supplied by Git only while this is still a regular file.
            tracked_mode = (os.name == 'nt' and item['new_mode'] in ('100644', '100755')
                            and new['mode'] in ('100644', '100755'))
            if item['new_mode'] != '160000' and not tracked_mode:
                item['new_mode'] = new['mode']
        else:
            new = objects.get(item['new_oid'], {'size': 0, 'data': b'', 'sha256': _digest(b'')})
        item.update(old_size=old['size'], size=new['size'], old_sha256=old.get('sha256'), sha256=new.get('sha256'))
        reason = None
        if item['old_mode'] == '160000' or item['new_mode'] in ('160000', '040000'):
            reason = 'submodule or directory content not expanded'
        elif item['status'] == 'U':
            reason = 'unmerged index entry'
        elif old['data'] is None or new['data'] is None:
            reason = 'content exceeds material byte budget'
        if reason:
            text = '# Omitted ' + _json(item['path']) + ': ' + reason + '\n'
        else:
            text, reason = _patch(item['path'], old['data'], new['data'], item['old_mode'], item['new_mode'], guard)
        size = len(text.encode('utf-8'))
        # Reserve a short truthful summary when the byte budget is exhausted.
        if used + size > max_bytes - 128:
            reason = reason or 'rendered diff exceeds material byte budget'
            text = ''
        if text:
            parts.append(text)
            used += size
        item.update(included=reason is None, reason=reason)
        if reason:
            omissions.append({'path': item['path'], 'reason': reason})
    # Allocate the existing byte budget to patches before appending any
    # overlapping context. One path still consumes only one file slot.
    if overlaps:
        for item in files:
            if item['path'] not in overlaps:
                continue
            text = _working_tree_context(folder, item, baseline, max_bytes, max_bytes - used - 128, guard)
            parts.append(text)
            used += len(text.encode('utf-8'))
            reason = item['working_tree_context']['reason']
            if reason:
                omissions.append({'path': item['path'], 'source': 'working-tree-context', 'reason': reason})
    inline_diff = bool(re.search(
        r'(?m)^--- [^\n]+\n\+\+\+ [^\n]+\n@@ -[0-9]+(?:,[0-9]+)? \+[0-9]+(?:,[0-9]+)? @@[^\n]*\n[ +\-]'
        r'|^diff --git [^\n]+\n(?:old mode [0-7]{6}\nnew mode [0-7]{6}|new file mode [0-7]{6}|deleted file mode [0-7]{6})', task))
    empty = not changes and not inline_diff
    if empty:
        parts.append('No changes in the requested scope. No committed change was implicitly selected.\n')
    if inline_diff:
        scope['inline_diff_in_task'] = True
    if omissions:
        parts.append('Material collection is incomplete; see manifest omissions.\n')
    manifest = {'version': VERSION, 'baseline': baseline, 'files': files, 'omissions': omissions,
                'scope': scope, 'task_sha256': _digest(task.encode('utf-8', 'surrogatepass')),
                'limits': {'max_bytes': max_bytes, 'max_files': max_files}}
    text = ''.join(parts)
    fingerprint = _digest(_json(manifest).encode('utf-8'))
    guard()
    return {'text': text, 'manifest': manifest, 'fingerprint': fingerprint,
            'complete': not omissions, 'empty': empty, 'scope': scope,
            'timings': {'scan_seconds': scanned - started, 'render_seconds': time.monotonic() - scanned,
                        'total_seconds': time.monotonic() - started}}


def _bundle_payload(materials, check=None):
    encoder = json.JSONEncoder(ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)
    output = io.StringIO()
    size = 0
    next_check = 65536
    for chunk in encoder.iterencode({'version': _BUNDLE_VERSION, 'materials': materials}):
        size += len(chunk)  # ASCII escapes preserve even surrogateescaped manifest paths.
        if size > MATERIAL_BUNDLE_MAX_BYTES:
            raise ValueError('Material bundle storage byte limit exceeded')
        if check is not None and size >= next_check:
            check()
            next_check = size + 65536
        output.write(chunk)
    return output.getvalue()


def encode_material_bundle(materials):
    """Serialize a build_materials result without re-rendering or rebasing it."""
    payload = _bundle_payload(materials)
    prefix = '{"sha256":"' + _digest(payload.encode('ascii')) + '",'
    if len(prefix) + len(payload) - 1 > MATERIAL_BUNDLE_MAX_BYTES:
        raise ValueError('Material bundle storage byte limit exceeded')
    return prefix + payload[1:]


def _read_bundle(folder, path, check):
    with _parent_fd(folder, path, check) as (parent, name):
        kw = {'dir_fd': parent} if parent is not None else {}
        before = os.stat(name, follow_symlinks=False, **kw)
        if not stat.S_ISREG(before.st_mode) or _linked(before) or before.st_nlink != 1:
            raise ValueError('Material bundle must be an unlinked regular file')
        if before.st_size > MATERIAL_BUNDLE_MAX_BYTES:
            raise ValueError('Material bundle storage byte limit exceeded')
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        fd = os.open(name, flags, **kw)
        with os.fdopen(fd, 'rb') as source:
            opened = os.fstat(source.fileno())
            if not _same_open_file(before, opened):
                raise ValueError('Material bundle changed while opening')
            data = bytearray()
            left = before.st_size + 1
            while left:
                check()
                chunk = source.read(min(left, 65536))
                if not chunk:
                    break
                data.extend(chunk)
                left -= len(chunk)
            if (len(data) != before.st_size or _file_state(os.fstat(source.fileno())) != _file_state(opened)
                    or _file_state(before) != _file_state(os.stat(name, follow_symlinks=False, **kw))):
                raise ValueError('Material bundle changed while reading')
    return data


def _unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate material bundle JSON key')
    return result


def _bundle_fields(value, keys):
    return isinstance(value, dict) and value.keys() == set(keys.split())


def _bundle_path(value):
    return _relative(value) == value


def _bundle_file_omissions(files, check):
    previous = ''
    omissions = []
    context_omissions = []
    for item in files:
        check()
        fields = 'path old_mode new_mode old_oid new_oid status old_size size old_sha256 sha256 included reason'
        if isinstance(item, dict) and 'working_tree_context' in item:
            fields += ' working_tree_context'
        if not _bundle_fields(item, fields):
            raise ValueError('Invalid material bundle file entry')
        path = item['path']
        if not _bundle_path(path) or path <= previous:
            raise ValueError('Invalid or repeated material bundle file path')
        previous = path
        if (any(not isinstance(item[key], str) or not re.fullmatch(r'[0-7]{6}', item[key])
                for key in ('old_mode', 'new_mode'))
                or any(type(item[key]) is not int or item[key] < 0 for key in ('old_size', 'size'))
                or any(item[key] is not None and (
                    not isinstance(item[key], str) or not re.fullmatch(r'[0-9a-f]+', item[key])
                    or len(item[key]) not in lengths) for key, lengths in (
                        ('old_oid', (40, 64)), ('new_oid', (40, 64)), ('old_sha256', (64,)), ('sha256', (64,))))
                or not isinstance(item['status'], str) or not item['status']):
            raise ValueError('Invalid material bundle file metadata')
        reason = item['reason']
        if item['included'] is not (reason is None) or (reason is not None and (not isinstance(reason, str) or not reason)):
            raise ValueError('Invalid material bundle file inclusion')
        if reason is not None:
            omissions.append({'path': path, 'reason': reason})
        if 'working_tree_context' in item:
            context = item['working_tree_context']
            if (item['status'] == 'explicit' or not _bundle_fields(context, 'mode size sha256 included reason')
                    or context['mode'] not in ('100644', '100755', '120000', '040000')
                    or type(context['size']) is not int or context['size'] < 0
                    or (context['mode'] == '040000' and (context['included'] or context['sha256'] is not None))
                    or (context['mode'] != '040000' and (not isinstance(context['sha256'], str)
                        or not re.fullmatch(r'[0-9a-f]{64}', context['sha256'])))
                    or context['included'] is not (context['reason'] is None)
                    or (context['reason'] is not None and (not isinstance(context['reason'], str) or not context['reason']))):
                raise ValueError('Invalid material bundle working-tree context')
            if context['reason']:
                context_omissions.append({'path': path, 'source': 'working-tree-context', 'reason': context['reason']})
    return omissions + context_omissions


def _validate_bundle(materials, task, max_bytes, max_files, check):
    if not _bundle_fields(materials, 'text manifest fingerprint complete empty scope timings'):
        raise ValueError('Invalid material bundle result')
    manifest = materials['manifest']
    if (not _bundle_fields(manifest, 'version baseline files omissions scope task_sha256 limits')
            or type(manifest['version']) is not int or manifest['version'] != VERSION):
        raise ValueError('Invalid material bundle manifest')
    if manifest['task_sha256'] != _digest(task.encode('utf-8', 'surrogatepass')):
        raise ValueError('Material bundle task does not match')
    limits = manifest['limits']
    if not _bundle_fields(limits, 'max_bytes max_files'):
        raise ValueError('Invalid material bundle limits')
    _limits(limits['max_files'], limits['max_bytes'])
    text, files, omissions = materials['text'], manifest['files'], manifest['omissions']
    if not isinstance(text, str) or not isinstance(files, list) or not isinstance(omissions, list):
        raise ValueError('Invalid material bundle text or file lists')
    if len(text.encode('utf-8')) > min(max_bytes, limits['max_bytes']):
        raise ValueError('Material bundle text exceeds material byte budget')
    if len(files) > min(max_files, limits['max_files']):
        raise ValueError('Material bundle file limit exceeded')
    scope = manifest['scope']
    if not isinstance(scope, dict) or materials['scope'] != scope:
        raise ValueError('Material bundle source scope mismatch')
    required_scope = 'folder repository relative_folder coverage'
    if 'inline_diff_in_task' in scope:
        if scope['inline_diff_in_task'] is not True:
            raise ValueError('Invalid material bundle inline diff flag')
        required_scope += ' inline_diff_in_task'
    if (not _bundle_fields(scope, required_scope)
            or not isinstance(scope['folder'], str) or not os.path.isabs(scope['folder'])
            or (scope['repository'] is not None and (
                not isinstance(scope['repository'], str) or not os.path.isabs(scope['repository'])))
            or (scope['relative_folder'] != '' and not _bundle_path(scope['relative_folder']))
            or scope['coverage'] not in ('explicit files only', 'tracked changes and non-ignored untracked files')):
        raise ValueError('Invalid material bundle source scope')
    baseline = manifest['baseline']
    if (not _bundle_fields(baseline, 'kind spec head from to')
            or baseline['kind'] not in ('none', 'non-git', 'uncommitted', 'base', 'range-two-dot', 'range-three-dot')
            or any(baseline[key] is not None and not isinstance(baseline[key], str)
                   for key in ('spec', 'head', 'from', 'to'))):
        raise ValueError('Invalid material bundle baseline')
    expected_omissions = _bundle_file_omissions(files, check)
    if omissions and isinstance(omissions[0], dict) and omissions[0].get('reason') == 'file limit exceeded':
        overflow = omissions[0]
        if (not _bundle_fields(overflow, 'reason count paths') or type(overflow['count']) is not int
                or not isinstance(overflow['paths'], list) or overflow['count'] != len(overflow['paths'])
                or overflow['count'] < 1 or len(files) != limits['max_files']):
            raise ValueError('Invalid material bundle file limit omission')
        previous = files[-1]['path']
        for path in overflow['paths']:
            check()
            if not _bundle_path(path) or path <= previous:
                raise ValueError('Invalid material bundle omitted file path')
            previous = path
        expected_omissions.insert(0, overflow)
    if omissions != expected_omissions or materials['complete'] is not (not omissions):
        raise ValueError('Material bundle completeness or omission mismatch')
    if materials['empty'] is not (not files and 'inline_diff_in_task' not in scope):
        raise ValueError('Material bundle empty flag mismatch')
    timings = materials['timings']
    if (not _bundle_fields(timings, 'scan_seconds render_seconds total_seconds')
            or any(type(value) not in (int, float) or value < 0
                   or (type(value) is float and not math.isfinite(value)) for value in timings.values())):
        raise ValueError('Invalid material bundle timings')
    if materials['fingerprint'] != _digest(_json(manifest).encode('ascii')):
        raise ValueError('Material bundle manifest fingerprint mismatch')


def load_material_bundle(folder, task, path, *, max_bytes=8388608, max_files=100000, check=None):
    """Read a bounded child-local bundle while retaining its original source scope."""
    guard = _Guard(check, 30)
    _limits(max_files, max_bytes)
    if not isinstance(task, str):
        raise ValueError('task must be text')
    name = _relative(os.fspath(path))
    if os.name == 'nt' and (':' in name or any(part.endswith(('.', ' ')) for part in name.split('/'))):
        raise ValueError('Expected a folder-relative material bundle path')
    data = _read_bundle(_folder(folder), name, guard)
    guard()
    try:
        envelope = json.loads(data, object_pairs_hook=_unique_json_object)
    except (ValueError, RecursionError) as exc:
        raise ValueError('Invalid material bundle JSON') from exc
    if (not _bundle_fields(envelope, 'version materials sha256')
            or type(envelope['version']) is not int or envelope['version'] != _BUNDLE_VERSION):
        raise ValueError('Invalid material bundle envelope')
    materials = envelope['materials']
    try:
        payload = _bundle_payload(materials, guard)
    except RecursionError as exc:
        raise ValueError('Invalid material bundle nesting') from exc
    if envelope['sha256'] != _digest(payload.encode('ascii')):
        raise ValueError('Material bundle integrity check failed')
    _validate_bundle(materials, task, max_bytes, max_files, guard)
    guard()
    return materials


def _walk(folder, max_files, check):
    count = 0
    stack = ['']
    while stack:
        check()
        relative = stack.pop()
        with os.scandir(os.path.join(folder, relative)) as entries:
            for entry in entries:
                check()
                if entry.name == '.git':
                    continue
                path = '/'.join(p for p in (relative, entry.name) if p)
                count += 1
                if count > max_files:
                    raise ValueError('Snapshot scan limit exceeded; scan incomplete')
                if entry.is_dir(follow_symlinks=False):
                    stack.append(path)
                else:
                    yield path


def snapshot(folder, runner=None, max_files=100000, check=None, max_seconds=30):
    """Return HEAD and comparable content signatures; reject partial scans.

    Git snapshots contain changed/untracked paths (including both rename sides).
    Non-Git snapshots include every regular file and symlink, excluding .git;
    directories also consume the scan budget. Symlink targets are never opened.
    max_seconds bounds the entire operation cooperatively; check() supports
    caller cancellation/deadlines between directory entries and read chunks.
    """
    guard = _Guard(check, max_seconds)
    _limits(max_files)
    folder = _folder(folder)
    git = _Git(folder, runner, max_files, guard)
    statuses = {}
    if git.root:
        tokens = git.run(['status', '--porcelain=v1', '-z', '-uall'] + git.paths()).stdout.split(b'\0')
        index = 0
        while index < len(tokens) and tokens[index]:
            guard()
            token = tokens[index]
            index += 1
            if len(token) < 4 or token[2:3] != b' ':
                raise ValueError('Malformed Git status; snapshot incomplete')
            status = token[:2].decode('ascii')
            statuses[git.relative(token[3:])] = status
            if 'R' in status or 'C' in status:
                if index >= len(tokens) or not tokens[index]:
                    raise ValueError('Truncated Git rename status; snapshot incomplete')
                old = tokens[index]
                index += 1
                prefix = git.prefix + '/' if git.prefix else ''
                if old.startswith(os.fsencode(prefix)):
                    statuses[git.relative(old)] = status + '<-'
            if len(statuses) > max_files:
                raise ValueError('Snapshot file limit exceeded; scan incomplete')
    else:
        try:
            statuses = {path: '' for path in _walk(folder, max_files, guard)}
        except OSError as exc:
            raise ValueError('Snapshot scan incomplete: ' + str(exc)) from exc
    entries = {}
    for path, state in statuses.items():
        guard()
        value = _read(folder, path, check=guard)
        if value['mode'] == '040000':
            raise ValueError('Snapshot incomplete: submodule or directory content was not scanned: ' + repr(path))
        entries[path] = (state, (value['size'], value['mtime_ns'], value['mode'], value['sha256']))
    guard()
    return git.head or '', entries
