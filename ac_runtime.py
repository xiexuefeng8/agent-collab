"""Small, credential-free observations of the current command host.

A successful probe never implies a working provider or a logged-in CLI.
No payload, URL path, address or credential is returned to callers.
"""
from __future__ import annotations

import errno
import os
import socket
import threading
from urllib.parse import urlsplit
from urllib.request import proxy_bypass_environment


def network_disabled():
    # Only the parent host can report its restrictions. A member's env may
    # omit these hints or contain unrelated user settings.
    return os.environ.get('CODEX_SANDBOX_NETWORK_DISABLED') == '1'


def _dns_target(env):
    """Only resolve an explicit endpoint. Do not guess a provider URL."""
    raw = env.get('ANTHROPIC_BASE_URL')
    if not raw or any(env.get(k) for k in ('CLAUDE_CODE_USE_BEDROCK',
            'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY', 'ANTHROPIC_UNIX_SOCKET')):
        return None, None
    try:
        endpoint = urlsplit(raw)
        if not endpoint.hostname or endpoint.scheme not in ('http', 'https'):
            return None, None
        proxies = {key: env.get(key+'_proxy', env.get(key.upper()+'_PROXY', ''))
                   for key in ('http','https','all','no')}
        proxy = proxies[endpoint.scheme] or proxies['all']
        host = endpoint.hostname
        if proxy and not proxy_bypass_environment(
                host + (':'+str(endpoint.port) if endpoint.port else ''), proxies):
            return 'proxy', urlsplit(proxy if '://' in proxy else '//'+proxy).hostname
        return 'gateway', host
    except (UnicodeError, ValueError):
        return None, None


def _resolve(host, timeout):
    # getaddrinfo has no portable per-call timeout. Never log resolver text.
    result = []
    def resolve():
        try:
            records = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            result.append('ok' if records else 'failed')
        except (OSError, UnicodeError, ValueError):
            result.append('failed')
    worker = threading.Thread(target=resolve, daemon=True)
    worker.start()
    worker.join(timeout)
    return result[0] if result else 'timeout'


def probe(kind, env, timeout=2.0):
    if kind == 'agy':
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(('127.0.0.1', 0))
            return {'loopback_bind':'ok'}
        except OSError as exc:
            denied = exc.errno in (errno.EPERM, errno.EACCES) or isinstance(exc, PermissionError)
            return {'loopback_bind':'denied' if denied else 'failed', 'errno':exc.errno}
    if kind == 'claude':
        target, host = _dns_target(env)
        return {'target':target, 'dns':_resolve(host, timeout) if host else 'unknown'}
    return {'status':'unsupported'}


def launch_blocker(member, env, timeout=2.0):
    """Fail fast only on pinned native CLIs and corroborated host restrictions."""
    if not network_disabled() or member.get('cli_source') not in ('vscode-claude', 'standalone-agy'):
        return None
    check = probe(member['kind'], env, timeout)
    if check.get('loopback_bind') == 'denied':
        return 'local_bind_denied', '本机回环端口绑定被拒绝（127.0.0.1），未启动 Antigravity。请检查主会话的本地网络权限。'
    if check.get('target') == 'gateway' and check.get('dns') == 'failed':
        return 'network_policy', '主会话禁用命令联网且 Claude 网关 DNS 解析失败，未启动 Claude Code。请检查主会话的网络权限。'
    return None
