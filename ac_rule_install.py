"""Short, reversible references to one collaboration policy in host instruction files."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import shlex
import sys
import tempfile
import uuid

from ac_package import _locked, _sync_dir
from ac_private import _path, secure_directory, secure_file

HOSTS = {
    'claude': '.claude/CLAUDE.md',
    'codex-personal': '.codex-personal/AGENTS.md',
    'codex': '.codex/AGENTS.md',
    'antigravity': '.gemini/config/AGENTS.md',
    'dsh': '.dsh/AGENTS.md',
}
START = '<!-- agent-collab:begin'
END = '<!-- agent-collab:end -->'
BLOCK = re.compile(
    r'^<!-- agent-collab:begin v1 (new|existing) (\d) ([a-f0-9]{64}) -->\r?\n'
    r'(.*?)^<!-- agent-collab:end -->[ \t]*(?:\r?\n|\Z)', re.M | re.S)
MAX_BYTES = 1024 * 1024


def _body(root):
    if any(ch in str(root) for ch in '\n\r`'):
        raise ValueError('安装路径不能包含换行或反引号')
    entry = str(root / 'agent-collab')
    if os.name == 'nt':
        def quote(value):
            return "'" + value.replace("'", "''") + "'"
        cmd = f'& {quote(sys.executable)} -X utf8 -B {quote(entry)}'
    else:
        cmd = 'python3 -B ' + shlex.quote(entry)
    return (
        '## 多助手协作 · agent-collab\n'
        '受邀助手只完成本次任务，独立判断，向主助手返回证据和分歧，不转派。\n'
        '作为主助手，在用户要求协作或遇到架构、方向、里程碑、重构、持续受阻、发布、重大取舍时，'
        '先读取下列统一规则和当前模式。日常小任务直接完成。\n'
        f'- 规则文件 `{root / "COLLABORATION.md"}`，技能入口 `{root / "SKILL.md"}`。\n'
        f'- 运行 `{cmd} rules show` 查看当前模式与规则。\n'
        'manual 仅按要求协作，suggest 先建议并等授权，auto 仅限已有授权范围和预算。已有明确授权时不重复确认。'
        '无法核实授权时不自动派发。仅通过 agent-collab 后台调用，用户只与主助手交互。\n'
    )


def _hash(body, origin, pad):
    return hashlib.sha256(f'{origin}:{pad}:{body}'.encode()).hexdigest()


def _block(body, origin, pad, newline):
    marker = f'{START} v1 {origin} {pad} {_hash(body, origin, pad)} -->'
    return (marker + '\n' + body + END + '\n').replace('\n', newline)


def _split(text):
    """Remove exactly our separators and block. Reject ambiguous or hand-edited text."""
    if 'agent-collab:begin' not in text and 'agent-collab:end' not in text:
        return None
    match = BLOCK.search(text)
    if not match or text.count('agent-collab:begin') != 1 or text.count('agent-collab:end') != 1:
        raise ValueError('规则标记不完整或重复')
    origin, pad, checksum, body = match.groups()
    pad = int(pad)
    body = body.replace('\r\n', '\n')
    if pad > 2 or _hash(body, origin, pad) != checksum:
        raise ValueError('托管区已被手动编辑，请先保留改动并修复标记')
    newline = '\r\n' if '\r\n' in match[0] else '\n'
    before = text[:match.start()]
    if not before.endswith(newline * pad):
        raise ValueError('托管区前的分隔符已改变')
    return before[:len(before)-len(newline)*pad], text[match.end():], origin, pad, body, newline


def _safe_path(path):
    for part in [*reversed(path.parents), path]:
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError(f'不修改链接或重定向路径 {part}')
        if part != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f'上级路径不是目录 {part}')


def _snapshot(path):
    _safe_path(path)
    try:
        info = path.stat()
    except FileNotFoundError:
        return None, 0o600
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
        raise ValueError('目标须是 1 MiB 以内的独立普通文件')
    if os.name == 'posix' and info.st_uid != os.geteuid():
        raise ValueError('不能改写其他用户的全局指令')
    data = path.read_bytes()
    if b'\x00' in data:
        raise ValueError('不支持二进制全局指令')
    # Windows projects the read-only attribute onto all three permission classes.
    mode = stat.S_IMODE(info.st_mode)
    return data, mode & 0o600 if os.name == 'nt' else mode


@dataclass
class Change:
    path: Path
    before: bytes | None
    after: bytes | None
    mode: int


def _plan(path, body, operation):
    data, mode = _snapshot(path)
    raw = (data or b'').decode('utf-8')
    bom = '\ufeff' if raw.startswith('\ufeff') else ''
    text = raw[len(bom):]
    existing = _split(text)
    after = data
    if existing:
        before, tail, origin, pad, current, newline = existing
        state = 'current' if body == current else 'outdated'
        if operation == 'uninstall':
            after = (bom + before + tail).encode()
            if origin == 'new' and not after:
                after = None
        elif operation == 'update' and state == 'outdated':
            after = (bom + before + newline * pad + _block(body, origin, pad, newline) + tail).encode()
    else:
        state = 'absent'
        if operation == 'install':
            newline = '\r\n' if '\r\n' in text else '\n'
            pad = 0 if not text or text.endswith(newline * 2) else 1 if text.endswith(newline) else 2
            block = _block(body, 'new' if data is None else 'existing', pad, newline)
            after = (raw + newline * pad + block).encode()
    return state, Change(path, data, after, mode)


def _write(change):
    path = change.path
    _safe_path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _snapshot(path) != (change.before, change.mode if change.before is not None else 0o600):
        raise ValueError(f'指令文件已变化，拒绝覆盖 {path}')
    if change.after is None:
        path.unlink()
        return
    fd, temp = tempfile.mkstemp(prefix='.agent-collab-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(change.after)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == 'nt':
            secure_file(temp)
        else:
            os.chmod(temp, change.mode & 0o777)
        if _snapshot(path) != (change.before, change.mode if change.before is not None else 0o600):
            raise ValueError(f'指令文件已变化，拒绝覆盖 {path}')
        os.replace(temp, path)
    finally:
        if os.path.lexists(temp):
            os.unlink(temp)


def _apply(changes, backup_root):
    secure_directory(backup_root)
    with _locked(backup_root / 'instructions'):
        backup = backup_root / uuid.uuid4().hex
        secure_directory(backup)
        for name, change in changes.items():
            if change.before is not None:
                dest = backup / (name + '.md')
                secure_file(dest)
                with dest.open('wb') as f:
                    f.write(change.before)
                    f.flush()
                    os.fsync(f.fileno())
        _sync_dir(backup)
        applied = []
        try:
            for change in changes.values():
                _write(change)
                applied.append(change)
                _sync_dir(change.path.parent)
        except BaseException as error:
            conflicts = []
            for change in reversed(applied):
                try:
                    _write(Change(change.path, change.after, change.before, change.mode))
                except (OSError, ValueError):
                    conflicts.append(str(change.path))
            if conflicts:
                raise ValueError(f'部分文件已被外部修改，未强行回滚 {conflicts}，备份 {backup}') from error
            raise
    return str(backup)


def manage(root, operation, names, home, dry_run):
    home = _path(home)
    body = _body(root)
    report = dict(operation=operation, dry_run=dry_run, hosts=[], changed=[], backup=None)
    if dry_run and operation in ('install', 'update'):
        report['guidance'] = body
    changes = {}
    for name in names:
        path = home / HOSTS[name]
        row = dict(host=name, path=str(path))
        report['hosts'].append(row)
        try:
            state, change = _plan(path, body, operation)
            row['state'] = state
            skill = path.parent / 'skills' / 'agent-collab' / 'SKILL.md'
            row['same_skill'] = skill.is_file() and skill.resolve() == root / 'SKILL.md'
            override = path.with_name('AGENTS.override.md')
            if name.startswith('codex') and operation != 'uninstall' and override.is_file() and override.stat().st_size:
                raise ValueError('AGENTS.override.md 会覆盖此全局指令')
            if operation in ('install','update') and len(change.after or b'') > (24000 if name == 'antigravity' else 32768):
                raise ValueError('全局指令过长，请先精简，避免引导被截断')
            if change.before != change.after:
                if os.name == 'nt' and change.before is not None and not change.mode & stat.S_IWUSR:
                    raise ValueError('全局指令文件为只读，未更改。请先检查文件属性和写入权限。')
                changes[name] = change
                row['action'] = operation
            else:
                row['action'] = 'none'
            if operation == 'install' and state == 'outdated':
                raise ValueError('已有旧版引导，请使用 rules update')
        except (OSError, ValueError) as exc:
            row.update(state='conflict', error=str(exc), action='blocked')
    report['ok'] = not any(row['state']=='conflict' for row in report['hosts'])
    report['planned'] = list(changes)
    if report['ok'] and changes and not dry_run:
        report['backup'] = _apply(changes, home / '.local/share/agent-collab/rules-backups')
        report['changed'] = list(changes)
        for row in report['hosts']:
            if row['host'] in changes:
                row['state'] = 'absent' if operation == 'uninstall' else 'current'
    return report
