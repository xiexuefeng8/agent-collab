"""Deterministic request parsing and public preflight descriptions, no model calls."""
from __future__ import annotations

from ac_headless import interaction

import hashlib
import json
import os
from pathlib import Path

VALUE_OPTIONS = {'to', 'me', 'resume', 'diff', 'model', 'effort', 'from-run', 'perspective',
                 'task-file', 'material', 'material-bundle', 'expect', 'max-output-bytes', 'max-scan-files'}
FLAG_OPTIONS = {'allow-dirty', 'force', 'json', 'dry-run', 'strict-read-only'}
MAX_TASK_BYTES = 8 * 1024 * 1024


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                     separators=(',', ':')).encode()).hexdigest()


def parse_request(args):
    positional, extra, switched = [], {}, set()
    index, literal = 0, False
    while index < len(args):
        arg = args[index]; index += 1
        if arg == '--' and not literal:
            literal = True
            continue
        if not literal and arg.startswith('--'):
            name = arg[2:]
            key = name.replace('-', '_')
            if name not in VALUE_OPTIONS | FLAG_OPTIONS:
                raise ValueError('未知参数：' + arg)
            if key in extra or key in switched:
                if name != 'material': raise ValueError('参数重复指定：' + arg)
            if name in FLAG_OPTIONS:
                switched.add(key)
                continue
            if index == len(args) or args[index].startswith('--'):
                raise ValueError(arg + ' 后面需要一个值')
            value=args[index]; index+=1
            if name == 'material': extra.setdefault(key, []).append(value)
            else: extra[key] = value
        else:
            positional.append(arg)
    expected = 2 if 'task_file' in extra else 3
    if len(positional) != expected:
        raise ValueError('用法：run/preview <场景> <目录> <任务>，或用 --task-file 指定文件；两者不能同时指定')
    if 'strict_read_only' in switched and 'allow_dirty' in switched:
        raise ValueError('--strict-read-only 与 --allow-dirty 不能同时指定')
    if 'material_bundle' in extra:
        if 'diff' in extra or 'material' in extra:
            raise ValueError('--material-bundle 不能与 --diff 或 --material 同时使用')
        lexical_folder = os.path.abspath(os.path.expanduser(positional[1]))
        folder = os.path.realpath(lexical_folder)
        path = os.path.expanduser(extra['material_bundle'])
        if not os.path.isabs(path):
            path = os.path.join(folder, path)
        # Keep symlinks unresolved so the bounded bundle loader can reject them.
        path = os.path.abspath(path)
        base = lexical_folder if os.path.commonpath([path, lexical_folder]) == lexical_folder else folder
        extra['material_bundle'] = os.path.relpath(path, base)
    for key in ('max_output_bytes', 'max_scan_files'):
        if key in extra:
            try: number = int(extra[key])
            except ValueError: raise ValueError(key + ' 必须是正整数')
            if number <= 0: raise ValueError(key + ' 必须是正整数')
            extra[key] = number
    if 'expect' in extra and (len(extra['expect']) != 64 or any(c not in '0123456789abcdef' for c in extra['expect'])):
        raise ValueError('--expect 必须是预览返回的 SHA256 指纹')
    if 'task_file' in extra:
        task_path=Path(extra['task_file']).expanduser()
        if not task_path.is_file(): raise ValueError('任务文件不存在：'+str(task_path))
        task=read_text(task_path)
        extra['task_reference']=str(task_path.resolve())
        positional.append(task)
    else:
        task_path=Path(positional[2]).expanduser()
        try: is_file=task_path.is_file()
        except OSError: is_file=False
        if is_file:
            positional[2]=read_text(task_path)
            extra['task_reference']=str(task_path.resolve())
        else: extra['task_reference']=None
    if not positional[2].strip(): raise ValueError('任务内容为空')
    if len(positional[2].encode('utf-8')) > MAX_TASK_BYTES: raise ValueError('任务超过 8 MiB 上限')
    material_paths=[]
    for item in extra.get('material',[]):
        path=Path(item).expanduser()
        if not path.is_file(): raise ValueError('材料文件不存在：'+str(path))
        material_paths.append(str(path.resolve()))
    extra['material']=material_paths
    return positional, extra, switched


def read_text(path):
    with path.open('rb') as stream: raw=stream.read(MAX_TASK_BYTES+1)
    if len(raw)>MAX_TASK_BYTES: raise ValueError('任务文件超过 8 MiB 上限')
    try: return raw.decode('utf-8-sig')
    except UnicodeDecodeError: raise ValueError('任务文件不是 UTF-8 文本：'+str(path))


def describe(config_source, member, scene, name, folder, task, model, effort, firm,
             materials, snapshot, timeout_seconds, strict, fallbacks, limits=None,
             request=None, fallback_members=None):
    """Fingerprint private configuration, but never expose commands/env values."""
    data={'schema_version':1, 'member':name, 'tool':member['kind'],
          'interaction':interaction(member), 'config_source':os.path.realpath(config_source), 'folder':folder,
          'scene':scene['id'], 'requested_model':model or None,
          'requested_effort':effort or None, 'effort_firm':firm,
          'member_fingerprint':digest(member), 'scene_fingerprint':digest(scene),
          'task_sha256':hashlib.sha256(task.encode()).hexdigest(),
          'snapshot_fingerprint':digest(snapshot),
          'materials':materials['manifest'], 'materials_fingerprint':materials['fingerprint'],
          'materials_complete':materials['complete'],
          'timeout_seconds':timeout_seconds, 'fallbacks':list(fallbacks),
          'permissions':{'write':scene['write'], 'project_execution':scene['exec'],
                         'strict':strict, 'default_enforcement':'prompt + post-run observation'},
          'resource_limits':dict(limits or {}),
          'request':dict(request or {}),
          'fallback_member_fingerprints':dict(fallback_members or {}),
          'environment_values':'not read by preview; resolved and checked at execution'}
    data['fingerprint']=digest(data)
    return data
