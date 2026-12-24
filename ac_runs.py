"""Private local run records. No credentials, process signalling or model calls."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import threading
import time
import uuid

from ac_support import safe_url
from ac_private import secure_directory, secure_file

ACTIVE = {'preparing', 'running', 'finalizing'}
HEARTBEAT_TTL = 15
SECRET_NAME = re.compile(r'token|secret|password|api.?key|credential|authorization|cookie', re.I)


class Redactor:
    def __init__(self, env=None):
        self.values = sorted({v for k,v in (env or {}).items() if SECRET_NAME.search(k) and isinstance(v,str) and len(v)>=4}, key=len, reverse=True)
    def text(self, value):
        for secret in self.values:
            value = value.replace(secret, '[REDACTED]')
        value = re.sub(r'https?://[^\s<>"\x27]+', lambda m: safe_url(m.group()), value)
        value = re.sub(r'(?i)(authorization\s*[:=]\s*(?:bearer|basic)\s+)[^\s,;]+',r'\1[REDACTED]',value)
        value = re.sub(r'(?i)((?:api[_-]?key|token|password|secret|authorization)\s*[:=]\s*)([^\s,;]+)', r'\1[REDACTED]', value)
        return value
    def clean(self, value):
        if isinstance(value,str): return self.text(value)
        if isinstance(value,list): return [self.clean(x) for x in value]
        if isinstance(value,dict): return {k:self.clean(v) for k,v in value.items()}
        return value


def fingerprint(member):
    return hashlib.sha256(json.dumps(member,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def private_text(path, text):
    path = Path(path)
    secure_directory(path.parent)
    if path.exists() or path.is_symlink(): secure_file(path)
    fd, temp = tempfile.mkstemp(dir=str(path.parent),prefix='.tmp-')
    try:
        secure_file(temp)
        with os.fdopen(fd,'w',encoding='utf-8',errors='backslashreplace') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp,path)
    finally:
        if os.path.exists(temp): os.unlink(temp)


def _folder_identity(path):
    info = os.stat(path)
    return [info.st_dev, info.st_ino]


def _timestamp(value):
    return type(value) in (int, float) and 0 < value < math.inf


def read_lease(path):
    """Observe a regular heartbeat file without following links or trusting replacements."""
    file = path / 'lease.json'
    try:
        info = file.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, 'st_file_attributes', 0) & 0x400):
            return None
        with file.open(encoding='utf-8') as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                return None
            lease = json.load(stream)
        if isinstance(lease, dict) and _timestamp(lease.get('at')):
            return lease
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _release_marker(path, record, lease):
    # A release applies only to this exact generation of the record and heartbeat.
    payload = json.dumps([record, lease], sort_keys=True, ensure_ascii=True)
    digest = hashlib.sha256(payload.encode('ascii')).hexdigest()
    return path / f'write-release-{digest}.json', digest


def _check_dead(pid):
    from ac_batch import _known_dead
    if (type(pid) is not int or (os.name == 'posix' and pid > 0x7fffffff)
            or not _known_dead(pid)):
        raise ValueError('运行所有者或后端进程仍在，或无法核实其退出状态')


class RunStore:
    def __init__(self, config_path, writer):
        self.root = Path(config_path).resolve().parent / 'runs'
        self.writer = writer
    def directory(self, rid):
        if not isinstance(rid,str) or not re.fullmatch('[0-9a-f]{32}',rid):
            raise ValueError('非法运行 ID')
        path=self.root/rid
        if path.is_symlink(): raise ValueError('运行目录不能是符号链接')
        return path

    def _record(self, path):
        with (path/'record.json').open(encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.get('schema_version') != 1 or data.get('id') != path.name:
            raise ValueError('未知或损坏的运行记录版本')
        return data

    def read(self, rid):
        path = self.directory(rid)
        record = self._record(path)
        return self.observed(path, record)

    def observed(self, path, record):
        """Apply the same live lease rules to normal reads and safe export reads."""
        rid = record['id']
        data = dict(record)
        # Never infer permission to dispatch from fields on the original record.
        data.pop('write_released', None)
        data.pop('released_at', None)
        if data.get('status') not in ACTIVE | {'interrupted'}:
            return data
        lease = read_lease(path)
        heartbeat = lease['at'] if lease else data['started_at']
        if lease and isinstance(lease.get('progress'), dict):
            data['progress'] = lease['progress']
        if time.time() - heartbeat < HEARTBEAT_TTL:
            return data
        if data['status'] in ACTIVE:
            data.update(status='interrupted', error={'category': 'interrupted',
                'message': '运行所有者心跳已中断；副作用未知，重新执行前检查目录'})
        if data.get('write') is True:
            try:
                marker, evidence = _release_marker(path, record, lease)
                if not marker.is_file() or marker.is_symlink():
                    return data
                saved = json.loads(marker.read_text(encoding='utf-8'))
                if (isinstance(saved, dict) and saved.get('schema_version') == 1
                        and saved.get('confirmed_stopped') is True and saved.get('id') == rid
                        and _timestamp(saved.get('released_at'))
                        and saved.get('evidence') == evidence):
                    data.update(write_released=True, released_at=saved['released_at'])
            except (OSError, ValueError, TypeError):
                pass  # Unreadable evidence must keep the write reservation.
        return data

    def release_interrupted(self, rid, folder):
        """Caller holds the dispatch lock and explicitly confirmed external writers stopped."""
        path = self.directory(rid)
        if self.root.is_symlink() or any((path/name).is_symlink() for name in ('record.json', 'lease.json')):
            raise ValueError('无法核实运行记录路径')
        record = self._record(path)
        if (record.get('write') is not True or not isinstance(record.get('status'), str)
                or record['status'] not in ACTIVE | {'interrupted'} or record.get('ended_at') is not None):
            raise ValueError('只能解除已中断的写任务占用')
        original = record.get('folder')
        target = Path(folder).resolve()
        if (not isinstance(original, str) or not target.is_dir() or Path(original) != target
                or ('folder_identity' in record and record['folder_identity'] != _folder_identity(target))):
            raise ValueError('原目录不存在、目录身份改变或指定目录与原任务不一致')
        if record.get('batch_id') or target.is_relative_to(self.root.parent/'batches'):
            raise ValueError('批次副本不能单独解除写占用')
        try:
            lease = json.loads((path/'lease.json').read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise ValueError('无法读取有效心跳记录，占用未解除') from exc
        if (not isinstance(lease, dict) or not _timestamp(lease.get('at'))
                or not _timestamp(record.get('started_at'))
                or not record['started_at'] <= lease['at'] <= time.time() - HEARTBEAT_TTL):
            raise ValueError('心跳仍然有效或状态无法核实')
        _check_dead(record.get('owner_pid'))
        for source in (record, record.get('progress', {}), lease.get('progress', {})):
            if not isinstance(source, dict):
                raise ValueError('无法核实后端进程状态')
            if 'backend_pid' in source:
                _check_dead(source['backend_pid'])
        marker, evidence = _release_marker(path, record, lease)
        if os.path.lexists(marker):
            raise ValueError('当前运行记录和心跳已有解除占用记录，请检查原任务状态')
        released_at = time.time()
        self.writer(str(marker), {'schema_version': 1, 'id': rid, 'released_at': released_at,
                                  'confirmed_stopped': True, 'evidence': evidence})
        current = self.read(rid)
        if not current.get('write_released') or current.get('released_at') != released_at:
            raise ValueError('运行记录或心跳发生变化，占用未解除')
        return {'id': rid, 'status': 'interrupted', 'write_released': True, 'released_at': released_at}

    def all(self):
        if not self.root.exists():return []
        result=[]
        for path in self.root.iterdir():
            if not re.fullmatch('[0-9a-f]{32}',path.name) or path.is_symlink():continue
            try: result.append(self.read(path.name))
            except (OSError,ValueError,TypeError):continue
        return sorted(result,key=lambda x:x['started_at'],reverse=True)
    def create(self, info, redactor, rid=None):
        secure_directory(self.root)
        rid=rid or uuid.uuid4().hex
        path=self.directory(rid)
        if path.exists(): raise ValueError("运行 ID 已存在")
        secure_directory(path)
        data=dict(info,schema_version=1,id=rid,status='preparing',started_at=time.time(),owner_pid=os.getpid(),cancel_nonce=uuid.uuid4().hex,ended_at=None)
        if data.get('write') is True:
            data['folder_identity'] = _folder_identity(data['folder'])
        self.writer(str(path/'record.json'),redactor.clean(data))
        return RunHandle(self,data,redactor)
    def cancel(self,rid):
        data=self.read(rid)
        if data['status'] not in ACTIVE:raise ValueError('该运行已结束或心跳中断，不能取消')
        self.writer(str(self.directory(rid)/'cancel.json'),{'nonce':data['cancel_nonce'],'at':time.time()})
        return {'id':rid,'status':'cancellation_requested','mechanism':'owner-cooperative; no PID signal'}
    def prune(self,keep,days,protected=()):
        if keep<0 or days<0:raise ValueError('保留数量和天数不能为负数')
        removed=[]
        terminal=[r for r in self.all() if r['status'] in {'succeeded','failed','timed_out','cancelled','guard_failed'}]
        for index,r in enumerate(terminal):
            if r['id'] in protected: continue
            if index>=keep or time.time()-r['started_at']>days*86400:
                shutil.rmtree(self.directory(r['id']))
                removed.append(r['id'])
        return removed


class RunHandle:
    def __init__(self,store,data,redactor):
        self.store,self.data,self.redactor=store,data,redactor
        self.path=store.directory(data['id'])
        self.stop=threading.Event()
        self.thread=threading.Thread(target=self.heartbeat,daemon=True)
        self.thread.start()
    def heartbeat(self):
        while not self.stop.is_set():
            try:self.store.writer(str(self.path/'lease.json'),self.redactor.clean({'at':time.time(),
                'progress':dict(getattr(self,'progress',{}),heartbeat_kind='owner_liveness')}))
            except OSError:return
            self.stop.wait(1)
    def cancelled(self):
        try:
            data=json.loads((self.path/'cancel.json').read_text(encoding='utf-8'))
            return data.get('nonce')==self.data['cancel_nonce']
        except (OSError,ValueError,AttributeError):return False
    def material(self,name,text):
        private_text(self.path/name,self.redactor.text(text))
    def update(self,**fields):
        self.data.update(fields)
        self.store.writer(str(self.path/'record.json'),self.redactor.clean(self.data))
    def finish(self,outcome):
        try:
            self.update(**outcome,ended_at=time.time())
        finally:
            self.stop.set();self.thread.join(timeout=2)
        return self.redactor.clean(self.data)
