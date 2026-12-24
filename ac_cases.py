"""Versioned, local review cases. The single writer lock also orders batch pruning.

Each revision is one atomically published event containing a top-level delta.
Readers reconstruct the requested cut of the log without using a mutable index.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
import uuid

import ac_batch
from ac_private import secure_directory
from ac_request import digest

ID = re.compile(r'[0-9a-f]{32}')
HASH = re.compile(r'[0-9a-f]{64}')


def uid():
    return uuid.uuid4().hex


def checked_id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError('需要 32 位小写十六进制 ID')
    return value


def sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def root(api):
    return Path(api.config_path()).resolve().parent / 'cases'


def _checked_dir(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or ac_batch._is_link(info):
        raise ValueError('案件目录不允许链接或特殊文件')
    if os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise ValueError('案件目录权限异常')
    return path


def directory(api, cid):
    return _checked_dir(_checked_dir(root(api)) / checked_id(cid))


def _read(path):
    info = path.lstat()
    if (ac_batch._is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or (os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
        raise ValueError('案件记录路径或权限异常')
    with path.open(encoding='utf-8') as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError('案件记录读取时被替换')
        return json.load(stream)


def load_case(api, cid, as_of=None):
    events = _checked_dir(directory(api, cid) / 'events')
    case, previous = {}, None
    for n, file in enumerate(sorted(events.glob('*.json')), 1):
        event = _read(file)
        if not isinstance(event, dict):
            raise ValueError('案件事件不是 JSON 对象')
        checksum = event.pop('checksum', None)
        if (file.name != f'{n:08d}.json' or event.get('schema_version') != 1
                or event.get('previous') != previous or event.get('revision') != n
                or event.get('case_id') != cid or digest(event) != checksum
                or not isinstance(event.get('set'), dict)):
            raise ValueError('案件历史断号、摘要不符或版本未知，停止操作')
        if as_of is not None and event['at'] > as_of:
            break
        case.update(event['set'])
        if case.get('case_id') != cid or case.get('revision') != n:
            raise ValueError('案件内容与事件不一致')
        previous = checksum
    if not case and as_of is None:
        raise ValueError('缺少案件事件')
    return case


def list_cases(api, as_of=None):
    if not os.path.lexists(root(api)):
        return
    for path in sorted(_checked_dir(root(api)).iterdir()):
        if not ID.fullmatch(path.name):
            continue
        try:
            case = load_case(api, path.name, as_of)
            if case:
                yield case
        except (ValueError, TypeError, KeyError, OSError) as exc:
            yield {'case_id': path.name, 'error': str(exc)}


def protected_batches(api):
    """Caller holds state_lock. Fail closed on corrupt references."""
    result = set()
    for case in list_cases(api):
        if case.get('error'):
            raise ValueError('存在无法核实的案件，暂停清理批次')
        if not case.get('archived_at'):
            for item in case['rounds']:
                for attempt in item['attempts']:
                    result.add(checked_id(attempt['batch_id']))
    return result


def append(api, case, action, *, creating=None):
    """Publish under state_lock. Revision checks apply even to resumed owners."""
    cid = checked_id(case['case_id'])
    rev = case['revision']
    events = _checked_dir((creating or directory(api, cid)) / 'events')
    old = load_case(api, cid) if rev else {}
    if old.get('revision', 0) != rev:
        raise ValueError('revision_conflict，请重新读取案件')
    previous = _read(events/f'{rev:08d}.json')['checksum'] if rev else None
    path = events / f'{rev+1:08d}.json'
    if os.path.lexists(path):
        raise ValueError('案件事件已存在')
    at = max(time.time(), old.get('updated_at', 0))
    case.update(revision=rev+1, updated_at=at, last_event=action)
    event = dict(schema_version=1, case_id=cid, revision=rev+1, previous=previous,
                 at=at, action=action, actor='local-cli',
                 set={k: v for k, v in case.items() if k not in old or v != old[k]})
    event['checksum'] = digest(event)
    ac_batch._write(path, event)
    return case


def identity(folder):
    info = Path(folder).stat()
    return [info.st_dev, info.st_ino]


def create(api, folder, task_path, task):
    folder = Path(folder).expanduser().resolve(strict=True)
    if not folder.is_dir() or not task.strip():
        raise ValueError('需要源目录和非空任务')
    ac_batch._distinct(folder, [root(api), root(api).parent/'batches', root(api).parent/'runs'])
    scene = api.scene_of('review')
    if scene['write'] or scene['exec']:
        raise ValueError('case 只允许只读、无执行权限的 review 场景')
    cid = uid()
    case = dict(schema_version=1, case_id=cid, revision=0, status='open', scene='review',
                folder=str(folder), folder_identity=identity(folder), created_at=time.time(),
                task_reference=str(Path(task_path).expanduser().resolve()), task_sha256=sha(task),
                max_rounds=min(2, scene.get('max_rounds') or 2), rounds=[], claims={}, issues={},
                verifications=[], requests={}, active=None, archived_at=None)
    with api.state_lock():
        secure_directory(root(api))
        base = root(api) / ('.creating-'+cid)
        base.mkdir(mode=0o700)
        for path in (base, base/'events', base/'plans', base/'trees'):
            secure_directory(path)
        append(api, case, 'create', creating=base)
        base.rename(root(api)/cid)
        return case


def require_open(case, revision=None):
    if case.get('active'):
        raise ValueError('案件正在派发，请先等待或执行 case reconcile')
    if case['status'] != 'open':
        raise ValueError('案件已关闭')
    if revision is not None and case['revision'] != revision:
        raise ValueError('revision_conflict，请读取最新修订号')


def save_plan(api, plan):
    plans = _checked_dir(directory(api, plan['case_id']) / 'plans')
    path = plans / (checked_id(plan['plan_id'])+'.json')
    if os.path.lexists(path):
        raise ValueError('计划 ID 重复')
    ac_batch._write(path, plan)


def load_plan(api, cid, pid, expect):
    plans = _checked_dir(directory(api, cid) / 'plans')
    plan = _read(plans/(checked_id(pid)+'.json'))
    if (not isinstance(plan, dict) or plan.get('case_id') != cid or plan.get('plan_id') != pid
            or plan.get('schema_version') != 1 or not HASH.fullmatch(expect)
            or plan.get('plan_digest') != expect or digest(plan.get('binding')) != expect
            or plan['binding'].get('case_id') != cid):
        raise ValueError('stale_plan，计划或 --expect 摘要不一致')
    return plan


def config_digest(config, scene):
    # A sibling may record its own successful test during dispatch.
    return digest({'members': config['members'], 'scenes': config['scenes'], 'scene': scene,
                   'concurrency': config.get('concurrency'), 'batch': config.get('batch'),
                   'removed_members': config.get('removed_members')})


def take_dispatch(api, config, scene, name, folder, task, extra):
    """Only case children receive this transient envelope. Do not pass it to a backend."""
    raw = os.environ.pop('AGENT_COLLAB_DISPATCH', None)
    if raw is None:
        return None
    dispatch = json.loads(raw)
    if not isinstance(dispatch, dict):
        raise ValueError('无效派发记录')
    checked_id(dispatch.get('case_id'))
    checked_id(dispatch.get('batch_id'))
    checked_id(dispatch.get('run_id'))
    if (scene['id'] != 'review' or scene['write'] or scene['exec']
            or dispatch.get('member') != name or dispatch.get('folder') != folder
            or dispatch.get('task_sha256') != sha(task) or extra.get('resume_session')
            or dispatch.get('config_digest') != config_digest(config, scene)):
        raise ValueError('派发身份、任务或配置已变化')
    return dispatch


def check_intent(api, dispatch, folder):
    """Called under state_lock before claiming the unique run directory."""
    case = load_case(api, dispatch['case_id'])
    active = case.get('active') or {}
    if active.get('batch_id') != dispatch['batch_id']:
        raise ValueError('派发意图已失效')
    order = active['run_ids']
    i = order.index(dispatch['run_id'])
    expected = ac_batch._directory(root(api).parent, active['batch_id'])/'children'/str(i)
    if (str(expected) != folder or active['members'][i] != dispatch['member']
            or active['config_digest'] != dispatch['config_digest']
            or active['task_sha256'] != dispatch['task_sha256']
            or os.path.lexists(api.run_store().directory(dispatch['run_id']))):
        raise ValueError('派发记录与运行目录不符，或该运行已领取')
    return active


def check_copy(api, dispatch, folder, extra, active):
    tree = ac_batch._tree(folder, max_files=extra.get('max_scan_files', 100000),
                          max_bytes=active['max_snapshot_bytes'], check=lambda: api.remaining(30))
    if tree['omissions'] or digest(tree['files']) != dispatch['input_digest']:
        raise ValueError('子任务副本已变化，调用已停止')


def trees(api, case):
    return _checked_dir(directory(api, case['case_id'])/'trees')


def source_path(api, case, number):
    return trees(api, case)/checked_id(case['rounds'][number-1]['batch_id'])


def archive(api, cid, revision):
    with api.state_lock():
        case = load_case(api, cid)
        if case['archived_at']:
            return case
        if case['revision'] != revision or case['active'] or case['status'] not in (
                'closed_verified', 'closed_with_gaps'):
            raise ValueError('请先结案并核对当前修订号')
        base = trees(api, case)
        # The private archive keeps all events and issue references, not source copies.
        if not (base/'record.json').exists():
            ac_batch._write(base/'record.json', {'case_id': cid})
        key = ac_batch._plain_tree(base)
        if key is None:
            raise ValueError('案件副本含未知文件，未解除引用')
        ac_batch._remove_detached(base, key)
        secure_directory(base)
        case['archived_at'] = time.time()
        return append(api, case, 'archive')
