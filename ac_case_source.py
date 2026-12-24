"""Bounded versioned review inputs. Never check out a revision over a user's tree."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import unicodedata

import ac_batch as batch
import ac_materials as mat


MAX_FILES = 100000
MAX_TREE = 256 * 1024 * 1024
MAX_TEXT = 8 * 1024 * 1024
HISTORICAL = ('base', 'range-two-dot', 'range-three-dot')


def _identity(inventory):
    # The policy is reproducible in a clean copy. Per-capture skipped entries
    # are recorded in the review input because they no longer exist in copies.
    rows, names = [], set()
    for row in sorted(inventory['files'], key=lambda item: os.fsencode(item['path'])):
        path = row['path']
        key = os.path.normcase(unicodedata.normalize('NFC', path))
        if key in names:
            raise ValueError('Ambiguous normalized source path: ' + repr(path))
        names.add(key)
        canonical = dict(row, path=os.fsencode(path).hex())
        if row.get('type') == 'directory':
            # Git records paths and file modes, not private staging directory permissions.
            canonical.pop('mode', None)
        rows.append(canonical)
    return batch._digest(['case-source-v1', sorted(batch.EXCLUDED), rows])


def source_digest(api, folder, *, max_files=MAX_FILES, max_bytes=MAX_TREE, max_seconds=120):
    """Re-hash a pure source tree, before injection of the batch material file."""
    guard = mat._Guard(getattr(api, 'check_cancel', None), max_seconds)
    inventory = batch._tree(folder, max_files=max_files, max_bytes=max_bytes, check=guard)
    if any(not row['reason'].startswith('excluded ') for row in inventory['omissions']):
        raise ValueError('Cannot verify source containing links or special files')
    return _identity(inventory)


def _partition(skipped):
    exclusions, omissions = [], []
    for row in skipped:
        if row['reason'].startswith('excluded '):
            exclusions.append(row)
        else:
            omissions.append(row)
    return exclusions, omissions


def live_matches(api, folder, record):
    """Compare the visible source with a retained round without resolving new Git tips."""
    limits = record['limits']
    guard = mat._Guard(getattr(api, 'check_cancel', None), limits['prepare_timeout'])
    live = batch._tree(folder, max_files=record['max_scan_files'],
                       max_bytes=limits['max_snapshot_bytes'], check=guard)
    if _identity(live) != record['source_digest']:
        return False
    excluded, omitted = _partition(live['omissions'])
    # Binary patches, conflicts and other material omissions are not source entries.
    expected = [row for row in record['omissions']
                if row['reason'] in ('symlink not followed', 'special file not copied')]
    if omitted != expected:
        return False
    if record['baseline']['kind'] in HISTORICAL:
        # A reconstructed commit has neither the checkout's .git nor local caches.
        return True
    return excluded == record['exclusions']


def bind_task(bundle, task):
    """Bind an already-rendered scope to the augmented child task without mutating it."""
    manifest = dict(bundle['manifest'], task_sha256=mat._digest(task.encode('utf-8', 'surrogatepass')))
    result = dict(bundle, manifest=manifest, fingerprint=batch._digest(manifest))
    mat._validate_bundle(result, task, MAX_TEXT, MAX_FILES, mat._Guard(None, 30))
    return result


def _commit_tree(git, revision, target, max_files, max_bytes):
    """Materialize exact blob bytes from B in bounded batches, without filters."""
    spec = [git.prefix + '/'] if git.prefix else []
    raw = git.run(['--literal-pathspecs', 'ls-tree', '-rlz', '--full-tree', revision, '--'] + spec).stdout
    target.mkdir(mode=0o700)
    paths, skipped, directories = {}, {}, set()
    total = 0
    for count, entry in enumerate(raw.split(b'\0'), 1):
        git.guard()
        if not entry:
            continue
        if count > max_files:
            raise ValueError('Commit tree file limit exceeded')
        metadata, rel = entry.split(b'\t', 1)
        mode, kind, oid, size = metadata.decode('ascii').split()
        path = git.relative(rel)
        parts = path.split('/')
        if os.name == 'nt' and (b'\\' in rel or ':' in path or
                                any(p.endswith(('.', ' ')) for p in parts) or Path(path).is_reserved()):
            raise ValueError('Unrepresentable target path: ' + repr(path))
        excluded = next((i for i, p in enumerate(parts[:-1]) if p in batch.EXCLUDED), None)
        if excluded is not None:
            skipped['/'.join(parts[:excluded+1])] = 'excluded metadata, dependency or cache directory'
            continue
        if (mode not in ('100644', '100755') or kind != 'blob'
                or any(p.lower() == '.git' for p in parts) or path in paths):
            raise ValueError('Cannot reconstruct target as a regular file: ' + repr(path))
        total += int(size)
        if total > max_bytes:
            raise ValueError('Commit tree byte limit exceeded')
        paths[path] = (oid, int(size), int(mode, 8) & 0o777)
        directories.update('/'.join(parts[:i]) for i in range(1, len(parts)))
        if len(paths) + len(directories) > max_files:
            raise ValueError('Commit tree entry limit exceeded')

    # Cap each Git response independently even if the user's tree limit is larger.
    objects, pending, framed, expected = {}, [], 0, {}

    def write_pending():
        if not pending:
            return
        mat._read_blob_batch(git, list(objects), objects, mat._GIT_OUTPUT_MAX_BYTES)
        for path in pending:
            git.guard()
            oid, _, mode = paths[path]
            output = target / path
            output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with output.open('xb') as stream:
                stream.write(objects[oid]['data'])
            output.chmod(mode)
            expected[path] = objects[oid]['sha256']
        pending.clear()
        objects.clear()

    for path, (oid, size, mode) in paths.items():
        length = len(oid) + len(str(size)) + size + 8
        if length > mat._GIT_OUTPUT_MAX_BYTES:
            raise ValueError('Target blob exceeds the single Git response limit: ' + repr(path))
        if framed + length > mat._GIT_OUTPUT_MAX_BYTES:
            write_pending()
            framed = 0
        if oid not in objects:
            objects[oid] = {'size': size}
            framed += length
        pending.append(path)
    write_pending()
    return [{'path': key, 'reason': skipped[key]} for key in sorted(skipped)], expected


def _files(inventory):
    return {row['path']: row for row in inventory['files'] if row['type'] == 'file'}


def _verify_selected(inventory, manifest, omissions):
    """Match the selected new bytes with the frozen files, except labeled local context."""
    frozen = _files(inventory)
    historical = manifest['baseline']['kind'] in HISTORICAL
    for row in manifest['files']:
        path = row['path']
        if historical and row['status'] == 'explicit':
            continue
        if row['new_mode'] == '000000':
            if path in frozen:
                raise ValueError('Deleted material still present in snapshot: ' + repr(path))
        elif path not in frozen:
            omissions.append({'path': path, 'reason': 'selected file not present in frozen source'})
        elif row['sha256'] and frozen[path]['sha256'] != row['sha256']:
            raise ValueError('Selected material differs from frozen source: ' + repr(path))


def _repair_patch(previous, target, old, current, bundle, guard):
    """Keep S1 -> S2 separate from the selected range, even if HEAD is now clean."""
    manifest = bundle['manifest']
    rows = {row['path']: row for row in manifest['files']}
    old, current = _files(old), _files(current)
    changes, patch = [], []
    labels = ('# Repair patch (previous frozen source -> current frozen source)\n',
              '# Selected review context (separate from the repair patch)\n')
    remaining = MAX_TEXT - len(bundle['text'].encode('utf-8')) - sum(map(len, labels)) - 128
    if remaining < 0:
        raise ValueError('Insufficient material budget for the repair patch')
    for path in sorted(old.keys() | current.keys(), key=os.fsencode):
        guard()
        left, right = old.get(path), current.get(path)
        if left == right:
            continue
        kind = ('added' if not left else 'deleted' if not right else
                'modified' if left['sha256'] != right['sha256'] else 'mode')
        changes.append({'path': path, 'kind': kind, 'before': left, 'after': right})
        before = mat._read(previous, path, MAX_TEXT, guard) if left else None
        after = mat._read(target, path, MAX_TEXT, guard) if right else None
        for expected, actual in ((left, before), (right, after)):
            if expected and expected['sha256'] != actual['sha256']:
                raise ValueError('Frozen file changed during comparison: ' + repr(path))
        old_mode = format(stat.S_IFREG | left['mode'], '06o') if left else '000000'
        new_mode = format(stat.S_IFREG | right['mode'], '06o') if right else '000000'
        a, b = before['data'] if before else b'', after['data'] if after else b''
        reason = None
        if a is None or b is None:
            reason = 'content exceeds material byte budget'
        else:
            text, reason = mat._patch(path, a, b, old_mode, new_mode, guard)
            size = len(text.encode('utf-8'))
            if size <= remaining:
                patch.append(text)
                remaining -= size
            else:
                reason = 'rendered diff exceeds material byte budget'
        if path not in rows:
            rows[path] = dict(path=path, status='repair-only', old_mode=old_mode, new_mode=new_mode,
                              old_oid=None, new_oid=None, old_size=left['size'] if left else 0,
                              size=right['size'] if right else 0,
                              old_sha256=left['sha256'] if left else mat._digest(b''),
                              sha256=right['sha256'] if right else mat._digest(b''),
                              included=True, reason=None)
        if reason:
            item = rows[path]
            item.update(included=False, reason='repair patch: ' + reason +
                        ('; context: ' + item['reason'] if item['reason'] else ''))
    if not changes:
        return changes
    if (len(rows) > manifest['limits']['max_files'] or
            any('paths' in omission for omission in manifest['omissions'])):
        raise ValueError('Combined repair and review scope exceeds file limit')
    manifest['files'] = [rows[name] for name in sorted(rows)]
    manifest['omissions'] = mat._bundle_file_omissions(manifest['files'], guard)
    bundle['text'] = labels[0] + ''.join(patch) + labels[1] + bundle['text']
    if manifest['omissions'] and bundle['complete']:
        bundle['text'] += 'Repair patch incomplete; see manifest omissions.\n'
    bundle.update(complete=not manifest['omissions'], empty=False)
    return changes


def _material_identity(bundle, omissions, exclusions):
    manifest = bundle['manifest']
    return batch._digest(['case-materials-v1', manifest['baseline'], manifest['files'],
                          manifest['limits'], bundle['scope']['relative_folder'],
                          bundle['scope']['coverage'], omissions, exclusions,
                          mat._digest(bundle['text'].encode('utf-8'))])


def capture(api, folder, diff, materials, destination, previous=None, *, task='',
            max_files=MAX_FILES, max_bytes=MAX_TREE, max_seconds=120):
    """Capture into a fresh path under a caller-owned private staging directory.

    The caller holds the lifetime of the staging directory, including on errors.
    A fresh capture is required at execution. Empty or unchanged scopes are
    returned so that the caller can distinguish them from collection errors.
    """
    mat._limits(max_files, max_bytes)
    guard = mat._Guard(getattr(api, 'check_cancel', None), max_seconds)
    folder = Path(mat._folder(folder))
    destination = Path(destination)
    materials = tuple(materials or ())
    batch._distinct(folder, [destination] + ([previous] if previous is not None else []))
    if previous is not None and mat._linked(os.lstat(previous)):
        raise ValueError('Previous source cannot be a link')
    runner = getattr(api, 'local_command', None)

    def collect():
        return mat.build_materials(str(folder), task, diff_spec=diff, explicit_files=materials,
                                   runner=runner, max_files=max_files, max_bytes=MAX_TEXT,
                                   check=guard, max_seconds=guard.remaining())

    def tree(path, output=None):
        return batch._tree(path, output, max_files=max_files, max_bytes=max_bytes, check=guard)

    bundle = collect()
    manifest = bundle['manifest']
    baseline = manifest['baseline']
    historical = baseline['kind'] in HISTORICAL
    if historical:
        git = mat._Git(str(folder), runner, max_files, guard)
        skipped, expected = _commit_tree(git, baseline['to'], destination, max_files, max_bytes)
        inventory = tree(destination)
        if {path: row['sha256'] for path, row in _files(inventory).items()} != expected:
            raise ValueError('Reconstructed files differ from the selected commit')
    else:
        inventory = tree(folder, destination)
        skipped = inventory['omissions']
    checked = collect()
    if bundle['fingerprint'] != checked['fingerprint'] or bundle['text'] != checked['text']:
        raise ValueError('Source material or baseline changed during capture')
    if not historical and tree(folder) != inventory:
        raise ValueError('Source tree changed during capture')
    del checked
    exclusions, omissions = _partition(skipped)
    _verify_selected(inventory, manifest, omissions)
    changes = []
    if historical:
        names = [row['path'] for row in manifest['files'] if row['status'] == 'explicit']
        if names:
            label = '# Working-tree context (--material) outside the selected commit: '
            bundle['text'] = label + mat._json(names) + '\n' + bundle['text']
    previous_source_digest = None
    if previous is not None:
        old = tree(previous)
        if old['omissions']:
            raise ValueError('Previous frozen tree contains excluded entries')
        previous_source_digest = _identity(old)
        changes = _repair_patch(previous, destination, old, inventory, bundle, guard)
        if tree(previous) != old:
            raise ValueError('Previous frozen tree changed during capture')
    fresh = tree(destination)
    if fresh['files'] != inventory['files'] or fresh['omissions']:
        raise ValueError('Frozen source differs from the captured input')
    bundle = bind_task(bundle, task)
    omissions.extend(bundle['manifest']['omissions'])
    guard()
    return dict(source_digest=_identity(fresh), material_digest=_material_identity(bundle, omissions, exclusions),
                previous_source_digest=previous_source_digest, bundle=bundle, changes=changes,
                omissions=omissions, baseline=baseline, exclusions=exclusions)
