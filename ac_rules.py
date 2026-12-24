"""Persistent lead instructions and bounded, lead-triggered collaboration."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import uuid

import ac_rule_install as hooks
from ac_cases import config_digest
from ac_request import digest
from ac_private import _path, secure_directory

TRIGGERS = {
    'architecture': '重大架构或技术选型', 'direction': '项目方向或产品定位',
    'milestone': '关键功能完成', 'refactor': '大规模重构', 'blocked': '持续受阻',
    'release': '重要发布前', 'tradeoff': '重大取舍或高不确定性',
}
MODES = {'manual': '仅按明确要求协作', 'suggest': '先建议，获授权后协作',
         'auto': '只在已授权项目、触发条件、成员及预算内进行一轮只读研讨'}
HELP = """统一协作规则
  rules show [--json]                 读取统一规则、工作模式和授权范围
  rules status [--hosts 名单] [--json]  检查全局引导和技能路径，不调用模型
  rules install|update|uninstall [--hosts 名单] [--home 主目录] [--dry-run] [--json]
  rules mode [manual|suggest] [--dry-run] [--json]
  rules mode auto --project 目录 --to a,b --triggers 事件列表 --max-calls 次数 [--dry-run]
  rules decide 事件 [--project 目录 --me 主助手] [--requested] [--json]
  rules auto 事件 --project 目录 --me 主助手 --task-file 中立任务 [--lead-file 初判]
             (--dry-run | --expect 指纹) [--json]
