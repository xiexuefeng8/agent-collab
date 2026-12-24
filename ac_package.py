"""Deterministic, allowlisted release bundles and recoverable local installation.

Manifest hashes detect corruption, not publisher authenticity. Each directory
promotion is atomic; replacing an existing directory uses a journaled pair of
renames, so interruption can briefly leave the target absent. Recovery restores
the old directory or completes a promotion, without deleting preserved backups.
"""
from __future__ import annotations

import argparse
import ast
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tempfile
import uuid
import zipfile

from ac_private import PrivateStorageError, _path, secure_directory, secure_file

MAX_FILE = 16 * 1024 * 1024
MAX_TOTAL = 64 * 1024 * 1024
REQUIRED = {'cast.py', 'agent-collab', 'ac_policy.py', 'ac_support.py', 'ac_runs.py',
            'ac_private.py', 'ac_isolation.py', 'ac_package.py', 'agents.json',
            'SKILL.md', 'README.md', 'references/extend.md', 'LICENSE', 'UPSTREAM.json', 'CHANGELOG.md'}
REQUIRED.update('scenes/' + name + '.md' for name in ('ask', 'review', 'plan', 'check', 'work'))


class PackageError(ValueError):
    """An unsafe, incomplete or interrupted release operation."""


def _json(value):
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + '\n').encode('utf-8')


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _product_version(payload):
    try:
        for node in ast.parse(payload['cast.py']).body:
            if isinstance(node, ast.Assign) and any(isinstance(t,ast.Name) and t.id=='VERSION' for t in node.targets):
                value=ast.literal_eval(node.value)
                if isinstance(value,str) and re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+',value): return value
    except (KeyError,ValueError,SyntaxError):
        pass
    raise PackageError('Missing or invalid product version')


def _allowed(name):
    return name in REQUIRED or name in ('references/usage.md', 'COLLABORATION.md') or bool(re.fullmatch(r'ac_[a-z0-9_]+\.py', name)) or bool(re.fullmatch(r'scenes/[a-z0-9_-]+\.md', name))


def _safe_name(name):
    if not isinstance(name, str) or '\\' in name or ':' in name or not name or any(ord(c) < 32 for c in name):
        raise PackageError('Invalid archive path')
    path = PurePosixPath(name)
    if path.is_absolute() or '..' in path.parts or str(path) != name:
        raise PackageError('Archive traversal or noncanonical path refused: ' + name)
    if name != 'MANIFEST.json' and not _allowed(name):
        raise PackageError('Unexpected release file: ' + name)


def _no_links(path, missing=False):
    path = _path(path)
    for parent in list(reversed(path.parents)) + [path]:
        try:
            info = parent.lstat()
        except FileNotFoundError:
            if missing and parent == path:
                return path
            raise PackageError('Missing release path: ' + str(parent))
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400 or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
            raise PackageError('Release paths cannot be symbolic or shared hard links: ' + str(parent))
    return path


def _tree_safe(path):
    path = _no_links(path)
    if not path.is_dir():
        raise PackageError('Installation path must be a directory')
    for root, dirs, files in os.walk(path, followlinks=False):
        for name in dirs + files:
            item = Path(root) / name
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400 or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1) or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise PackageError('Installation tree contains a link or special file: ' + str(item))
    return path


def _tree_digest(path):
    """Bind a preserved version to its content and permissions, including dirs."""
    path = _tree_safe(path)
    records = []
    for root, dirs, files in os.walk(path):
        root = Path(root)
        for name in sorted(dirs + files):
            item = root / name
            info = item.stat()
            digest = None
            if item.is_file():
                hashed = hashlib.sha256()
                with item.open('rb') as stream:
                    for data in iter(lambda: stream.read(1024 * 1024), b''):
                        hashed.update(data)
                digest = hashed.hexdigest()
            records.append([item.relative_to(path).as_posix(), stat.S_IMODE(info.st_mode), digest])
    # ensure_ascii preserves non-UTF-8 filesystem names via surrogate escapes.
    return _digest(json.dumps(sorted(records), ensure_ascii=True, separators=(',', ':')).encode('ascii'))


