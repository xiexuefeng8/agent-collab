"""Lead-adjudicated observations. Never infer agreement, quality or impact from a vote."""
from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import re
import time

import ac_cases as cases
import ac_discussion as discussion
from ac_request import digest, read_text


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _fields(data, keys, text=()):
    _require(isinstance(data,dict) and set(data)==set(keys.split()), '请核对字段 ' + keys)
    for name in text:
        data[name] = discussion._text(data[name])


def _id(key):
    _require(isinstance(key,str) and re.fullmatch(r'[A-Za-z0-9_-]{1,64}',key),'无效的条目编号')
    return key


def _items(rows):
    _require(isinstance(rows,list) and len(rows)<=128, '每组最多 128 项')
    seen = set()
    for row in rows:
        _require(isinstance(row,dict) and _id(row.get('id')) not in seen,'条目编号重复')
        seen.add(row['id'])
        yield row


def _decision(data, doc, lead_file):
    _fields(doc, 'discussion_id fingerprint conclusion changed reason findings predictions', ('conclusion','reason'))
    plan = data['plan']
    _require(data['status']=='succeeded' and doc['fingerprint']==plan['fingerprint'],
             '只可裁决输入指纹匹配且完整交付的研讨')
    baseline = bool(plan['lead_sha256'])
    if baseline:
        _require(lead_file and cases.sha(read_text(Path(lead_file).expanduser()))==plan['lead_sha256'],
                 '请提供派发前的初判原件，摘要须与预览一致')
    else:
        _require(not lead_file,'不可事后补录初判')
    _require(type(doc['changed']) is bool if baseline else doc['changed'] is None,
             '有初判时 changed 须为布尔值，缺初判时填 null')
    runs = {r['run_id'] for group in data['rounds'] for r in group['responses']}
    accounted, roots, ids = set(), set(), set()
    for row in _items(doc['findings']):
        _fields(row, 'id sources issue kind dissent verdict action evidence reason', ('issue','evidence','reason'))
        sources = row['sources']
        _require(isinstance(sources,list) and sources and all(isinstance(s,str) and s in runs for s in sources)
                 and len(set(sources))==len(sources),'观点须关联本次研讨的有效运行 ID')
        accounted.update(sources)
        root = row['issue'].casefold()
        _require(root not in roots,'同一观点请归并来源后登记')
        roots.add(root)
        ids.add(row['id'])
        _require(row['kind'] in ('known','new','alternative','correction'),'未知观点类别')
        _require(type(row['dissent']) is bool if baseline else
                 row['dissent'] is None and row['kind'] not in ('correction','new'),
                 '无初判时 dissent 填 null，不能认定首创新见或纠正原假设')
        _require(row['kind']!='correction' or row['dissent'] is True,'假设纠正须说明与初判的分歧')
        _require(row['verdict'] in ('confirmed','refuted','unknown')
                 and row['action'] in ('adopt','reject','defer'),'请分开记录事实核实与取舍')
        _require(row['action']=='defer' or (row['verdict']!='unknown' and
                 (row['action']!='adopt' or row['verdict']=='confirmed')),'未核实的意见需保留待定，已证伪的意见不能采纳')
    _require(accounted==runs, '需逐项处理每轮成员意见，重复意见可合并并保留来源')
    for p in _items(doc['predictions']):
        _fields(p,'id finding claim criterion due', ('claim','criterion','due'))
        _require(_id(p['finding']) in ids,'预测必须引用本次决策中的观点')
        _require(re.fullmatch(r'\d{4}-\d{2}-\d{2}',p['due']) and
                 date.fromisoformat(p['due'])>=date.fromtimestamp(data['created_at']),'预测须指定研讨当天或之后的核验日期')
    if data['decision']:
        _require(data['decision']==doc,'已登记决策，请用 observe 追加证据')
        return False
    _require(all(date.fromisoformat(p['due'])>=date.today() for p in doc['predictions']),
             '不能把已过期结论补记为未来预测')
    data.update(decision=doc, decision_digest=digest(doc), decided_at=time.time())
    return True


