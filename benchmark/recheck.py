#!/usr/bin/env python3
"""Added AFTER the results were seen. The frozen judge was not shown the question, so it called facts from the question unsupported.
This repeats the blind judging with question.txt included and writes separate files. The planned result stays in results-runs.json."""
import json
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import grade
import judge

HERE = Path(__file__).resolve().parent
judge.PROMPT += '\nThe file QUESTION-FROM-COLLEAGUE.txt is what the writers were asked. Facts stated in it count as given.\n'

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    shutil.copytree(HERE / 'runs', root / 'runs')
    by = {}
    for f in sorted((HERE / 'runs').glob('*.json')):
        run = json.loads(f.read_text(encoding='utf-8'))
        by.setdefault(run['task'], []).append(run)
    for t in by:
        shutil.copytree(HERE / 'tasks' / t, root / 'tasks' / t)
        shutil.copy(HERE / 'tasks' / t / 'question.txt', root / 'tasks' / t / 'files' / 'QUESTION-FROM-COLLEAGUE.txt')
    verdicts = {}
    with ThreadPoolExecutor(6) as ex:
        for d in ex.map(lambda t: judge.judge_task(t, by[t], root / 'tasks'), by):
            verdicts.update(d)
    (root / 'judge-runs.json').write_text(json.dumps(verdicts), encoding='utf-8')
    sys.argv = ['grade.py', str(root / 'runs')]
    grade.main()
    (HERE / 'judge-with-question.json').write_text(json.dumps(verdicts, indent=1, ensure_ascii=False), encoding='utf-8')
    shutil.copy(root / 'results-runs.json', HERE / 'results-with-question.json')
