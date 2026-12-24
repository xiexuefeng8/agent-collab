"""Result envelopes and metadata. Standard-library only; no backend side effects."""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit


def classify_error(value: Any, default: str = 'unknown') -> str:
    """Prefer explicit structured codes, then conservative text patterns."""
    if isinstance(value, dict):
        code = value.get('code') or value.get('type') or value.get('status')
        if code is not None:
            category = classify_error(str(code), '')
            if category:
                return category
        text = json.dumps(value, ensure_ascii=False)
    else:
        text = str(value)
    patterns = (
        ('local_bind_denied', r'listen tcp(?:4|6)? (?:127\.0\.0\.1|\[::1\]):\d+: bind: (?:operation not permitted|permission denied)'),
        ('quota', r'quota|credit.?exhaust|insufficient.?credit|daily.?limit|额度|余额不足'),
        ('rate_limit', r'429|rate.?limit|too many requests|限流'),
        ('auth', r'401|unauth|authenticat|not logged|login|sign.?in|invalid.?api.?key|登录'),
        ('timeout', r'timeout|timed out|超过.*时限|超过.*分钟|超时'),
        ('config', r'unknown.?model|invalid.?model|找不到.*程序|配置|可选值|unsupported'),
        ('network', r'connection|ECONN|ENOTFOUND|DNS|network|TLS|网络'),
        ('protocol', r'json|protocol|没返回结果|没给回答|没拿到回答|中途退出'),
    )
    return next((category for category, pattern in patterns if re.search(pattern, text, re.I)), default)


def extract_object(text: str) -> dict[str, Any]:
    """Decode complete outer objects; malformed containers never promote their children."""
    decoder = json.JSONDecoder()
    candidates = []
    cursor = 0
    while cursor < len(text):
        start = text.find('{', cursor)
        if start < 0:
            break
        depth, quoted, escaped = 0, False, False
        end = None
        for index in range(start,len(text)):
            char=text[index]
            if quoted:
                if escaped: escaped=False
                elif char == "\\": escaped=True
                elif char == '"': quoted=False
            elif char == '"': quoted=True
            elif char == '{': depth+=1
            elif char == '}':
                depth-=1
                if depth==0:
                    end=index+1
                    break
        if end is None:
            break
        try:
            obj = decoder.decode(text[start:end])
            if isinstance(obj,dict): candidates.append(obj)
        except ValueError:
            pass
        cursor=end
    result_keys = {'result','response','final','is_error','error'}
    return next((obj for obj in reversed(candidates) if result_keys.intersection(obj)),candidates[-1] if candidates else {})


def native_result(data: dict[str, Any], answer_key: str, session_key: str, returncode: int,
                  resume: str = '') -> dict[str, Any]:
    answer = data.get(answer_key)
    answer = answer if isinstance(answer, str) else ''
    reported_status = data.get('status') or data.get('subtype')
    bad_status = reported_status is not None and str(reported_status).lower() not in {'completed','complete','success','succeeded','ok','done'}
    failed = returncode != 0 or bool(data.get('is_error') or data.get('error')) or data.get('ok') is False or bad_status
    error = data.get('error') or (answer if data.get('is_error') else '') or ('Unconfirmed backend completion: '+str(reported_status) if bad_status else '')
    usage = data.get('usage')
    safe_usage = {k:v for k,v in usage.items() if k in ('input_tokens','output_tokens','cache_read_input_tokens','cache_creation_input_tokens','total_tokens') and type(v) in (int,float) and v >= 0} if isinstance(usage,dict) else {}
    if type(data.get('total_cost_usd')) in (int,float):
        safe_usage['cost_usd'] = data['total_cost_usd']
    models = list(data['modelUsage']) if isinstance(data.get('modelUsage'),dict) and data['modelUsage'] else data.get('model')
    return {'answer':answer, 'final_answer':answer if not failed else None,
            'session':str(data.get(session_key) or resume or '') if session_key else '',
            'problems':[], 'exit_code':returncode, 'backend_status':'failed' if failed else 'completed',
            'backend_reported_status':reported_status, 'answer_strategy':'backend_result_field',
            'events':[], 'reported_model':models or None, 'reported_effort':data.get('effort') or None,
            'usage':safe_usage or None,
            'error':{'category':classify_error(error, 'protocol' if bad_status else 'unknown'), 'message':str(error or f'backend exited {returncode}'), 'source':'backend'} if failed else None}


def _diagnostic_detail(lines):
    detail = '\n'.join(lines).strip()
    if detail.startswith('{'):
        try:
            obj = json.loads(detail)
        except (ValueError, RecursionError):
            return False
        return isinstance(obj, dict) and 'error' in obj
    # Avoid treating arbitrary prose after a failure as a continuation.
    return all(re.fullmatch(r'(?:\d{3}\s+)?(?:too many requests|service unavailable|bad gateway|'
                            r'gateway timeout|internal server error|unauthorized|forbidden|'
                            r'(?:request[-_ ]?id|retry-after):\s*\S+|(?:EAI_AGAIN|ENOTFOUND|ECONNRESET)\b.*)'
                            r'\.?', line.strip(), re.I) for line in lines if line.strip())


def claude_result(data, returncode, resume=''):
    """Separate provider diagnostics from partial review evidence, also on timeout."""
    result = native_result(data, 'result', 'session_id', returncode, resume)
    tokens = (result['usage'] or {}).get('output_tokens')
    if data.get('is_error') is not True or tokens:
        return result
    text = result['answer'].strip()
    if not text:
        return result
    lines = text.splitlines()
    # Keep ambiguous, mixed and structured review output. Missing usage alone
    # cannot establish that a message consists only of a provider error.
    if re.search(r'(?i)"(?:claims|verifications)"\s*:|\.\w+:\d+|\[[高中低]\]', text):
        return result
    if lines[0].startswith('API Error:'):
        if len(lines) > 1 and (tokens != 0 or not _diagnostic_detail(lines[1:])):
            return result
    elif (tokens != 0 or len(lines) != 1
          or not re.fullmatch(r'(?:Invalid API key|Not logged in|Credit balance is too low)'
                              r'(?:\s*·\s*(?:Fix external API key|Please run /login))?\.?', text, re.I)):
        return result
    if result['error']['message'] != text:
        result['error']['diagnostic'] = text
    result['answer'] = ''
    return result


def review_answer(run):
    """Keep the transcript in the run. Only the ACP final segment is a review."""
    result = run.get('result') or {}
    key = 'answer'
    if (run.get('identity') or {}).get('tool') == 'acp':
        if 'final_answer' in result or any(e.get('type') == 'tool_call' for e in result.get('events') or []):
            key = 'final_answer'
    text = result.get(key)
    return text if isinstance(text, str) else ''


def safe_url(value: str) -> str:
    try:
        p = urlsplit(value)
        if p.scheme not in ('http','https') or not p.hostname:
            return '[unverified gateway]'
        host = p.hostname
        if ':' in host:
            host = '[' + host + ']'
        if p.port:
            host += ':' + str(p.port)
        return urlunsplit((p.scheme,host,p.path,'',''))
    except ValueError:
        return '[invalid gateway]'


CAPABILITIES = {
    kind: {'resume': kind != 'openclaw' if kind != 'acp' else None,
           'models':kind in ('agy','acp'), 'reported_model': None,
           'usage': None, 'strict_readonly':False, 'cancel':'owned_process',
           'events':kind == 'acp'}
    for kind in ('claude','codex','agy','zcode','openclaw','acp')
}
