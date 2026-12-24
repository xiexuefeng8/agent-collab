"""Validate the configured entry point, never the prompt or provider response.

This prevents accidental UI routes. Configured custom CLI code must still be
trusted; subprocess validation cannot constrain a separate host or OS desktop.
"""
import os
import re
import shlex
import shutil


LEAD_RULE = ('用户只与主助手交互。只用已配置的后台 CLI 或 ACP 标准输入输出。'
             '失败时由主助手核实并汇报，不打开或操作其他助手的桌面客户端、网页或交互终端，'
             '不要求用户切换页面，不绕过协作入口另行派发。')
CHILD_RULE = ('[协作约束] 仅通过本次后台调用向主助手返回结果。'
              '禁止打开或操作其他助手的桌面客户端、网页或交互终端。'
              '遇到权限、登录或连接问题，返回阻塞原因，不另行派发。')
BLOCKED = frozenset((
    'open', 'xdg-open', 'gio', 'start', 'explorer', 'osascript', 'wscript', 'cscript',
    'rundll32',
    'terminal', 'iterm', 'iterm2', 'wt', 'terminal-notifier', 'safari', 'firefox',
    'chrome', 'google chrome', 'google-chrome', 'msedge', 'chromium', 'brave',
    'code', 'code-insiders', 'visual studio code', 'antigravity', 'cursor',
))
WRAPPERS = frozenset(('cmd', 'powershell', 'pwsh', 'env', 'sh', 'bash', 'zsh', 'fish'))
INTERACTIVE = frozenset(('-i', '--interactive', '--prompt-interactive', '--remote-control',
                          '--remote-agent', '--ide', '--browser', '--open-browser', '--chrome'))
VSCODE = re.compile(r'/(?:\.vscode|\.vscode-insiders)/extensions/anthropic\.claude-code-[^/]+'
                    r'/resources/native-binary/claude(?:\.exe)?$', re.I)


def channel(member):
    return 'acp-stdio' if member['kind'] == 'acp' else 'cli'


def interaction(member):
    return {'user_contact': 'primary_agent', 'channel': channel(member), 'ui_fallback': False,
            'cli_source': member.get('cli_source', 'configured')}


def _gui_program(program, *, entry=True, kind=None):
    path = program.replace('\\', '/').casefold()
    base = re.sub(r'\.(exe|cmd|com|bat|ps1)$', '', path.rsplit('/', 1)[-1])
    if base in BLOCKED or (entry and base in WRAPPERS) or path.endswith(('.app', '.lnk', '.url', '.desktop', '.webloc')):
        return True
    # Only the registered CLI bundles are valid adapter entry points.
    if '.app/contents/macos/' in path:
        if kind == 'codex':
            return not path.endswith('/chatgpt.app/contents/resources/codex-cli/codexcli.app/contents/macos/codex')
        return not (kind == 'claude' and '/claude-code/' in path
                    and path.endswith('/claude.app/contents/macos/claude'))
    return False


def requests_ui(tool_call):
    """Reject explicit desktop permissions and launcher commands reported by ACP."""
    if str(tool_call.get('kind', '')).casefold() in (
            'browser', 'open_url', 'open_browser', 'computer_use', 'desktop', 'gui'):
        return True
    raw = tool_call.get('rawInput')
    if not isinstance(raw, dict):
        return False
    command = raw.get('command')
    if isinstance(command, str):
        try:
            command = shlex.split(command, posix=os.name != 'nt')
        except ValueError:
            return True
    return bool(isinstance(command, list) and command and isinstance(command[0], str)
                and _gui_program(command[0].strip('"'), entry=False))


def check(member, program):
    """Return a checked program. Never search for a substitute for a pinned CLI."""
    cmd = member['cmd']
    resolved = shutil.which(program) or program
    real = os.path.realpath(resolved)
    if (any(_gui_program(p, kind=member['kind']) for p in (cmd[0], program, resolved, real))
            or any(re.match(r'^(?:[a-z][a-z0-9+.-]*://|mailto:|file:)', v, re.I)
                   for v in cmd)
            or any(v.split('=', 1)[0].casefold() in INTERACTIVE for v in cmd[1:])):
        raise ValueError('拒绝图形、交互或远程启动命令。'+LEAD_RULE)
    source = member.get('cli_source', 'configured')
    if source == 'configured':
        return resolved
    if source not in ('vscode-claude', 'standalone-agy'):
        raise ValueError('未知 CLI 来源。'+LEAD_RULE)
    if (len(cmd) != 1 or not os.path.isabs(cmd[0]) or program != cmd[0]
            or not os.path.isfile(program) or not os.access(program, os.X_OK)
            or os.path.normcase(os.path.abspath(program)) != os.path.normcase(real)):
        raise ValueError('已指定的 CLI 必须为可执行文件的固定绝对路径，禁止替换或使用链接。'+LEAD_RULE)
    path = real.replace('\\', '/')
    if source == 'vscode-claude':
        matches = member['kind'] == 'claude' and VSCODE.search(path)
    else:
        matches = (member['kind'] == 'agy' and os.path.basename(real).casefold() in ('agy','agy.exe')
                   and '.app/' not in path.casefold())
    if not matches:
        raise ValueError('CLI 与指定来源不符。'+LEAD_RULE)
    return program
