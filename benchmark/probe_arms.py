"""Check that each arm's text really reaches the model: ask for the ending of a sentence that only arm B or arm C holds."""
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from run_bench import ask

Q = ('Look at your instructions. Does the exact text "{}" appear in them? If yes, reply only with the words that follow it in the same '
     'sentence. If no, reply only: ABSENT')
PROBES = {'B-text': 'Check a claim against its source', 'C-text': 'A summary is only'}


def go(x):
    arm, name = x
    cwd = Path(os.environ['BENCH_WORK']) / ('w' + uuid.uuid4().hex[:10])
    cwd.mkdir(parents=True)
    return arm, name, json.loads(ask(Q.format(PROBES[name]), cwd, arm).stdout)['result'].strip()


with ThreadPoolExecutor(6) as ex:
    for row in ex.map(go, [(a, n) for a in 'ABC' for n in PROBES]):
        print(*row, sep=' | ')
