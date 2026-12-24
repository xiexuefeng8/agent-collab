"""Offline release smoke test using the local 0.3.2, 0.4.0 and 0.5.0 ZIPs.

The test creates a disposable installation, fake assistants and isolated history.
It never reads personal configuration or installs into the user's skill directory.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / 'ac_package.py'


def command(*args, env=None):
    process = subprocess.run([sys.executable, '-B', *map(str, args)], capture_output=True,
                             text=True, encoding='utf-8', env=env, timeout=40)
    if process.returncode:
        raise RuntimeError(process.stderr[:1200])
    return json.loads(process.stdout)


def checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def exercise(base):
    settings = base / 'settings'
    settings.mkdir(mode=0o700)
    config = settings / 'config.json'
    target = base / 'installed'
    project = base / 'project'
    project.mkdir()
    issue = uuid.uuid4().hex
    src = project / 'split.py'
    src.write_text('before', encoding='utf-8')
    task = base / 'task.txt'
    task.write_text('Private task body for evaluation upgrade check', encoding='utf-8')
    env = dict(os.environ, AGENT_CAST_CONFIG=str(config), AGENT_CAST_RETRY_COOLDOWN='0',
               PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
    env.pop('AGENT_CAST_ACTIVE', None)
    env.pop('AGENT_COLLAB_DISPATCH', None)
    members = {}
    for name in ('A', 'B'):
        script = base / (name + '.py')
        script.write_text("""import json
from pathlib import Path
member = Path(__file__).stem
version = Path('split.py').read_text()
if version == 'after':
    reply = {'claims': [], 'verifications': [
        {'issue_id': '%s', 'prediction': 'fixed', 'evidence': 'rechecked'}]}
else:
    claim = {'location': 'split.py:1', 'summary': 'boundary overlap', 'severity': 'high'}
    reply = {'claims': [claim] if member == 'B' else []}
print(json.dumps({'result': json.dumps(reply), 'total_cost_usd': 0.03 if member == 'A' else 0.05}))
""" % issue, encoding='utf-8')
        members[name] = {'kind': 'claude', 'cmd': [sys.executable, str(script)]}
    config.write_text(json.dumps(dict(members=members, tested={}, scenes={})), encoding='utf-8')

    def install(version):
        bundle = ROOT / 'dist' / ('agent-collab-' + version + '.zip')
        expected = (bundle.parent/'SHA256SUMS').read_text(encoding='utf-8').splitlines()
        if checksum(bundle)+'  '+bundle.name not in expected:
            raise ValueError('Bundle does not match SHA256SUMS: '+bundle.name)
        command(PACKAGE, 'install', bundle, target)

    def cli(*args):
        return command(target/'agent-collab', *args, '--json', env=env)

    def inventory():
        return {p.relative_to(settings): checksum(p) for p in settings.rglob('*')
                if p.is_file() and p.relative_to(settings).parts[0] != 'evaluation'}

    install('0.3.2')
    cli('run', 'ask', project, 'Legacy question', '--to', 'A')
    install('0.4.0')
    cid = cli('case', 'create', project, '--task-file', task)['case_id']

    def run(names, *args):
        plan = cli('case', 'preview', cid, '--to', names, '--diff', 'none', '--material', src, *args)
        return cli('case', 'run', cid, '--plan', plan['plan_id'], '--expect', plan['plan_digest'])

    def decide(case, **change):
        evidence = dict(source_digest=case['rounds'][-1]['source_digest'], location='split.py:1',
                        method='boundary test', observed=src.read_text(encoding='utf-8'))
        row = dict(issue_id=issue, evidence=[evidence], **change)
        doc = dict(schema='case-decisions/v1', case_id=cid, request_id=uuid.uuid4().hex, changes=[row])
        path = base / 'decision.json'
        path.write_text(json.dumps(doc), encoding='utf-8')
        return cli('case', 'decide', cid, '--file', path, '--if-rev', case['revision'])

    first = run('A,B')
    assert len(first['claims']) == 1
    confirmed = decide(first, claim_ids=list(first['claims']), validity='confirmed',
                       action='fix', severity='high', root_cause='boundary')
    src.write_text('after', encoding='utf-8')
    decide(confirmed, repair='exclusive cutoff')
    install('0.5.0')
    prior = inventory()
    assert not cli('eval', 'build')['index_errors']
    comparison = cli('eval', 'compare', '--baseline', 'A', '--add', 'B', '--paired')
    assert comparison['paired_cases'] == [cid]
    assert comparison['baseline_confirmed'] == 0 and comparison['increment'] == 1
    assert comparison['relative_increment'] is None
    assert comparison['incremental_cost']['cost_per_issue_usd'] == 0.05
    assert cli('eval', 'summary', '--purpose', 'legacy')['total']['planned'] == 1
    assert prior == inventory()

    second = run('A', '--verify', issue)
    verdict = decide(second, verification='verified')
    closed = cli('case', 'close', cid, '--if-rev', verdict['revision'])
    assert closed['status'] == 'closed_verified'
    prior = inventory()
    assert not cli('eval', 'build')['index_errors']
    report = cli('eval', 'summary')
    total = report['total']
    assert total['planned'] == total['delivered'] == 4
    assert total['total_cost_usd'] == 0.14
    assert report['verification_by_member']['A']['agreed_over_labeled_predictions'] == [1, 1]
    assert cli('eval', 'compare', '--baseline', 'A', '--add', 'B')['increment'] == 1
    assert len(cli('eval', 'explain', '--case', cid, '--issue', issue)['rounds']) == 2
    assert task.read_bytes() not in (settings/'evaluation/index.sqlite3').read_bytes()
    assert prior == inventory()
    return dict(versions=['0.3.2', '0.4.0', '0.5.0'], synthetic=True, provider_calls=0,
                unchanged_files=len(prior), planned=total['planned'], delivered=total['delivered'],
                increment=comparison['increment'], simulated_usd=total['total_cost_usd'],
                agreement=report['verification']['agreed_over_labeled_predictions'])


if __name__ == '__main__':
    if not __debug__:
        raise SystemExit('Run without -O to enable assertions')
    with tempfile.TemporaryDirectory(prefix='ac-review-upgrade-') as folder:
        print(json.dumps(exercise(Path(folder).resolve()), indent=2))
