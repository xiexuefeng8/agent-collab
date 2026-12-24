"""Two-round read-only review driver. Only run_plan is allowed to launch a batch."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import time

import ac_batch as batch
import ac_cases as cases
import ac_case_source as source
import ac_findings as findings
from ac_private import secure_directory
from ac_materials import encode_material_bundle
from ac_request import digest, MAX_TASK_BYTES
from ac_headless import interaction
from ac_policy import budget_limit
from ac_support import review_answer


@contextmanager
def staging(api, case):
    # A sibling of trees/ so that simultaneous previews cannot alter the retained source.
    directory = cases.directory(api, case['case_id'])
    base = Path(tempfile.mkdtemp(prefix='.capture-', dir=str(directory)))
    secure_directory(base)
    try:
        yield base/'source'
    finally:
        batch._write(base/'record.json', {'temporary': True})
        key = batch._plain_tree(base)
        if key is None:
            raise ValueError('无法安全清理临时快照，请检查 '+str(base))
        batch._remove_detached(base, key)


def _members_to_retry(record, members):
    latest = {a['member']: a for a in record['attempts']}
    for name in members:
        prior = latest.get(name)
        if not prior or not prior.get('retryable') or prior.get('delivered'):
            raise ValueError('只能显式补跑确认已结束且未产生已知副作用的失败成员')
    return latest


def _request(api, case, spec, task_path):
    if cases.identity(case['folder']) != case['folder_identity']:
        raise ValueError('stale_plan，源目录身份已变化')
    args = ['review', case['folder'], '--task-file', task_path or case['task_reference'],
            '--to', spec['to'], '--diff', spec['diff']]
    for path in spec['material']:
        args += ['--material', path]
    for key in ('parallel', 'account_parallel', 'model', 'effort', 'max_scan_files', 'max_output_bytes'):
        if spec.get(key) is not None:
            args += ['--'+key.replace('_','-'), str(spec[key])]
    if spec['strict_read_only']:
        args.append('--strict-read-only')
    request = batch._parse(args, api)
    if cases.sha(request['task']) != case['task_sha256']:
        raise ValueError('stale_plan，任务内容已变化，请提供原始任务文件')
    scene = request['scene']
    if scene['write'] or scene['exec'] or not scene['diff']:
        raise ValueError('case 只允许附带差异的只读 review 场景')
    return request


def prepare(api, case, spec, task_path, destination):
    cases.require_open(case)
    request = _request(api, case, spec, task_path)
    scene, extra = request['scene'], request['extra']
    retry, targets = spec['retry'], spec['verify']
    rounds = case['rounds']
    if retry:
        if not rounds or targets:
            raise ValueError('补跑需指定已有轮次的失败成员，不能同时改复核目标')
        _members_to_retry(rounds[-1], request['members'])
        targets = rounds[-1]['target_issue_ids']
    number = len(rounds) + int(not retry)
    if not 1 <= number <= min(case['max_rounds'], scene.get('max_rounds') or 2):
        raise ValueError('已达到审核轮次上限')
    if (number == 2) != bool(targets):
        raise ValueError('首轮不能指定复核目标，第二轮需用 --verify 指定待复核问题')
    previous = None
    options = dict(max_files=extra.get('max_scan_files', 100000), max_bytes=request['max_snapshot_bytes'],
                   max_seconds=request['prepare_timeout'])
    if targets:
        previous = cases.source_path(api, case, 1)
        if previous.is_symlink() or source.source_digest(api, previous, **options) != rounds[0]['source_digest']:
            raise ValueError('原始快照已变化，无法复核')
    capture = source.capture(api, request['folder'], spec['diff'], extra['material'], destination,
                             previous, task=request['task'], **options)
    if capture['bundle']['empty']:
        raise ValueError('没有可审核材料，请指定 --diff 或 --material')
    if capture['omissions'] and (targets or not spec['allow_incomplete']):
        raise ValueError('材料有遗漏，无法完整审核。仅首轮可显式 --allow-incomplete 收集线索。'
                         +str(capture['omissions'][:3]))
    if targets:
        if (capture['source_digest'] == rounds[0]['source_digest']
                or capture['previous_source_digest'] != rounds[0]['source_digest']):
            raise ValueError('新旧快照相同或原快照已变，无法复核')
        request['task'] += '\n\n' + findings.verification_context(case, targets, capture['changes'])
    request['task'] += '\n\n' + findings.PROMPT
    if len(request['task'].encode()) > MAX_TASK_BYTES:
        raise ValueError('附带复核上下文后任务超过 8 MiB')
    bundle = source.bind_task(capture['bundle'], request['task'])
    size = sum(p.stat().st_size for p in destination.rglob('*') if p.is_file())
    size += len(encode_material_bundle(bundle).encode('utf-8'))
    if size > request['max_snapshot_bytes'] or size*(len(request['members'])+1) > request['max_copy_bytes']:
        raise ValueError('副本或总复制字节上限不足，未创建派发')
    request.update(case_bundle=bundle, case_source=destination)
    canonical = api.compose_prompt(scene, '<CASE_ROOT>', request['task'], diff_block=bundle['text'])
    prompt_sha = cases.sha(canonical)
    review_input = digest(['review-input-v1', capture['source_digest'], capture['material_digest'],
                           prompt_sha, targets, scene])
    config_sha = cases.config_digest(request['config'], scene)
    if retry and (review_input != rounds[-1]['review_input_digest']
                  or config_sha != rounds[-1]['config_digest']):
        raise ValueError('原输入或配置已改变，不能补跑')
    once = {k: extra[k] for k in ('model','effort') if k in extra}
    members = request['members']
    limits = {k: request[k] for k in ('parallel','account_parallel','total','per_account',
                                      'queue_timeout','max_snapshot_bytes','max_copy_bytes',
                                      'prepare_timeout','run_timeout')}
    binding = dict(case_id=case['case_id'], revision=case['revision'], spec=spec, round_no=number,
                   folder=case['folder'], folder_identity=case['folder_identity'], limits=limits,
                   purpose='verification' if targets else 'discovery', target_issue_ids=targets,
                   source_digest=capture['source_digest'], material_digest=capture['material_digest'],
                   review_input_digest=review_input, config_digest=config_sha, members=members,
                   task_sha256=cases.sha(request['task']), prompt_sha256=prompt_sha,
                   interaction={m: interaction(request['config']['members'][m]) for m in members},
                   parameters={m: list(api.how(request['config'], scene, m, once)) for m in members})
    if retry:
        orig = rounds[-1]
        if (any(binding['parameters'][m] != orig['parameters'][m] for m in members)
                or spec['strict_read_only'] != orig['strict_read_only']):
            raise ValueError('补跑不得变更成员参数或权限')
    return request, capture, binding


def _check_retry(api, request):
    """Under the state lock, refuse a blocked retry before appending an attempt."""
    state = api.load_state()
    for name in request['members']:
        api.check_member_ready(state, name)
        limits = request['config']['members'][name].get('limits') or {}
        budget_limit(state, name, limits, api.timeout_minutes()*60)


def preview(api, case, spec, task_path):
    with staging(api, case) as destination:
        request, cap, binding = prepare(api, case, spec, task_path, destination)
    plan = dict(schema_version=1, plan_id=cases.uid(), case_id=case['case_id'],
                plan_digest=digest(binding), binding=binding)
    with api.state_lock():
        cases.require_open(cases.load_case(api, case['case_id']), case['revision'])
        if spec['retry']:
            _check_retry(api, request)
        cases.save_plan(api, plan)
    return dict(binding, plan_id=plan['plan_id'], plan_digest=plan['plan_digest'],
                model_calls=0, max_calls=len(binding['members']), baseline=cap['baseline'],
                previous_source_digest=case['rounds'][0]['source_digest'] if binding['round_no'] > 1 else None,
                files=cap['bundle']['manifest']['files'], changes=cap['changes'],
                omissions=cap['omissions'], exclusions=cap['exclusions'])


def _existing(case, pid):
    return next((a['batch_id'] for r in case['rounds'] for a in r['attempts']
                 if a['plan_id'] == pid), None)


def _begin(api, case, plan, binding, cap, destination):
    pid = plan['plan_id']
    now, bid = time.time(), cases.uid()
    retry = binding['spec']['retry']
    if retry:
        record = case['rounds'][-1]
        latest = _members_to_retry(record, binding['members'])
    else:
        latest = {}
        record = {key: binding[key] for key in ('round_no','purpose','target_issue_ids',
                  'source_digest','material_digest','review_input_digest','config_digest',
                  'prompt_sha256','parameters','limits')}
        record.update(batch_id=bid, plan_id=pid, plan_digest=plan['plan_digest'], attempts=[],
                      dispatched_at=now, strict_read_only=binding['spec']['strict_read_only'],
                      max_scan_files=binding['spec'].get('max_scan_files') or 100000,
                      baseline=cap['baseline'], changes=cap['changes'], omissions=cap['omissions'],
                      exclusions=cap['exclusions'])
        case['rounds'].append(record)
    members = binding['members']
    run_ids = [cases.uid() for _ in members]
    for member, run_id in zip(members, run_ids):
        old = latest.get(member, {})
        record['attempts'].append(dict(attempt_id=cases.uid(), member=member,
            slot_id=old.get('slot_id') or cases.uid(), attempt_no=old.get('attempt_no',0)+1,
            batch_id=bid, plan_id=pid, plan_digest=plan['plan_digest'], run_id=run_id,
            status='dispatching', delivered=False, backend_started=None, dispatched_at=now, finished_at=None))
    record.update(status='dispatching', finished_at=None)
    active = dict(case_id=case['case_id'], batch_id=bid, plan_id=pid, owner_pid=os.getpid(),
                  members=members, run_ids=run_ids, config_digest=binding['config_digest'],
                  task_sha256=binding['task_sha256'], prompt_sha256=binding['prompt_sha256'],
                  source_digest=record['source_digest'], review_input_digest=record['review_input_digest'],
                  max_snapshot_bytes=binding['limits']['max_snapshot_bytes'])
    case['active'] = active
    if not retry:
        path = cases.source_path(api, case, record['round_no'])
        if os.path.lexists(path):
            raise ValueError('已有未关联的轮次快照，停止派发')
        destination.rename(path)
    try:
        cases.append(api, case, 'dispatch')
    except BaseException:
        if not retry and not _existing(cases.load_case(api, case['case_id']), pid):
            path.rename(destination)
        raise
    return active


def _reconcile_one(api, case, record, attempt, child, clean, ended, uncertain):
    rid = attempt['run_id']
    run = None
    if child and child.get('member') != attempt['member']:
        raise ValueError('批次成员不匹配')
    if child and child.get('run_id') not in (None, rid):
        raise ValueError('批次子运行 ID 不匹配')
    try:
        run = api.run_store().read(rid)
    except FileNotFoundError:
        pass
    status = (child or {}).get('status') or ('interrupted' if uncertain else 'failed')
    attempt.update(status=status, finished_at=(child or {}).get('ended_at') or ended,
                   retryable=False, comparable_input=False, complete_materials=False)
    if run is None:
        known = not uncertain and not (child or {}).get('run_id') and not (child or {}).get('started_at')
        attempt.update(run_id=None, planned_run_id=rid, backend_started=False if known else None,
                       retryable=bool(known and clean and status in ('failed','queue_timed_out','cancelled')))
        findings.ingest(case, record, attempt, '')
        return
    if (not child or run.get('folder') != child['folder'] or run.get('identity',{}).get('member') != attempt['member']
            or run.get('case_id') != case['case_id'] or run.get('batch_id') != attempt['batch_id']):
        raise ValueError('无法核对子运行来源')
    if run.get('status') in ('preparing','running','finalizing'):
        raise ValueError('仍有活动的子运行，请等待后再次对账')
    proven = (run.get('common_prompt_sha256') == record['prompt_sha256']
              and run.get('review_input_digest') == record['review_input_digest']
              and run.get('case_input_digest') == child.get('dispatch_input_digest')
              and bool(run.get('case_input_digest')))
    complete = not record['omissions'] and run.get('materials_complete') is True
    answer = review_answer(run)
    safe = (clean and not run.get('changes') and not run.get('problems') and not run.get('cleanup_errors')
            and not child.get('forced_cleanup') and not uncertain and run.get('change_check_complete') is True)
    good = (safe and proven and complete and status == run['status'] == 'succeeded'
            and run.get('backend_started') is True and child.get('exit_code') == run.get('exit_code') == 0
            and not (child.get('output') or {}).get('truncated') and bool(answer.strip())
            and not run.get('error') and not api.result_warnings(run))
    attempt.update(backend_started=run.get('backend_started'), delivered=good, comparable_input=proven,
                   complete_materials=complete, prompt_sha256=run.get('prompt_sha256'),
                   retryable=bool(safe and status in ('failed','timed_out','cancelled')
                                  and run.get('status') in ('failed','timed_out','cancelled')))
    findings.ingest(case, record, attempt, answer)


def finish(api, cid, batch_id=None, *, known_failure=False):
    """Reconcile terminal evidence. Never restart a process or manufacture a success."""
    with api.state_lock():
        case = cases.load_case(api, cid)
        active = case['active']
        if not active or (batch_id and active['batch_id'] != batch_id):
            return case
        if not batch_id and not batch._known_dead(active['owner_pid']):
            raise ValueError('派发进程仍在运行或无法确认已退出')
        try:
            data = batch._read(cases.root(api).parent, active['batch_id'])
        except FileNotFoundError:
            data = None
        if data and (data.get('case_id') != cid or data.get('review_input_digest') != active['review_input_digest']
                     or data.get('source_digest') != active['source_digest']
                     or len(data['children']) != len(active['members'])):
            raise ValueError('批次记录与派发意图不一致')
        if data and data['status'] in batch.ACTIVE:
            raise ValueError('批次仍在运行，请稍后执行 case reconcile')
        record = case['rounds'][-1]
        uncertain = (not data and not known_failure) or (data and data['status'] == 'interrupted')
        ended = (data or {}).get('ended_at') or time.time()
        current = [a for a in record['attempts'] if a['batch_id'] == active['batch_id']]
        for i, attempt in enumerate(current):
            child = data['children'][i] if data else None
            _reconcile_one(api, case, record, attempt, child,
                           not (data or {}).get('cleanup_errors'), ended,
                           bool(uncertain and (not child or child.get('status') != 'succeeded')))
        latest = {a['slot_id']: a for a in record['attempts']}
        valid = sum(a['delivered'] for a in latest.values())
        last_status = (data or {}).get('status') or ('interrupted' if uncertain else 'failed')
        status = ('succeeded' if valid == len(latest) else 'partial_failure' if valid
                  else 'incomplete' if last_status == 'succeeded' else last_status)
        record.update(status=status, last_batch_status=last_status, finished_at=ended)
        case['active'] = None
        return cases.append(api, case, 'reconcile')


def run_plan(api, cid, pid, expect, task_path):
    plan = cases.load_plan(api, cid, pid, expect)
    old = cases.load_case(api, cid)
    if _existing(old, pid):
        return old, True
    original = plan['binding']
    if original['revision'] != old['revision']:
        raise ValueError('stale_plan，案件已变化')
    with staging(api, old) as destination:
        try:
            request, cap, binding = prepare(api, old, original['spec'], task_path, destination)
        except (ValueError, OSError, api.Fail) as exc:
            raise ValueError('stale_plan，请重新预览。'+str(exc)) from exc
        if digest(binding) != expect:
            raise ValueError('stale_plan，源版本、审核材料或派发计划已变化')
        redactor = batch._batch_redactor(api, request['config'], request['members'])
        with api.state_lock():
            case = cases.load_case(api, cid)
            if _existing(case, pid):
                return case, True
            cases.require_open(case, original['revision'])
            if cases.config_digest(api.load(), api.scene_of('review')) != binding['config_digest']:
                raise ValueError('stale_plan，配置已变化')
            if binding['spec']['retry']:
                _check_retry(api, request)
            active = _begin(api, case, plan, binding, cap, destination)
        request['case_dispatch'] = active
        if not binding['spec']['retry']:
            request['case_source'] = cases.source_path(api, case, binding['round_no'])
        try:
            batch._execute(request, api, redactor)
        except Exception as exc:
            finish(api, cid, active['batch_id'], known_failure=True)
            raise ValueError(redactor.text(str(exc))) from exc
        return finish(api, cid, active['batch_id']), False


def source_status(api, case):
    """The verdict names the frozen version. Never infer the live tree from a commit ID."""
    if not case['rounds']:
        return 'not_captured'
    record = case['rounds'][-1]
    try:
        if cases.identity(case['folder']) != case['folder_identity']:
            return 'changed'
        return 'same' if source.live_matches(api, case['folder'], record) else 'changed'
    except (OSError, ValueError, api.Fail):
        return 'unknown'
