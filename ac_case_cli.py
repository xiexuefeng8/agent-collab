"""Command surface for source-bound, evidence-backed code review."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import ac_case_driver as driver
import ac_cases as cases
import ac_findings as findings
from ac_request import digest, read_text


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def parse(args):
    parser = Parser(prog='agent-collab case', allow_abbrev=False,
                    description='只有 run 可能启动模型。使用 case 子命令 --help 查看参数。')
    subs = parser.add_subparsers(dest='command', required=True)
    def command(name, help_text):
        sub = subs.add_parser(name, help=help_text, allow_abbrev=False)
        sub.add_argument('--json', action='store_true')
        if name not in ('create','list'):
            sub.add_argument('case_id')
        return sub
    create = command('create', '绑定项目和任务原文的摘要')
    create.add_argument('folder')
    create.add_argument('--scene', choices=['review'], default='review')
    create.add_argument('--task-file', required=True)
    command('list', '列出案件')
    show = command('show', '核对来源、提议、问题、证据和缺口')
    show.add_argument('--round', type=int)
    preview = command('preview', '准备首轮、复核或补跑计划，无模型调用')
    preview.add_argument('--to', required=True)
    preview.add_argument('--verify', help='逗号分隔的问题 ID')
    preview.add_argument('--retry', action='store_true', help='仅补跑上一轮指定的失败成员')
    preview.add_argument('--diff', default='HEAD')
    preview.add_argument('--material', action='append', default=[])
    preview.add_argument('--strict-read-only', action='store_true')
    preview.add_argument('--allow-incomplete', action='store_true')
    for key in ('model','effort','parallel','account-parallel','max-scan-files','max-output-bytes'):
        preview.add_argument('--'+key)
    run = command('run', '比对预览并显式派发，可能消耗额度')
    run.add_argument('--plan', required=True)
    run.add_argument('--expect', required=True)
    for sub in (preview, run):
        sub.add_argument('--task-file', help='重新提供与建档时完全一致的任务文件')
    decide = command('decide', '导入 case-decisions/v1，保留修订历史')
    decide.add_argument('--file', required=True)
    close = command('close', '逐项结案')
    close.add_argument('--gaps-reason')
    archive = command('archive', '删除案件保留的代码树，允许后续 prune 清理批次证据')
    for sub in (decide, close, archive):
        sub.add_argument('--if-rev', type=int, required=True)
    command('reconcile', '派发进程退出后只核对结果，绝不重放')
    seen = set()
    for token in args:
        if token.startswith('--'):
            key = token.partition('=')[0]
            if key in seen and key != '--material':
                raise ValueError('重复选项 '+key)
            seen.add(key)
    return parser.parse_args(args)


def _spec(args):
    spec = vars(args).copy()
    for key in ('case_id','command','json','task_file'):
        del spec[key]
    spec['verify'] = [] if args.verify is None else [cases.checked_id(v.strip()) for v in args.verify.split(',')]
    spec['material'] = [os.path.abspath(os.path.expanduser(p)) for p in args.material]
    return spec


def _pairs(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError('裁决 JSON 键重复')
        data[key] = value
    return data


def _decide(api, args, redactor):
    raw = json.loads(read_text(Path(args.file).expanduser()), object_pairs_hook=_pairs)
    if not isinstance(raw, dict):
        raise ValueError('裁决文件应为 JSON 对象')
    request_id = cases.checked_id(raw.get('request_id'))
    key = digest([args.if_rev, raw])
    with api.state_lock():
        case = cases.load_case(api, args.case_id)
        prior = case['requests'].get(request_id)
        if prior:
            if prior['digest'] != key:
                raise ValueError('request_id 已用于不同的裁决内容或修订号')
            return case
        cases.require_open(case, args.if_rev)
        findings.apply_decision(case, redactor.clean(raw))
        case['requests'][request_id] = dict(digest=key, revision=args.if_rev+1)
        return cases.append(api, case, 'decision')


def _close(api, args, redactor):
    # Do not scan the source under the global writer lock.
    case = cases.load_case(api, args.case_id)
    cases.require_open(case, args.if_rev)
    current = driver.source_status(api, case)
    reason = redactor.text(args.gaps_reason) if args.gaps_reason else None
    if current != 'same' and not reason:
        raise ValueError('当前目录与审核版本不同或无法核对。需 --gaps-reason 说明结案范围')
    findings.close_case(case, reason)
    if current != 'same':
        case['gaps'].append('当前目录与审核版本的核对结果为 '+current)
    case['source_at_close'] = current
    with api.state_lock():
        return cases.append(api, case, 'close')


def _summary(case):
    return {k: case[k] for k in ('case_id','status','revision','updated_at','archived_at','error') if k in case}


def _command(api, args, redactor):
    op = args.command
    if op == 'list':
        return {'cases': [_summary(c) for c in cases.list_cases(api)]}
    if op == 'create':
        task_file = Path(args.task_file).expanduser()
        return _summary(cases.create(api, args.folder, task_file, read_text(task_file)))
    cid = cases.checked_id(args.case_id)
    if op == 'preview':
        return driver.preview(api, cases.load_case(api, cid), _spec(args), args.task_file)
    replay = False
    if op == 'run':
        case, replay = driver.run_plan(api, cid, args.plan, args.expect, args.task_file)
    elif op == 'decide':
        case = _decide(api, args, redactor)
    elif op == 'close':
        case = _close(api, args, redactor)
    elif op == 'archive':
        case = cases.archive(api, cid, args.if_rev)
    elif op == 'reconcile':
        case = driver.finish(api, cid)
    else:
        case = cases.load_case(api, cid)
    result = dict(case, gaps=case.get('gaps', findings.gaps(case)))
    result.pop('requests', None)
    if op in ('run','show','reconcile'):
        result['live_source'] = driver.source_status(api, case)
    if op == 'run':
        result['replayed'] = replay
        result['requested_batch_id'] = driver._existing(case, args.plan)
    if op == 'show' and args.round is not None:
        if not 1 <= args.round <= len(case['rounds']):
            raise ValueError('轮次不存在')
        result['rounds'] = [case['rounds'][args.round-1]]
    return result


def case_command(args, api):
    redactor = api.Redactor(os.environ)
    try:
        opts = parse(args)
        data = redactor.clean(_command(api, opts, redactor))
        if opts.json or opts.command in ('preview','show'):
            api.print_json(data)
        else:
            for row in data.get('cases', [data]):
                print(row['case_id'], row.get('status', row.get('error')), 'revision', row.get('revision','?'))
                for record in row.get('rounds', []):
                    print('第', record['round_no'], '轮', record['purpose'], record['status'])
                    for attempt in record['attempts']:
                        print(' ', attempt['member'], attempt['status'], attempt['run_id'] or '-',
                              '完整交付' if attempt.get('delivered') else '待核对')
                for gap in row.get('gaps', []):
                    print('待核对', gap)
                if row.get('live_source') in ('changed','unknown'):
                    print('当前目录与审核版本不同或无法核实。结论仅适用于冻结的代码。')
                if row.get('replayed'):
                    print('此计划已派发，未重复启动。')
        if opts.command == 'run':
            attempts = [a for r in data['rounds'] for a in r['attempts'] if a['plan_id'] == opts.plan]
            if any(a['status'] not in ('succeeded','dispatching') for a in attempts):
                raise api.Fail('部分或全部审核未完成，请查看 case show', 2)
    except (ValueError, OSError, TypeError, KeyError, RecursionError) as exc:
        raise api.Fail(redactor.text(str(exc)), 1) from exc
    except api.Fail as exc:
        raise api.Fail(redactor.text(str(exc)), exc.code, exc.category) from exc
