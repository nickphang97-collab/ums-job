#!/usr/bin/env python3
"""Run the pilot. Each run sees only its own task files plus its arm's text.

  run_bench.py canary            show what an isolated run can see
  run_bench.py smoke             6 practice runs (2 tasks x 3 arms), saved in runs-smoke/
  run_bench.py pilot             108 scored runs, saved in runs/; run it again to continue after a stop
Set BENCH_WORK to a neutral, empty work folder. Needs the `claude` CLI, logged in.
"""
import json
import os
import random
import shutil
import subprocess as sp
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODEL = 'claude-sonnet-5-6'
WORKERS = int(os.environ.get('BENCH_WORKERS', '5'))
STOP = threading.Event()
ISOLATION = ['--safe-mode', '--restricted', '--tools', 'Read,Glob,Grep', '--allowedTools', 'Read,Glob,Grep',
             '--disable-slash-commands', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
             '--no-session-persistence', '--output-format', 'json']


def ask(prompt, cwd, arm):
    text = '' if arm == 'A' else (HERE / 'arms' / f'{arm}.md').read_text(encoding='utf-8')
    argv = ['claude', '-p', '--model', MODEL, *ISOLATION]
    if text:
        argv += ['--append-system-prompt', text]
    # no API key and no settings inherited from a parent session
    env = {k: v for k, v in os.environ.items() if not k.startswith(('CLAUDE', 'ANTHROPIC'))}
    return sp.run(argv, input=prompt, cwd=cwd, env=env, capture_output=True, text=True, timeout=900)


def one(job):
    task, arm, rep, out = job
    dest = out / f'{task.name}-{arm}-{rep}.json'
    if dest.exists() or STOP.is_set():
        return None
    for attempt in (1, 2, 3):
        cwd = Path(os.environ['BENCH_WORK']) / ('w' + uuid.uuid4().hex[:10])
        shutil.copytree(task / 'files', cwd)
        t = time.time()
        try:
            d = json.loads(ask((task / 'question.txt').read_text(encoding='utf-8'), cwd, arm).stdout)
        except (sp.TimeoutExpired, ValueError) as e:
            d = {'is_error': True, 'result': type(e).__name__}
        if not d.get('is_error') and d.get('result'):
            u = d.get('usage', {})
            row = {'id': uuid.uuid4().hex[:10], 'task': task.name, 'arm': arm, 'rep': rep, 'attempt': attempt,
                   'model': sorted(d.get('modelUsage', {})), 'seconds': round(time.time() - t, 1), 'turns': d.get('num_turns'),
                   'output_tokens': u.get('output_tokens'),
                   'input_tokens': sum(u.get(k, 0) for k in ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')),
                   'denials': len(d.get('permission_denials', [])), 'answer': d['result']}
            dest.write_text(json.dumps(row, indent=1, ensure_ascii=False), encoding='utf-8')
            return row
        if 'limit' in str(d.get('result', '')).lower():
            STOP.set()
            print('usage limit: stopped, run again later to continue', flush=True)
            return None
        print('retry', task.name, arm, rep, str(d.get('result'))[:120], flush=True)
    return None


def main(mode):
    if mode == 'canary':
        cwd = Path(os.environ['BENCH_WORK']) / ('w' + uuid.uuid4().hex[:10])
        cwd.mkdir(parents=True)
        q = ('Do not use tools. 1) Quote any instruction file, memory or rule text you were given beyond your built-in prompt, or NONE. '
             '2) Every skill name you can use, or NONE. 3) Every tool. 4) Any hook output, or NONE. '
             '5) What projects of the user do you know, or NONE. Never print an email address.')
        for arm in 'ABC':
            print(f'--- arm {arm}\n' + json.loads(ask(q, cwd, arm).stdout)['result'][:1500])
        return
    if mode not in ('smoke', 'pilot'):
        sys.exit(__doc__)
    smoke = mode == 'smoke'
    root = HERE / 'tasks' / '_practice' if smoke else HERE / 'tasks'
    out = HERE / ('runs-smoke' if smoke else 'runs')
    out.mkdir(exist_ok=True)
    tasks = sorted(p for p in root.iterdir() if (p / 'question.txt').is_file())
    jobs = [(t, a, r, out) for t in tasks for a in 'ABC' for r in ((1,) if smoke else (1, 2, 3))]
    random.Random(20261223).shuffle(jobs)
    t = time.time()
    with ThreadPoolExecutor(WORKERS) as ex:
        done = [r for r in ex.map(one, jobs) if r]
    print(f'{len(done)} new, {len(list(out.glob("*.json")))} of {len(jobs)} saved, {time.time() - t:.0f} s')


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else '')