默认 suggest。主助手识别事件，无常驻进程。切换模式、安装和所有预览均不派发。
只有 rules auto --expect 会执行已有授权内的一轮研讨，预算按预留的成员次数扣减。
--hosts 默认 all，可选 """ + ','.join(hooks.HOSTS) + '\n事件 ' + ','.join(TRIGGERS) + ',routine（普通任务）'


def _state_path(api, *, writing=False):
    """Read an existing legacy file until the first write under the shared lock."""
    config = _path(api.config_path())
    current = config.parent / 'rules' / config.name
    base = _path(Path.home() / '.config')
    old = base / 'agent-cast'
    new = base / 'agent-collab'
    if config not in (old / 'config.json', new / 'config.json'):
        return current  # Preserve independent profiles.
    previous = old / 'rules/config.json'
    current = new / 'rules/config.json'
    if not writing and not os.path.lexists(current) and not old.is_symlink() and os.path.lexists(previous):
        return previous
    return current


def _validate(state):
    if (not isinstance(state, dict) or state.get('schema_version') != 1
            or state.get('mode') not in MODES):
        raise ValueError('协作模式文件不兼容')
    if state['mode'] != 'auto':
        return
    members, triggers = state['members'], state['triggers']
    if (not isinstance(members, list) or not 2 <= len(members) <= 26
            or not all(isinstance(m, str) and m for m in members)
            or len(set(members)) != len(members)
            or not isinstance(triggers, list) or not triggers or not set(triggers) <= TRIGGERS.keys()
            or not isinstance(state['project'], str) or not Path(state['project']).is_absolute()
            or type(state['max_calls']) is not int or type(state['used']) is not int
            or not 0 <= state['used'] <= state['max_calls'] or state['max_calls'] < len(members)
            or not all(isinstance(state[key], str) and state[key] for key in
                       ('grant_id','config_digest','policy_digest'))):
        raise ValueError('自动协作授权无效')


def read_state(api):
    path = _state_path(api)
    if not os.path.lexists(path):
        return dict(schema_version=1, mode='suggest')
    try:
        raw, _ = hooks._snapshot(path)
        data = json.loads(raw)
        if data.pop('checksum') != digest(data):
            raise ValueError()
        _validate(data)
        return data
    except (KeyError, AttributeError, TypeError, ValueError, RecursionError) as error:
        raise ValueError(f'协作模式文件损坏或格式不兼容，自动派发已停止 {path}') from error


def _save(api, state):
    _validate(state)
    # Both callers hold the member configuration lock and have validated the
    # old state. Keep that state readable even if the subsequent write fails.
    source = _state_path(api)
    target = _state_path(api, writing=True)
    if source != target:
        secure_directory(target.parent)
        if os.path.lexists(target):
            raise ValueError('协作模式路径已变化，请重新读取')
        source.rename(target)
    api.write_json_atomic(str(target), dict(state, checksum=digest(state)))


def _csv(text, allowed=None):
    items = [value.strip() for value in text.split(',')]
    if not all(items) or len(set(items)) != len(items) or (allowed and not set(items) <= set(allowed)):
        raise ValueError('名单不能为空、重复或包含未知选项')
    return items


def _policy(api):
    source = Path(api.HERE) / 'COLLABORATION.md'
    text = source.read_text(encoding='utf-8')
    if not text.strip():
        raise ValueError('统一协作规则为空')
    return text, hashlib.sha256(text.encode()).hexdigest()


def _project(value):
    path = Path(value).expanduser().resolve(strict=True)
    if not path.is_dir() or path.parent == path:
        raise ValueError('请指定具体项目目录')
    return str(path)


def _mode(api, mode, opts, dry):
    if mode not in MODES:
        raise ValueError('模式为 manual、suggest 或 auto')
    state = dict(schema_version=1, mode=mode)
    if mode == 'auto':
        if set(opts) != {'project','to','triggers','max_calls'}:
            raise ValueError('auto 需明确 --project、--to、--triggers、--max-calls')
        config = api.load()
        members = _csv(opts['to'], config['members'])
        triggers = _csv(opts['triggers'], TRIGGERS)
        scene = api.scene_of('deliberate')
        if scene['write'] or scene['exec'] or scene['diff']:
            raise ValueError('仅允许只读、无执行的研讨场景')
        for name in members:
            member = config['members'][name]
            if (not api.MEMBER_NAME_RE.fullmatch(name) or member.get('enabled', True) is False
                    or name in config.get('removed_members', [])):
                raise ValueError('授权成员无效或已停用')
            api.checked_program(member)
        state.update(project=_project(opts['project']), members=members, triggers=triggers,
                     max_calls=int(opts['max_calls']), used=0, grant_id=uuid.uuid4().hex,
                     config_digest=config_digest(config, scene), policy_digest=_policy(api)[1])
        _validate(state)
    elif opts:
        raise ValueError('仅 auto 接受项目、成员、事件和调用上限')
    if not dry:
        with api.state_lock():
            read_state(api)
            _save(api, state)
    return state


def _decision(api, state, trigger, opts, requested):
    if trigger not in TRIGGERS and trigger != 'routine':
        raise ValueError('不支持的触发事件，见 rules --help')
    result = dict(action='solo', trigger=trigger, reason='日常任务直接完成')
    if requested:
        result.update(action='explicit', reason='按本次用户授权走常规协作流程')
    elif state['mode'] == 'manual':
        result.update(reason=MODES['manual'])
    elif trigger != 'routine':
        result.update(action='suggest', reason=TRIGGERS[trigger])
        if state['mode'] == 'auto':
            result.update(_eligible(api, state, trigger, opts))
    return result


def _eligible(api, state, trigger, opts):
    if trigger not in state['triggers']:
        return dict(reason='事件超出授权')
    if not opts.get('project') or _project(opts['project']) != state['project']:
        return dict(reason='项目超出授权')
    if state['used'] + len(state['members']) > state['max_calls']:
        return dict(reason='剩余授权次数不足')
    config = api.load()
    me = opts.get('me')
    detected = api.detect_me(config)
    if (me not in config['members'] or me in state['members']
            or (detected and detected != me)):
        return dict(reason='请核实主助手身份，不能自动派给自己')
    if (_policy(api)[1] != state['policy_digest'] or
            config_digest(config, api.scene_of('deliberate')) != state['config_digest']):
        return dict(reason='协作规则或成员配置已变更，需要重新授权')
    return dict(action='auto', reason='符合预授权的一轮只读研讨', members=state['members'],
                max_calls=len(state['members']))


def _auto(api, state, event, opts, dry):
    import ac_batch
    import ac_discussion
    if any(not opts.get(k) for k in ('project','me','task_file')) or dry == ('expect' in opts):
        raise ValueError('需要 --project、--me、--task-file，并选择 --dry-run 或 --expect 指纹')
    choice = _decision(api, state, event, opts, False)
    if choice['action'] != 'auto':
        raise ValueError('不能自动派发，' + choice['reason'])
    args = ['deliberate',state['project'],'--to',','.join(state['members']),
            '--task-file',opts['task_file'],'--blind','--json']
    if 'lead_file' in opts:
        args.extend(['--lead-file',opts['lead_file']])
    args.extend(['--dry-run'] if dry else ['--expect', opts['expect']])
    request = ac_batch._parse(args, api)
    if config_digest(request['config'], request['scene']) != state['config_digest']:
        raise ValueError('成员配置已变更，请重新授权')
    request['authorization'] = dict(trigger=event, host=opts['me'], grant=state['grant_id'],
                                    used=state['used'], limit=state['max_calls'],
                                    policy_digest=state['policy_digest'])

    def reserve():
        with api.state_lock():
            if (read_state(api) != state or
                    _decision(api, state, event, opts, False)['action'] != 'auto'):
                raise ValueError('授权或预算已变化，请重新预览')
            _save(api, dict(state, used=state['used'] + len(state['members'])))

    return ac_discussion.deliberate(api, request, before_dispatch=reserve)


def _render(result):
    print('协作模式 ' + result['mode'] + ' · ' + MODES.get(result['mode'], '配置异常，仅移除全局引导'))
    if result.get('dry_run'):
        print('仅预览，未写入')
    if 'remaining' in result:
        print('已授权',result['project'],','.join(result['members']),','.join(result['events']),
              '剩余调用次数',result['remaining'])
    if 'action' in result:
        print(result['action'],result['reason'])
    if 'rules' in result:
        print(result['rules'])
    if 'guidance' in result:
        print(result['guidance'])
    for row in result.get('hosts',[]):
        print(row['host'],row['state'],row['path'],row.get('error',''),
              '计划 ' + row['action'] if result.get('dry_run') else '',
              '' if row.get('same_skill') else '技能未指向当前目录')
    if result.get('backup'):
        print('备份',result['backup'])


def command(api, args):
    if not args or args in (['--help'], ['-h']):
        print(HELP)
        return
    args = list(args)
    action = args.pop(0)
    switches = api.flags(args, '--json','--dry-run','--requested')
    dry = 'dry_run' in switches
    if 'requested' in switches and action != 'decide':
        raise ValueError('--requested 只用于模拟用户明确要求协作')
    if dry and action not in ('install','uninstall','update','auto','mode'):
        raise ValueError('本操作不接受 --dry-run')
    root = Path(api.HERE)
    try:
        state = read_state(api)
    except (ValueError, OSError):
        if action != 'uninstall':
            raise
        state = dict(mode='unknown')
    result = dict(model_calls=0, operation=action, source=str(root/'COLLABORATION.md'),
                  settings=str(_state_path(api)), dry_run=dry)
    if action in ('install','uninstall','update','status'):
        opts = api.options(args, '--hosts','--home')
        if args:
            raise ValueError(HELP)
        host_list = opts.get('hosts','all')
        selected = list(hooks.HOSTS) if host_list=='all' else _csv(host_list,hooks.HOSTS)
        home = Path(opts.get('home',str(Path.home()))).expanduser()
        if not home.is_absolute() or _path(home).parent == _path(home):
            raise ValueError('请指定独立的用户主目录绝对路径')
        if action != 'uninstall':
            result['policy_digest'] = _policy(api)[1]
        result.update(hooks.manage(root,action,selected,home,dry))
    elif action == 'mode':
        opts = api.options(args,'--project','--to','--triggers','--max-calls')
        if len(args)>1 or (not args and (opts or dry)):
            raise ValueError(HELP)
        if args:
            state = _mode(api, args[0], opts, dry)
            result['settings'] = str(_state_path(api, writing=True))
    elif action == 'show' and not args:
        result['rules'], result['policy_digest'] = _policy(api)
        result['triggers'] = TRIGGERS
    elif action in ('decide','auto'):
        keys = ['--project','--me']
        if action == 'auto':
            keys += ['--task-file','--lead-file','--expect']
        opts = api.options(args,*keys)
        if len(args)!=1:
            raise ValueError(HELP)
        if action == 'auto':
            return _auto(api, state, args[0], opts, dry)
        result.update(_decision(api,state,args[0],opts,'requested' in switches))
    else:
        raise ValueError(HELP)
    result['mode'] = state['mode']
    if state['mode']=='auto':
        result.update(project=state['project'], members=state['members'], events=state['triggers'],
                      remaining=state['max_calls']-state['used'], limit=state['max_calls'])
    if 'json' in switches:
        api.print_json(result)
    else:
        _render(result)
    if result.get('ok') is False:
        raise api.Fail('引导文件存在冲突，未修改任何目标',1)