def _observe(data, doc):
    _fields(doc,'discussion_id decision_digest kind target outcome evidence', ('evidence',))
    decision = data['decision']
    _require(decision and doc['decision_digest']==data['decision_digest'],'决策缺失或摘要不一致')
    kind, target = doc['kind'], _id(doc['target'])
    if kind=='prediction':
        lookup = {p['id']:date.fromisoformat(p['due']) for p in decision['predictions']}
        _require(target in lookup and lookup[target]<=date.today(),'预测不存在或尚未到核验日期')
        allowed = ('supported','refuted')
    elif kind=='impact':
        _require(target=='decision','请核实整体决策的实际影响')
        allowed = ('improved','unchanged','worse')
    elif kind=='blind_spot':
        allowed = ('confirmed',)
    elif kind=='recheck':
        findings = {f['id']:f for f in decision['findings']}
        _require(target in findings and findings[target]['evidence']!=doc['evidence'],'重审必须引用原观点并提供新证据')
        allowed = ('confirmed','refuted','unknown')
    else:
        raise ValueError('未知观察类型')
    _require(doc['outcome'] in allowed,'观察结果不适用于该类型')
    for old in data['observations']:
        if (old['kind'],old['target'])==(kind,target):
            if all(old[k]==v for k,v in doc.items()):
                return False
            _require(kind=='recheck' and old['evidence']!=doc['evidence'],'核验已登记或未提供新证据')
        if kind==old['kind']=='blind_spot':
            _require(old['evidence']!=doc['evidence'],'请合并重复盲点')
    data['observations'].append(dict(doc,at=time.time()))
    return True


def update(api,args):
    action,uid = args[:2]
    options = {}
    for index in range(2,len(args),2):
        key = args[index]
        _require(key in ('--file','--lead-file') and key not in options and index+1<len(args),'请核对裁决文件参数')
        options[key]=args[index+1]
    _require('--file' in options and (action=='decide' or '--lead-file' not in options),'需要 --file，只有初次裁决可提供 --lead-file')
    raw = read_text(Path(options['--file']).expanduser())
    try:
        doc = json.loads(raw,object_pairs_hook=discussion._unique)
    except (ValueError,RecursionError) as exc:
        raise ValueError('裁决或观察文件需为有效 JSON，字段不可重复') from exc
    _require(isinstance(doc,dict) and doc.get('discussion_id')==uid,'研讨编号不匹配')
    doc = api.Redactor(os.environ).clean(doc)
    with api.state_lock():
        data = discussion.load(api,uid)
        changed = (_decision(data,doc,options.get('--lead-file')) if action=='decide' else _observe(data,doc))
        if changed:
            discussion.save(api,data)
    return data


def summary(api):
    folder = Path(api.config_path()).resolve().parent/'deliberations'
    stats = dict(discussions=0,decided=0,with_baseline=0,incomplete=0,pending=0,
                 verified_dissent=[0,0],assumption_corrections=[0,0],confirmed_new=0,
                 confirmed_alternatives=0,rejected_confirmed=0,forecast_accuracy=[0,0],
                 forecasts_pending=0,improvement=[0,0],blind_spots=0,model_calls=0,
                 known_cost_usd=0.0,cost_coverage=[0,0],cost_per_new_usd=None,
                 source='lead_adjudication',unit='merged finding per discussion')
    if not os.path.lexists(folder):
        return stats
    for path in sorted(cases._checked_dir(folder).glob('*.json')):
        data = discussion.load(api,path.stem)
        stats['discussions']+=1
        stats['incomplete']+=data['status']!='succeeded'
        for group in data['rounds']:
            for r in group['responses']:
                stats['cost_coverage'][1]+=1
                if r['cost_usd'] is not None:
                    stats['cost_coverage'][0]+=1
                    stats['known_cost_usd']+=r['cost_usd']
        d = data['decision']
        if not d:
            continue
        stats['decided']+=1
        baseline = bool(data['plan']['lead_sha256'])
        stats['with_baseline']+=baseline
        latest = {}
        stats['forecasts_pending']+=len(d['predictions'])
        for obs in data['observations']:
            kind, outcome = obs['kind'],obs['outcome']
            if kind=='recheck':
                latest[obs['target']]=outcome
            elif kind=='blind_spot':
                stats['blind_spots']+=1
            else:
                k = 'improvement' if kind=='impact' else 'forecast_accuracy'
                stats[k][1]+=1
                stats[k][0]+=outcome in ('improved','supported')
                stats['forecasts_pending']-=kind=='prediction'
        for f in d['findings']:
            verdict = latest.get(f['id'],f['verdict'])
            if verdict=='unknown':
                stats['pending']+=1
                continue
            valid = verdict=='confirmed'
            if f['dissent']:
                stats['verified_dissent'][1]+=1
                stats['verified_dissent'][0]+=valid
            if f['kind']=='correction':
                stats['assumption_corrections'][1]+=1
                stats['assumption_corrections'][0]+=valid
            stats['confirmed_new']+=valid and baseline and f['kind'] in ('new','alternative','correction')
            stats['confirmed_alternatives']+=valid and f['kind']=='alternative'
            stats['rejected_confirmed']+=valid and f['action']=='reject'
    stats['known_cost_usd']=round(stats['known_cost_usd'],10)
    if stats['confirmed_new'] and stats['cost_coverage'][0]==stats['cost_coverage'][1]:
        stats['cost_per_new_usd']=stats['known_cost_usd']/stats['confirmed_new']
    return stats
