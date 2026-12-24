"""Local, project-scoped metadata for a handoff. Never dispatch or reconcile."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import time

import ac_batch as batch
import ac_cases as cases
import ac_discussion as discussion
import ac_runs as runs


KINDS = {'run':'runs', 'batch':'batches', 'case':'cases', 'discussion':'deliberations'}
REF = re.compile(r'(run|batch|case|discussion):([0-9a-f]{32})')
READ_ERRORS = (ValueError, OSError, KeyError, TypeError, AttributeError, RecursionError, OverflowError)


def _label(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}', value):
        raise ValueError('Invalid metadata')
    return value


def _children(data):
    return [dict(member=_label(c['member']), status=_label(c['status']),
                 run_id=cases.checked_id(c['run_id']) if c.get('run_id') else None)
            for c in data['children']]


def _project_record(api, root, project, kind, uid):
    """Return a strictly selected projection, or None for another project."""
    cases.checked_id(uid)
    if kind == 'run':
        store = api.run_store()
        if batch._is_link(store.root.lstat()):
            raise ValueError('Invalid run root')
        directory = store.directory(uid)
        try:
            record = batch._prune_record(directory, uid)
        except batch._RecordReplaced:
            record = batch._prune_record(directory, uid)
        if record['folder'] != project:
            return None
        r = store.observed(directory, record)
        return dict(status=_label(r['status']), member=_label(r['identity']['member']),
                    scene=_label(r['scene']), write=r.get('write') is True,
                    write_released=r.get('write_released') is True)
    if kind == 'batch':
        b = batch._read(root, uid)
        if b['original_folder'] != project:
            return None
        row = dict(status=_label(b['status']), scene=_label(b['scene']), children=_children(b))
        if b.get('discussion'):
            row['discussion_id'] = cases.checked_id(b['discussion'].get('first_batch') or uid)
            row['lead_sha256'] = b['discussion'].get('lead_sha256')
    elif kind == 'case':
        case = cases.load_case(api, uid)
        if case['folder'] != project:
            return None
        row = dict(status=_label(case['status']), revision=int(case['revision']),
                   archived=bool(case.get('archived_at')))
        if case.get('active'):
            bid = cases.checked_id(case['active']['batch_id'])
            row['active_batch'] = bid
            # Case batches run on a frozen copy. Bind via the case, not its temporary path.
            try:
                b = batch._read(root, bid)
            except FileNotFoundError:
                # A case publishes intent before the batch owner creates its record.
                row['batch_status'] = 'unavailable'
                return row
            if b.get('case_id') != uid:
                raise ValueError('Case batch mismatch')
            row.update(batch_status=_label(b['status']), children=_children(b))
    else:
        report = discussion.load(api, uid)
        if report['plan']['folder'] != project:
            return None
        row = dict(status=_label(report['status']), decided=bool(report.get('decision')),
                   lead_sha256=report['plan'].get('lead_sha256'),
                   batches=[cases.checked_id(r['batch_id']) for r in report['rounds']])
    if row.get('lead_sha256') is not None and not cases.HASH.fullmatch(row['lead_sha256']):
        raise ValueError('Invalid lead digest')
    return row


def _open(kind, row):
    if kind == 'case':
        return row['status'] == 'open' and not row['archived']
    if kind == 'discussion':
        return not row['decided']
    return row['status'] in runs.ACTIVE | batch.ACTIVE | {'interrupted'} and not row.get('write_released')


def _discover(root):
    for kind, subdir in KINDS.items():
        directory = root / subdir
        if not os.path.lexists(directory):
            continue
        if batch._is_link(directory.lstat()):
            raise ValueError('Invalid record root')
        for path in directory.iterdir():
            name = path.stem if kind == 'discussion' and path.suffix == '.json' else path.name
            if cases.ID.fullmatch(name):
                yield kind + ':' + name


def command(api, args):
    parser = argparse.ArgumentParser(prog='agent-collab export', allow_abbrev=False)
    parser.add_argument('--project', required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--ref', action='append', help='run:ID, batch:ID, case:ID or discussion:ID')
    source.add_argument('--open', action='store_true', help='Discover unresolved records for this project')
    parser.add_argument('--json', action='store_true', help='JSON is the default')
    opts = parser.parse_args(args)
    project = str(Path(opts.project).expanduser().resolve(strict=True))
    if not Path(project).is_dir() or any(not REF.fullmatch(r) for r in opts.ref or []):
        raise api.Fail('需要项目目录及 类型:32位小写十六进制ID', 1)
    root = Path(api.config_path()).resolve().parent
    records = {}
    complete = True
    # Do not disclose IDs, filenames or parser errors from unrelated projects.
    try:
        refs = dict.fromkeys(opts.ref) if opts.ref else _discover(root)
        for ref in refs:
            kind, uid = ref.split(':')
            try:
                row = _project_record(api, root, project, kind, uid)
            except READ_ERRORS:
                complete = False
                row = None
            if opts.open:
                if row is not None and _open(kind, row):
                    records[ref] = row
            elif row is None:
                records[ref] = {'status':'unavailable'}
                complete = False
            else:
                records[ref] = row
    except READ_ERRORS:
        complete = False
    api.print_json(dict(format='agent-collab/status-v1', project=project, model_calls=0,
                        store_id=hashlib.sha256(os.fsencode(root)).hexdigest(),
                        observed_at=time.time(), complete=complete, records=records))
    if not complete:
        raise SystemExit(2)