def _validate_payload(manifest, payload):
    if not isinstance(manifest, dict) or manifest.get('schema_version') != 1 or manifest.get('layout') != 'agent-collab-skill-v1':
        raise PackageError('Unsupported release manifest')
    records = manifest.get('files')
    if not isinstance(records, dict) or set(records) != set(payload) or not REQUIRED.issubset(records):
        raise PackageError('Release manifest is incomplete or has unexpected entries')
    if manifest.get('product_version')!=_product_version(payload):
        raise PackageError('Product version does not match the included source')
    if 'ac_rules.py' in records and not payload.get('COLLABORATION.md', b'').strip():
        raise PackageError('Missing collaboration policy')
    if 'ac_discussion.py' in records and 'scenes/deliberate.md' not in records:
        raise PackageError('Missing deliberation scene')
    for name, data in payload.items():
        _safe_name(name)
        record = records[name]
        expected_mode = 0o755 if name == 'agent-collab' else 0o644
        if not isinstance(record, dict) or record.get('sha256') != _digest(data) or record.get('size') != len(data) or record.get('mode') != expected_mode:
            raise PackageError('Release checksum, size or mode mismatch: ' + name)
        if name.endswith('.py'):
            try:
                tree = ast.parse(data, filename=name)
            except (SyntaxError, ValueError) as error:
                raise PackageError('Invalid Python source: ' + name) from error
            for node in ast.walk(tree):
                imports = [alias.name for alias in node.names] if isinstance(node, ast.Import) else ([node.module] if isinstance(node, ast.ImportFrom) and node.level == 0 else [])
                for module in imports:
                    if module and module.startswith('ac_') and module.split('.')[0] + '.py' not in records:
                        raise PackageError('Missing local module dependency: ' + module)
    try:
        upstream = json.loads(payload['UPSTREAM.json'])
        if not isinstance(upstream, dict) or not all(upstream.get(k) for k in ('repository', 'commit', 'license')):
            raise ValueError('incomplete provenance')
        if not isinstance(json.loads(payload['agents.json']), list):
            raise ValueError('default registry must be a list')
    except (ValueError, TypeError) as error:
        raise PackageError('Invalid release provenance or default registry') from error


def _load_bundle(bundle):
    bundle = _no_links(bundle)
    if not bundle.is_file() or bundle.stat().st_size > MAX_TOTAL + MAX_FILE:
        raise PackageError('Release archive exceeds size limit or is not a file')
    try:
        with zipfile.ZipFile(bundle) as archive:
            members = archive.infolist()
            names = [item.filename for item in members]
            if len(members) > 512 or len(set(names)) != len(names) or names.count('MANIFEST.json') != 1:
                raise PackageError('Duplicate, missing or excessive archive members')
            total = 0
            for item in members:
                _safe_name(item.filename)
                mode = item.external_attr >> 16
                if item.is_dir() or stat.S_IFMT(mode) not in (0, stat.S_IFREG) or item.flag_bits & 1:
                    raise PackageError('Archive links, directories, special files and encryption are refused')
                total += item.file_size
                if item.file_size > MAX_FILE or total > MAX_TOTAL:
                    raise PackageError('Expanded release exceeds size limit')
            manifest = json.loads(archive.read('MANIFEST.json'))
            payload = {name: archive.read(name) for name in names if name != 'MANIFEST.json'}
            _validate_payload(manifest, payload)
            return manifest, payload
    except (zipfile.BadZipFile, ValueError, KeyError, NotImplementedError, RuntimeError) as error:
        if isinstance(error, PackageError):
            raise
        raise PackageError('Invalid release archive: ' + str(error)) from error


def verify_bundle(bundle):
    """Validate allowlist, safe archive entries, manifest and every file hash."""
    return _load_bundle(bundle)[0]


