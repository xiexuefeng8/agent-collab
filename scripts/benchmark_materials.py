#!/usr/bin/env python3
"""Reproducible synthetic local benchmark; no assistant or network calls.

Before reproduces the old stat-only scan and per-untracked-file Git strategy.
After additionally computes content hashes and emits a declared material manifest.
Peak memory is tracemalloc's Python allocation peak; subprocess RSS is excluded.
Fixtures are created outside the timed regions in a private temporary directory.
"""
import argparse
import gc
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ac_materials import build_materials, snapshot  # noqa: E402


def old_snapshot(folder):
    entries = {}
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in ('.git', 'node_modules', '__pycache__', '.venv', 'venv', '.pytest_cache')]
        for name in files:
            if name == '.DS_Store':
                continue
            full = os.path.join(root, name)
            st = os.stat(full)
            entries[os.path.relpath(full, folder)] = ('', (st.st_size, st.st_mtime_ns))
    return '', entries


def git(folder, args, check=True):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    return subprocess.run(['git', '-C', str(folder)] + args, capture_output=True, env=env, check=check)


def old_materials(folder):
    tracked = git(folder, ['diff', 'HEAD']).stdout
    names = git(folder, ['ls-files', '--others', '--exclude-standard', '-z']).stdout.split(b'\0')
    chunks = [tracked]
    for name in names:
        if name:
            chunks.append(git(folder, ['diff', '--no-index', '--', os.devnull, os.fsdecode(name)], check=False).stdout)
    return b'\n'.join(chunks)


def measure(function, repeats):
    seconds, peaks = [], []
    for _ in range(repeats):
        gc.collect()
        tracemalloc.start()
        started = time.perf_counter()
        result = function()
        seconds.append(time.perf_counter() - started)
        peaks.append(tracemalloc.get_traced_memory()[1])
        tracemalloc.stop()
        del result
    return {'median_seconds': statistics.median(seconds), 'peak_python_bytes': max(peaks),
            'seconds': seconds, 'python_peak_bytes_per_run': peaks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--files', type=int, default=5000)
    parser.add_argument('--untracked', type=int, default=50)
    parser.add_argument('--repeats', type=int, default=3)
    args = parser.parse_args()
    if min(args.files, args.untracked, args.repeats) < 1:
        parser.error('counts and repeats must be positive')
    with tempfile.TemporaryDirectory(prefix='ac-materials-benchmark-') as temporary:
        root = Path(temporary)
        plain, repo = root / 'plain', root / 'repo'
        plain.mkdir()
        repo.mkdir()
        for index in range(args.files):
            (plain / ('file-%06d.txt' % index)).write_text('fixture %06d\n' % index)
        git(repo, ['init', '-q'])
        git(repo, ['config', 'user.name', 'Benchmark'])
        git(repo, ['config', 'user.email', 'benchmark@example.invalid'])
        (repo / 'base').write_text('base\n')
        git(repo, ['add', '.'])
        git(repo, ['commit', '-qm', 'fixture'])
        for index in range(args.untracked):
            (repo / ('new-%06d.py' % index)).write_text("print('fixture %06d')\n" % index)
        report = {'python': platform.python_version(), 'platform': platform.platform(),
                  'git': git(repo, ['--version']).stdout.decode().strip(), 'repeats': args.repeats,
                  'memory_metric': 'peak traced Python allocations; excludes Git subprocess RSS',
                  'comparison_note': 'after adds content hashing, bounded scans and explicit manifests; synthetic fixture only',
                  'scenarios': {}}
        report['scenarios']['non_git_snapshot'] = {
            'file_count': args.files,
            'before': measure(lambda: old_snapshot(str(plain)), args.repeats),
            'after': measure(lambda: snapshot(str(plain), max_files=args.files + 1), args.repeats)}
        report['scenarios']['untracked_materials'] = {
            'file_count': args.untracked,
            'before': measure(lambda: old_materials(repo), args.repeats),
            'after': measure(lambda: build_materials(str(repo), 'Review synthetic files', max_files=args.untracked + 1), args.repeats)}
        print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
