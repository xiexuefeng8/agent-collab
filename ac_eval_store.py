"""Offline, reconstructible evaluation facts. Never copy raw prompts or responses."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time

from ac_batch import _is_link, _known_dead, _prune_record
from ac_private import _path, secure_directory, secure_file
from ac_runs import HEARTBEAT_TTL, read_lease
from ac_support import review_answer

_ID = re.compile('[0-9a-f]{32}')
_DIGEST = re.compile('[0-9a-f]{64}')
_DIRS = {'batch': 'batches', 'run': 'runs'}
_SCENES = {'ask', 'check', 'plan', 'review', 'work', 'deliberate'}
_ACTIVE = {'dispatching', 'preparing', 'pending', 'queued', 'running', 'finalizing', 'cancelling'}
_TERMINAL = {'succeeded', 'failed', 'cancelled', 'timed_out', 'queue_timed_out',
             'guard_failed', 'interrupted', 'partial_failure'}
_TIMINGS = ('prepare', 'backend', 'cleanup', 'total', 'handshake', 'scan', 'startup', 'parse', 'model')
_USAGE = ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens',
          'total_tokens')
_BAD_RECORD = (ValueError, OSError, TypeError, KeyError, IndexError, AttributeError,
               RecursionError, OverflowError)
_HINT = '评估索引不存在、已过期或损坏，请运行 eval build 重建'
_INDEX_VERSION = 2  # Derived facts only. Original cases, runs and batches stay at v1.


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError('无效的记录编号')
    return value


def _digest(value):
    return value if isinstance(value, str) and _DIGEST.fullmatch(value) else None


def _tag(value):
    # Only keep compact categorical values. Raw command lines, URLs, paths and
    # account labels have no place in the index, including on corrupt records.
    if isinstance(value, str) and re.fullmatch(r'[\w.][\w.+:@-]{0,127}', value):
        return value
    return None


def _model(value):
    if isinstance(value, str) and all(_tag(v) and v not in ('.', '..') for v in value.split('/')):
        return value if value.count('/') <= 1 else None
    return None


def _number(value):
    if type(value) in (int, float) and 0 <= value < math.inf:
        return value
    return None


def _elapsed(end, start):
    return end - start if end is not None and start is not None and end >= start else None


def _status(value):
    return 'running' if value in _ACTIVE else value if value in _TERMINAL else 'unknown'


def _demo(record):
    return any(record.get(k) is True for k in ('synthetic', 'fixture', 'test_fixture', 'dry_run'))


def _source(root, kind, name, revision):
    """Only metadata is consulted when reopening a frozen report."""
    _identifier(name)
    if kind == 'case' and type(revision) is int and 1 <= revision <= 99999999:
        path = root/'cases'/name/'events'/f'{revision:08d}.json'
    elif kind in ('batch', 'run') and revision == 0:
        path = root/_DIRS[kind]/name/'record.json'
    else:
        raise ValueError(_HINT)
    for directory in path.parents:
        if directory == root:
            break
        info = directory.lstat()
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(_HINT)
    info = path.lstat()
    if _is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(_HINT)
    return f'{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}'


def _run(data, cutoff):
    """Normalize a run while dropping bodies, unbounded metadata and future results."""
    result = data.get('result') or {}
    identity = data['identity']
    start = _number(data['started_at'])
    if not start or not _tag(identity['member']) or not isinstance(data['folder'], str):
        raise ValueError('记录缺少必要信息')
    end = _number(data.get('ended_at'))
    status = _status(data['status'])
    if end and end > cutoff:
        status = 'running'
        end = None
    elif not end and status not in ('running', 'interrupted'):
        status = 'unknown'
    if end and end < start:
        raise ValueError('无效运行时间')
    models = identity.get('reported_model')
    if not isinstance(models, list):
        models = [models]
    models = sorted({name for name in models if _model(name)}) if end else []
    usage = (result.get('usage') or {}) if end else {}
    timings = (data.get('timings') or {}) if end else {}
    launched = data.get('backend_started')
    exit_code = data.get('exit_code')
    complete = bool(end and data.get('materials_complete') is True
                    and not (data.get('material_manifest') or {}).get('omissions'))
    planned = _tag(data.get('planned_member'))
    if not planned:
        # Old standalone records list the alternates but may omit the primary.
        alternates = (data.get('descriptor') or {}).get('fallbacks') or []
        planned = 'unknown' if identity['member'] in alternates else identity['member']
    skips = [{'member': s['member'], 'reason': s['reason']} for s in data.get('skipped_candidates', [])
             if isinstance(s, dict) and _tag(s.get('member')) and s.get('reason') in ('cooldown','local_budget')]
    answer = review_answer(data) if data.get('scene') in ('review', 'deliberate') else result.get('answer')
    admissible = bool(end and isinstance(answer, str) and answer.strip()
                      and not result.get('output_incomplete') and result.get('backend_status') != 'failed'
                      and data.get('change_check_complete') is True
                      and not any(data.get(k) for k in ('cleanup_errors', 'problems', 'error'))
                      and (data.get('write') is True or not data.get('changes')))
    return {
        'run_id': data['id'], 'member': identity['member'], 'tool': _tag(identity.get('tool')),
        'planned_member': planned, 'skipped_candidates': skips,
        'perspective': _tag(data.get('perspective')), 'judgment_digest': _digest(data.get('judgment_digest')),
        'requested_model': _model(identity.get('requested_model')), 'reported_models': models,
        'effort': _tag(identity.get('requested_effort')),
        'reported_effort': _tag(identity.get('reported_effort')) if end else None,
        'config_fingerprint': _digest(data.get('execution_fingerprint') or data.get('member_fingerprint')),
        'status': status, 'exit_code': exit_code if end and type(exit_code) is int else None,
        'backend_started': launched if end and type(launched) is bool else None,
        'cost_usd': _number(usage.get('cost_usd')),
        'usage': {k: usage[k] for k in _USAGE if _number(usage.get(k)) is not None},
        'timings': {k: timings[k] for k in _TIMINGS if _number(timings.get(k)) is not None},
        'complete_materials': complete, 'admissible_answer': admissible,
        'review_scope': _tag(data.get('review_scope')),
        'started_at': start, 'finished_at': end,
    }


def _attempt(member, dispatched, run, child=None, batch=None, attempt=None, *, scene=None):
    """One row for each dispatch intent, including intents with no backend process."""
    attempt = attempt or {}
    batch = batch or {}
    child = child or {}
    facts = dict(run or {})
    status = facts.get('status', 'unknown')
    started = facts.get('backend_started')
    ended = facts.get('finished_at')
    child_status = _status(child.get('status'))
    if child and child_status != 'succeeded':
        status = child_status
    if child.get('ended_at') is not None:
        ended = child['ended_at']
    if not run:
        status = _status(child.get('status', attempt.get('status')))
        if (status == 'queue_timed_out' or attempt.get('backend_started') is False
                or (child and not child.get('started_at') and not child.get('run_id')
                    and status in ('cancelled', 'failed'))):
            started = False
        elif status not in ('running','interrupted'):
            status = 'unknown'
        ended = ended or _number(attempt.get('finished_at'))
    if attempt.get('status') == 'interrupted':
        status = 'interrupted'
        ended = _number(attempt.get('finished_at')) or ended
    elif status == 'interrupted' or facts.get('status') == 'interrupted':
        status = 'interrupted'
    elif _status(attempt.get('status')) == 'running':
        status = 'running'
    if status == 'running':
        ended = None
    valid = (status == 'succeeded' and facts.get('exit_code') == 0 and started is not False
             and facts.get('admissible_answer') is True and facts.get('complete_materials') is True
             and not batch.get('cleanup_errors') and not child.get('forced_cleanup')
             and (not child or child.get('exit_code') == 0)
             and not (child.get('output') or {}).get('truncated')
             and not (child.get('output') or {}).get('capture_errors')
             and not child.get('discussion_gaps')
             and (scene != 'review' or facts.get('review_scope') not in ('original_batch_copy', 'discussion_only')))
    facts.update(member=member, planned_member=member, status=status, backend_started=started,
                 dispatched_at=dispatched, finished_at=ended, wall_seconds=_elapsed(ended, dispatched),
                 batch_seconds=_elapsed(batch.get('ended_at'), dispatched),
                 complete_materials=facts.get('complete_materials', False),
                 admissible_answer=facts.get('admissible_answer', False),
                 comparable_input=False, delivered=valid, claim_ids=[], claim_issue_ids=None)
    if not run:
        facts.update(run_id=None, cost_usd=None, usage={}, timings={}, exit_code=None,
                     reported_models=[], tool=None, requested_model=None, effort=None)
    queue_end = ended if status == 'queue_timed_out' else _number(child.get('started_at'))
    wait = _elapsed(queue_end, batch.get('queued_at'))
    if wait is not None:
        facts['timings'] = dict(facts['timings'], queue=wait)
    return facts


class _Extractor:
    def __init__(self, api, root, cutoff, *, live=False):
        self.api, self.root, self.cutoff = api, root, cutoff
        self.live = live
        self.sources = {}
        self.errors = []
        self.rows = []
        self.verifications = []
        self.runs = {}
        self.proofs = {}
        self.batches = {}
        self.used_batches = set()
        self.used_runs = set()

    def error(self, kind, name, reason):
        self.errors.append({'type': kind, 'id': name if _ID.fullmatch(str(name)) else None,
                            'reason': reason})

    def records(self, kind):
        directory = self.root/_DIRS[kind]
        if not os.path.lexists(directory):
            return
        if _is_link(directory.lstat()) or not directory.is_dir():
            raise ValueError('记录目录异常，拒绝读取')
        for path in sorted(directory.iterdir()):
            if not _ID.fullmatch(path.name):
                continue
            key = (kind, path.name, 0)
            try:
                stamp = _source(self.root, *key)
                data = _prune_record(path, path.name)
                if _source(self.root, *key) != stamp:
                    raise ValueError('记录发生变化')
                if data.get('scene') == 'test' or _demo(data):
                    continue
                if data['scene'] not in _SCENES or not _number(data['started_at']):
                    raise ValueError('未知场景或时间')
                if data['started_at'] > self.cutoff:
                    continue
                self.sources[key] = stamp
                if kind == 'run':
                    if self.live and data.get('status') in _ACTIVE and not data.get('ended_at'):
                        lease = read_lease(path)
                        heartbeat = lease['at'] if lease else data['started_at']
                        if self.cutoff - heartbeat >= HEARTBEAT_TTL:
                            data['status'] = 'interrupted'
                    fields = _run(data, self.cutoff)
                    if data.get('case_id'):
                        proof = {key: data.get(key) for key in ('case_id', 'batch_id', 'case_input_digest',
                                 'common_prompt_sha256', 'review_input_digest')}
                        answer = review_answer(data)
                        proof['answer_digest'] = hashlib.sha256(answer.strip().encode('utf-8', 'replace')).hexdigest()
                        self.proofs[path.name] = proof
                    self.runs[path.name] = (fields, data['scene'], data['folder'],
                                            data.get('parent_run'), bool(data.get('resumed_from')))
                else:
                    self.batch(data)
            except _BAD_RECORD:
                self.error(kind, path.name, 'invalid_record')

    def batch(self, raw):
        bid = raw['id']
        children = {}
        snapshot = raw.get('snapshot') or {}
        end = _number(raw.get('ended_at'))
        if end and end > self.cutoff:
            end = None
        interrupted = (self.live and not raw.get('ended_at') and raw.get('status') in _ACTIVE
                       and _known_dead(raw.get('owner_pid')))
        for index, child in enumerate(raw['children']):
            member = _tag(child['member'])
            if not member or member in children:
                raise ValueError('无法识别计划成员')
            expected = self.root/'batches'/bid/'children'/str(index)
            if _path(child['folder']) != expected:
                raise ValueError('子运行与批次目录不一致')
            rid = child.get('run_id')
            if rid is not None:
                _identifier(rid)
            details = {k: child.get(k) for k in ('member', 'folder', 'run_id', 'status',
                       'started_at', 'ended_at', 'input_digest', 'output', 'forced_cleanup', 'dispatch_input_digest',
                       'exit_code', 'discussion_gaps')}
            child_end = details['ended_at'] = _number(details.get('ended_at'))
            if child_end and child_end > self.cutoff:
                details.update(status='running', ended_at=None, output=None, forced_cleanup=None)
            if (_number(details.get('started_at')) or 0) > self.cutoff:
                details.update(status='pending', started_at=None, run_id=None)
            if interrupted and child.get('status') in _ACTIVE:
                details.update(status='interrupted')
            children[member] = details
        self.batches[bid] = dict(scene=raw['scene'], children=children, started_at=raw['started_at'],
            ended_at=end, queued_at=_number(raw.get('queued_at')),
            cleanup_errors=bool(end and raw.get('cleanup_errors')),
            source_digest=_digest(raw.get('source_digest')),
            review_input_digest=_digest(raw.get('review_input_digest')),
            input_digest=_digest(snapshot.get('digest')), case_id=raw.get('case_id'))

    def child(self, bid, scene, member, dispatched, attempt=None):
        request = attempt or {}
        batch = self.batches.get(bid, {})
        child = batch.get('children', {}).get(member, {})
        rid = child.get('run_id') or request.get('run_id')
        if rid:
            _identifier(rid)
            self.used_runs.add(rid)
        run = self.runs.get(rid)
        if run and (not child or run[1] != scene or run[0]['member'] != member
                    or (rid in self.proofs and self.proofs[rid]['batch_id'] != bid)
                    or batch.get('scene') != scene or run[2] != child['folder']
                    or (request.get('run_id') and request['run_id'] != rid)):
            self.error('run', rid, 'identity_mismatch')
            run = None
        facts = _attempt(member, dispatched, run[0] if run else None, child, batch, attempt, scene=scene)
        if not run and facts['status'] == 'unknown':
            self.error('run' if rid else 'batch', rid or bid, 'unreconciled')
        facts.update(batch_id=bid, run_id=rid)
        if attempt:
            comparable = bool(run and batch.get('input_digest')
                              and child.get('input_digest') == batch['input_digest'])
            facts['comparable_input'] = comparable
        return facts

    def round(self, case, group, first):
        cid, no = case['case_id'], group['round_no']
        dispatched = _number(group.get('dispatched_at'))
        if not dispatched or dispatched > self.cutoff or not group.get('attempts'):
            return
        if type(no) is not int or no < 1 or group['purpose'] not in ('discovery', 'verification'):
            raise ValueError('未知轮次')
        source, prompt = _digest(group['source_digest']), _digest(group['review_input_digest'])
        verdicts, severities, actions = {}, {}, {}
        for iid, issue in case['issues'].items():
            if issue.get('introduced_in', 1) > no:
                continue
            if not _tag(iid):
                raise ValueError('问题编号异常')
            verdicts[iid] = _tag(issue.get('validity')) or 'pending'
            severities[iid] = _tag(issue.get('severity')) or 'unknown'
            actions[iid] = _tag(issue.get('action')) or 'undecided'
        rows = {}
        for attempt in group['attempts']:
            started = _number(attempt.get('dispatched_at')) or dispatched
            if started > self.cutoff:
                continue
            bid = _identifier(attempt.get('batch_id') or group['batch_id'])
            self.used_batches.add(bid)
            member = _tag(attempt['member'])
            aid = _identifier(attempt['attempt_id'])
            number = attempt['attempt_no']
            if not member or aid in rows or type(number) is not int or number < 1:
                raise ValueError('派发记录不完整')
            row = self.child(bid, 'review', member, started, attempt)
            batch = self.batches.get(bid, {})
            comparable = bool(row['comparable_input'] and source and prompt
                              and source == batch.get('source_digest')
                              and prompt == batch.get('review_input_digest')
                              and batch.get('case_id') == cid
                              and attempt.get('comparable_input') is True)
            if comparable:
                proof = self.proofs.get(row['run_id'], {})
                child = batch['children'][member]
                comparable = bool(proof.get('case_id') == cid
                    and proof.get('review_input_digest') == prompt
                    and _digest(proof.get('common_prompt_sha256')) == group['prompt_sha256']
                    and _digest(proof.get('case_input_digest')) == child['dispatch_input_digest']
                    and proof.get('answer_digest') == attempt.get('answer_digest'))
            if attempt.get('delivered') and not comparable:
                self.error('case', cid, 'input_or_answer_mismatch')
            delivered = row['delivered'] and comparable and attempt.get('delivered') is True and not group.get('omissions')
            status = _tag(attempt.get('parse_status'))
            claim_ids, issues = [], []
            for key in attempt.get('claim_ids', []):
                claim = case['claims'][key]
                if not _tag(key) or claim['attempt_id'] != aid or claim['source_digest'] != source:
                    raise ValueError('提议记录不一致')
                iid = claim.get('issue_id')
                if not iid:
                    iid = 'pending-'+key
                    verdicts[iid] = 'pending'
                elif iid not in verdicts:
                    raise ValueError('问题归属未知')
                claim_ids.append(key)
                issues.append(iid)
            parsed = attempt.get('parsed') is True and status in ('parsed', 'no_findings')
            row.update(attempt_id=aid, attempt_no=number, slot_id=_identifier(attempt['slot_id']),
                       plan_id=_tag(attempt.get('plan_id') or group.get('plan_id')),
                       comparable_input=comparable, delivered=delivered,
                       parsed=parsed, parse_status=status, claim_ids=claim_ids,
                       claim_issue_ids=issues)
            rows[aid] = row
        refs = []
        for item in case.get('verifications', []):
            if item['round_no'] != no:
                continue
            row = rows.get(item['attempt_id'])
            if not row or item['source_digest'] != source or item['member'] != row['member']:
                self.error('case', cid, 'verification_mismatch')
                continue
            if item['issue_id'] not in verdicts:
                raise ValueError('找不到复核问题')
            delivered = row['delivered'] and row['parsed']
            prediction = item['prediction'] if delivered else 'unverified'
            label = item.get('independent_label') if delivered else None
            if prediction not in ('fixed', 'still_open', 'unverified') or label not in ('fixed', 'still_open', None):
                raise ValueError('未知复核结果')
            refs.append(dict(case_id=cid, round_no=no, member=row['member'], source_digest=source,
                             attempt_id=row['attempt_id'], attempt_no=row['attempt_no'],
                             issue_id=item['issue_id'], delivered=delivered,
                             prediction=prediction, independent_label=label))
        if rows:
            self.rows.append(dict(case_id=cid, round_no=no, purpose=group['purpose'], scene='review',
                revision=case['revision'], plan_id=_tag(group.get('plan_id')),
                omissions=len(group.get('omissions') or []), dispatched_at=dispatched, first_dispatched_at=first,
                source_digest=source, review_input_digest=prompt, issue_verdicts=verdicts,
                issue_severities=severities, issue_actions=actions, attempts=list(rows.values())))
            self.verifications.extend(refs)

    def cases(self):
        from ac_cases import list_cases
        for case in list_cases(self.api, as_of=self.cutoff):
            cid = case.get('case_id')
            try:
                _identifier(cid)
                if 'error' in case:
                    raise ValueError('损坏的案件记录')
                groups = case['rounds']
                if not groups:
                    continue
                if _demo(case):
                    self.used_batches.update(a['batch_id'] for g in groups for a in g['attempts'])
                    continue
                first = min(g['dispatched_at'] for g in groups)
                if first > self.cutoff:
                    continue
                for revision in range(1, case['revision'] + 1):
                    key = ('case', cid, revision)
                    self.sources[key] = _source(self.root, *key)
                for group in groups:
                    self.round(case, group, first)
            except _BAD_RECORD:
                self.error('case', cid, 'invalid_record')

    def legacy(self, key, scene, started, attempts):
        if not attempts:
            return
        self.rows.append(dict(case_id=key, purpose='legacy', scene=scene, round_no=1,
            first_dispatched_at=started, dispatched_at=started, revision=None, source_digest=None,
            review_input_digest=None, issue_verdicts={}, issue_actions={}, issue_severities={},
            attempts=attempts))

    def legacy_batches(self):
        for bid, batch in self.batches.items():
            if bid in self.used_batches or batch['case_id']:
                self.used_runs.update(c['run_id'] for c in batch['children'].values())
                continue
            attempts = []
            try:
                for member in batch['children']:
                    row = self.child(bid, batch['scene'], member, batch['started_at'])
                    slot = hashlib.sha256(f'{bid}:{member}'.encode()).hexdigest()[:32]
                    row.update(slot_id=slot, attempt_id=slot, attempt_no=1)
                    attempts.append(row)
                self.legacy(bid, batch['scene'], batch['started_at'], attempts)
            except _BAD_RECORD:
                self.error('batch', bid, 'invalid_child')

    def standalone(self):
        # Only explicit parent_run relations justify folding a fallback into its
        # predecessor's seat. A resumed conversation is a separate user request.
        groups = {}
        for rid, (run, scene, folder, _, resumed) in self.runs.items():
            if rid in self.used_runs:
                continue
            if rid in self.proofs or (not resumed and _path(folder).is_relative_to(self.root/'batches')):
                self.error('run', rid, 'orphan_batch_child')
                continue
            parent, seen = rid, set()
            while self.runs[parent][3]:
                previous = self.runs[parent][3]
                seen.add(parent)
                if (not isinstance(previous, str) or previous in seen or previous in self.used_runs
                        or previous not in self.runs or self.runs[previous][1:3] != (scene, folder)
                        or self.runs[previous][0]['started_at'] > self.runs[parent][0]['started_at']):
                    self.error('run', rid, 'missing_or_invalid_parent')
                    parent = rid
                    seen.clear()
                    break
                parent = previous
            row = _attempt(run['member'], run['started_at'], run, scene=scene)
            # Each record carries the cumulative skips up to its candidate.
            position = len(seen) + len(run['skipped_candidates']) + 1
            row.update(slot_id=parent, attempt_id=rid, attempt_no=position, batch_id=None,
                       planned_member=self.runs[parent][0]['planned_member'])
            group = groups.setdefault(parent, {})
            if row['attempt_no'] in group:
                self.error('run', rid, 'conflicting_fallback')
                continue
            group[row['attempt_no']] = row
        for rid, group in groups.items():
            run, scene = self.runs[rid][:2]
            self.legacy(rid, scene, run['started_at'], [group[k] for k in sorted(group)])

    def extract(self):
        self.records('run')
        self.records('batch')
        self.cases()
        self.legacy_batches()
        self.standalone()
        self.rows.sort(key=lambda r: (r['case_id'], r['round_no']))
        return dict(schema_version=_INDEX_VERSION, synthetic=False, as_of=self.cutoff, errors=self.errors,
                    cases=self.rows, verification_items=self.verifications)


def _index(api, create):
    folder = _path(Path(api.config_path()).parent/'evaluation')
    path = folder/'index.sqlite3'
    for parent in folder.parents:
        if os.path.lexists(parent) and _is_link(parent.lstat()):
            raise ValueError('评估索引目录不能是链接')
    for entry in (folder, path):
        if not os.path.lexists(entry):
            if not create:
                raise ValueError(_HINT)
            continue
        info = entry.lstat()
        if (_is_link(info) or (entry == folder and not stat.S_ISDIR(info.st_mode))
                or (entry == path and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))
                or (os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise ValueError('评估索引路径或权限异常')
    if create or os.name == 'nt':
        secure_directory(folder)
        if path.exists():
            secure_file(path)
    # Batch and run writers expand 8.3 aliases such as RUNNER~1. Canonicalize
    # only the verified directory, never follow a record supplied by a child.
    if os.name == 'nt':
        return folder.resolve(strict=True) / path.name
    return path


def _json(data):
    return json.dumps(data, sort_keys=True, allow_nan=False, separators=(',', ':'))


def _store(db, data, sources):
    # Create a new immutable database, never merge records into an earlier cache.
    db.executescript("""
        PRAGMA journal_mode=MEMORY;
        CREATE TABLE metadata (facts TEXT);
        CREATE TABLE sources (kind TEXT, id TEXT, revision INTEGER, stamp TEXT,
                              PRIMARY KEY(kind, id, revision));
        CREATE TABLE rounds (case_id TEXT, round_no INTEGER, facts TEXT, PRIMARY KEY(case_id, round_no));
        CREATE TABLE attempts (case_id TEXT, round_no INTEGER, slot_id TEXT, attempt_no INTEGER,
                               attempt_id TEXT PRIMARY KEY, facts TEXT,
                               UNIQUE(case_id, round_no, slot_id, attempt_no));
        CREATE TABLE resources (attempt_id TEXT PRIMARY KEY, facts TEXT);
        CREATE TABLE verification (facts TEXT);
    """)
    header = {k:v for k,v in data.items() if k not in ('cases', 'verification_items')}
    db.execute('INSERT INTO metadata VALUES (?)', (_json(header),))
    db.executemany('INSERT INTO sources VALUES (?,?,?,?)', ((*k, v) for k,v in sources.items()))
    for group in data['cases']:
        base = dict(group)
        rows = base.pop('attempts')
        key = (base['case_id'], base['round_no'])
        db.execute('INSERT INTO rounds VALUES (?,?,?)', (*key, _json(base)))
        for row in rows:
            facts = dict(row)
            resources = {k: facts.pop(k) for k in ('usage', 'cost_usd', 'timings', 'wall_seconds', 'batch_seconds')}
            db.execute('INSERT INTO attempts VALUES (?,?,?,?,?,?)',
                       (*key, row['slot_id'], row['attempt_no'], row['attempt_id'], _json(facts)))
            db.execute('INSERT INTO resources VALUES (?,?)', (row['attempt_id'], _json(resources)))
    db.executemany('INSERT INTO verification VALUES (?)', ((_json(v),) for v in data['verification_items']))
    db.commit()


def build(api, as_of=None):
    """Publish only complete snapshots, including when the new history is empty."""
    cutoff = time.time() if as_of is None else _number(as_of)
    if cutoff is None:
        raise ValueError('无效评估时间')
    path = _index(api, True)
    reader = _Extractor(api, path.parent.parent, cutoff, live=as_of is None)
    data = reader.extract()
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix='index-', suffix='.tmp')
    os.close(fd)
    try:
        secure_file(tmp)
        with closing(sqlite3.connect(tmp)) as db:
            _store(db, data, reader.sources)
        os.replace(tmp, path)
    except sqlite3.Error as exc:
        raise ValueError('评估索引构建失败，请检查原始记录和可用空间') from exc
    finally:
        Path(tmp).unlink(missing_ok=True)
    return data


def load(api):
    """Open without creating files or replaying journals. Reject stale source pointers."""
    path = _index(api, False)
    try:
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1', uri=True)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            data = json.loads(db.execute('SELECT facts FROM metadata').fetchone()[0])
            if data.get('schema_version') != _INDEX_VERSION or data.get('synthetic') is not False:
                raise ValueError(_HINT)
            for kind, name, rev, stamp in db.execute('SELECT kind,id,revision,stamp FROM sources'):
                if _source(path.parent.parent, kind, name, rev) != stamp:
                    raise ValueError(_HINT)
            rows = {(cid, no): dict(json.loads(facts), attempts=[]) for cid, no, facts in
                    db.execute('SELECT case_id,round_no,facts FROM rounds ORDER BY rowid')}
            query = """SELECT a.case_id,a.round_no,a.facts,r.facts FROM attempts a
                       LEFT JOIN resources r USING (attempt_id) ORDER BY a.rowid"""
            for cid, no, facts, resources in db.execute(query):
                rows[cid, no]['attempts'].append(dict(json.loads(facts), **json.loads(resources)))
            data['cases'] = list(rows.values())
            data['verification_items'] = [json.loads(row[0]) for row in
                                          db.execute('SELECT facts FROM verification ORDER BY rowid')]
            return data
    except (sqlite3.Error, *_BAD_RECORD) as exc:
        raise ValueError(_HINT) from exc