def build_bundle(source_root, output):
    """Build from a repository/worktree; only product sources enter the bundle."""
    root = _no_links(source_root)
    names = REQUIRED | {'references/usage.md', 'COLLABORATION.md'}
    names.update(path.name for path in root.glob('ac_*.py'))
    names.update('scenes/' + path.name for path in (root / 'scenes').glob('*.md'))
    payload = {}
    for name in sorted(names):
        _safe_name(name)
        path = _no_links(root / name)
        if not path.is_file() or path.stat().st_size > MAX_FILE:
            raise PackageError('Invalid or oversized product source: ' + name)
        payload[name] = path.read_bytes()
    if sum(map(len, payload.values())) > MAX_TOTAL:
        raise PackageError('Release source exceeds size limit')
    manifest = {'schema_version': 1, 'product_version':_product_version(payload), 'layout': 'agent-collab-skill-v1', 'files': {
        name: {'sha256': _digest(data), 'size': len(data), 'mode': 0o755 if name == 'agent-collab' else 0o644}
        for name, data in sorted(payload.items())}}
    _validate_payload(manifest, payload)
    output = _no_links(output, missing=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + output.name + '-', dir=str(output.parent))
    os.close(fd)
    try:
        with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_STORED) as archive:
            for name, data in sorted(dict(payload, **{'MANIFEST.json': _json(manifest)}).items()):
                info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | (0o755 if name == 'agent-collab' else 0o644)) << 16
                archive.writestr(info, data)
        verify_bundle(temporary)
        with open(temporary, 'r+b') as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, output)
        _sync_dir(output.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return {'bundle': str(output), 'sha256': _digest(output.read_bytes()), 'files': len(payload)}


def _sync_dir(path):
    if os.name == 'posix':
        fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _sidecar(target, suffix):
    return target.parent / ('.' + target.name + suffix)


def _atomic_json(path, value):
    _no_links(path, missing=True)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name, dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(_json(value)); stream.flush(); os.fsync(stream.fileno())
        secure_file(temp)
        os.replace(temp, path)
        _sync_dir(path.parent)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


@contextmanager
def _locked(target):
    target = _no_links(target, missing=True)
    if not target.name or target == Path(target.anchor):
        raise PackageError('Cannot install at a filesystem root')
    lock = _sidecar(target, '.install.lock')
    try:
        secure_file(lock)
        with open(lock, 'r+b') as stream:
            try:
                if os.name == 'nt':
                    import msvcrt
                    if not stream.read(1):
                        stream.write(b'0'); stream.flush()
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                raise PackageError('Another install or rollback owns this target') from error
            try:
                yield target
            finally:
                if os.name == 'nt':
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    except (PrivateStorageError, ImportError) as error:
        raise PackageError('Verified private installation storage is unavailable: ' + str(error)) from error


def _relative_backup(target, name, kind):
    if kind not in ('stage', 'backup') or not isinstance(name, str) or not re.fullmatch(re.escape('.' + target.name + '.' + kind + '-') + '[0-9a-f]{32}', name):
        raise PackageError('Invalid recovery path')
    return _no_links(target.parent / name, missing=True)


def _recover(target):
    journal = _sidecar(target, '.transaction.json')
    if not journal.exists():
        return {'target': str(target), 'status': 'nothing_to_recover'}
    _no_links(journal)
    try:
        transaction = json.loads(journal.read_text(encoding='utf-8'))
        if transaction.get('schema_version') != 1 or transaction.get('operation') not in ('install', 'rollback'):
            raise ValueError('unknown transaction')
        stage = _relative_backup(target, transaction['stage'], 'stage' if transaction['operation'] == 'install' else 'backup')
        backup = _relative_backup(target, transaction['backup'], 'backup') if transaction.get('backup') else None
        if not re.fullmatch('[0-9a-f]{64}', transaction['stage_sha256']) or (backup is not None and not re.fullmatch('[0-9a-f]{64}', transaction['backup_sha256'])):
            raise ValueError('missing recovery checksums')
    except (ValueError, KeyError, AttributeError, TypeError) as error:
        raise PackageError('Invalid installation recovery journal') from error
    for path in (target, stage, backup):
        if path is not None and path.exists():
            _tree_safe(path)
    if stage.exists() and _tree_digest(stage) != transaction['stage_sha256']:
        raise PackageError('Interrupted installation stage was modified')
    if backup is not None and backup.exists() and _tree_digest(backup) != transaction['backup_sha256']:
        raise PackageError('Interrupted installation backup was modified')
    if target.exists() and not stage.exists():
        # Promotion already happened: keep it and complete the receipt.
        if _tree_digest(target) != transaction['stage_sha256']:
            raise PackageError('Promoted installation was modified before recovery')
        _atomic_json(_sidecar(target, '.rollback.json'), {'schema_version': 1, 'backup': backup.name if backup else None, 'backup_sha256': transaction.get('backup_sha256')})
        status = 'completed'
    elif not target.exists() and backup is not None and backup.exists():
        os.replace(backup, target)
        status = 'restored_previous'
    elif stage.exists() and target.exists() and backup is not None and not backup.exists() and _tree_digest(target) == transaction['backup_sha256']:
        status = 'aborted_before_promotion'
    elif stage.exists() and not target.exists() and backup is None:
        status = 'aborted_before_promotion'
    else:
        raise PackageError('Ambiguous interrupted installation; preserved files require manual inspection')
    # A rollback source is a preserved old version, never garbage collect it.
    if stage.exists() and transaction['operation'] == 'install':
        shutil.rmtree(stage)
    journal.unlink()
    _sync_dir(target.parent)
    return {'target': str(target), 'status': status}


def recover_install(target):
    """Recover a process interruption using its private transaction journal."""
    with _locked(target) as target:
        return _recover(target)


def _promote(target, stage, operation):
    backup = _sidecar(target, '.backup-' + uuid.uuid4().hex) if target.exists() else None
    backup_sha256 = _tree_digest(target) if backup else None
    stage_sha256 = _tree_digest(stage)
    journal = _sidecar(target, '.transaction.json')
    _atomic_json(journal, {'schema_version': 1, 'operation': operation, 'stage': stage.name,
                           'stage_kind': 'stage' if operation == 'install' else 'backup',
                           'backup': backup.name if backup else None,
                           'backup_sha256': backup_sha256, 'stage_sha256': stage_sha256})
    try:
        if backup:
            os.replace(target, backup)
            _sync_dir(target.parent)
        os.replace(stage, target)
        _sync_dir(target.parent)
        _atomic_json(_sidecar(target, '.rollback.json'), {'schema_version': 1, 'backup': backup.name if backup else None, 'backup_sha256': backup_sha256})
        journal.unlink()
        _sync_dir(target.parent)
    except BaseException as error:
        try:
            _recover(target)
        except (OSError, PackageError) as recovery_error:
            raise PackageError('Installation interrupted; recovery remains pending: ' + str(recovery_error)) from error
        raise PackageError('Installation interrupted; recovery applied: ' + str(error)) from error
    return {'target': str(target), 'backup': str(backup) if backup else None, 'status': 'installed' if operation == 'install' else 'rolled_back'}


def install_bundle(bundle, target):
    """Verify first, stage privately, preserve an old directory, then promote."""
    manifest, payload = _load_bundle(bundle)
    with _locked(target) as target:
        _recover(target)
        if target.exists():
            _tree_safe(target)
        stage = _sidecar(target, '.stage-' + uuid.uuid4().hex)
        secure_directory(stage)
        try:
            for name, data in sorted(dict(payload, **{'MANIFEST.json': _json(manifest)}).items()):
                path = stage / name
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with path.open('xb') as stream:
                    stream.write(data); stream.flush(); os.fsync(stream.fileno())
                path.chmod(0o755 if name == 'agent-collab' else 0o644)
            for root, dirs, files in os.walk(stage, topdown=False):
                _sync_dir(root)
            return _promote(target, stage, 'install')
        finally:
            if stage.exists() and not _sidecar(target, '.transaction.json').exists():
                shutil.rmtree(stage)


def rollback_install(target):
    """Restore the last preserved directory; preserve the replaced release too."""
    with _locked(target) as target:
        _recover(target)
        receipt = _no_links(_sidecar(target, '.rollback.json'))
        try:
            record = json.loads(receipt.read_text(encoding='utf-8'))
            if record.get('schema_version') != 1 or not record.get('backup'):
                raise ValueError('no backup')
            backup = _relative_backup(target, record['backup'], 'backup')
        except (ValueError, AttributeError) as error:
            raise PackageError('No valid rollback backup is recorded') from error
        _tree_safe(backup)
        if _tree_digest(backup) != record.get('backup_sha256'):
            raise PackageError('Rollback backup content or permissions were modified')
        if target.exists():
            _tree_safe(target)
        return _promote(target, backup, 'rollback')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Build, verify, install, recover or roll back an agent-collab bundle')
    commands = parser.add_subparsers(dest='command', required=True)
    build = commands.add_parser('build'); build.add_argument('source_root'); build.add_argument('output')
    verify = commands.add_parser('verify'); verify.add_argument('bundle')
    install = commands.add_parser('install'); install.add_argument('bundle'); install.add_argument('target')
    for name in ('rollback', 'recover'):
        command = commands.add_parser(name); command.add_argument('target')
    args = parser.parse_args(argv)
    try:
        if args.command == 'build': result = build_bundle(args.source_root, args.output)
        elif args.command == 'verify': result = verify_bundle(args.bundle)
        elif args.command == 'install': result = install_bundle(args.bundle, args.target)
        elif args.command == 'rollback': result = rollback_install(args.target)
        else: result = recover_install(args.target)
    except (PackageError, OSError) as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
