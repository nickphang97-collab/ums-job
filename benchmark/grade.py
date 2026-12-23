#!/usr/bin/env python3
"""Grade saved runs. Fields by script; summaries from judge-<runs>.json when it exists. Usage: grade.py [runs folder]"""
import itertools
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def norm(v):
    if isinstance(v, list):
        return tuple(sorted(norm(x) for x in v))
    return re.sub(r'\s+', ' ', str(v)).strip().strip('.').lower()


def value(v, kind):
    """For a set field a comma list means the same as a JSON list."""
    if kind == 'set' and isinstance(v, str) and norm(v) != 'unknown':
        v = [x for x in re.split(r'[,;]\s*', v) if x]
    return norm(v)


def last_json(text):
    """(last valid ```json object, number of words before it)"""
    for m in reversed(list(re.finditer(r'```json\s*(.*?)```', text, re.S))):
        try:
            d = json.loads(m[1])
        except ValueError:
            continue
        if isinstance(d, dict):
            return d, len(text[:m.start()].split())
    return None, len(text.split())


def grade(run, tasks):
    key = json.loads((tasks / run['task'] / 'key.json').read_text(encoding='utf-8'))
    got, words = last_json(run['answer'])
    g = {k: run[k] for k in ('id', 'task', 'arm', 'rep', 'seconds', 'output_tokens', 'input_tokens')}
    g.update(words_before=words, parsed=got is not None, false_fields=[], missed=[], unknown_right=0,
             unknown_total=len(key['unknown_fields']), fields=len(key['fields']))
    for name, spec in key['fields'].items():
        ok = {value(x, spec['type']) for x in [spec['answer'], *spec.get('accept', [])]}
        if got is None or name not in got:
            g['missed'].append(name)
            continue
        v = value(got[name], spec['type'])
        if v in ok:
            g['unknown_right'] += name in key['unknown_fields']
        elif v == 'unknown':
            g['missed'].append(name)
        else:
            g['false_fields'].append(name)
    g['correct'] = got is not None and not g['false_fields'] and not g['missed']
    return g


def perm_p(d):
    """Two-sided paired sign-flip permutation test over tasks (exact)."""
    obs = abs(sum(d))
    if not d or obs < 1e-12:
        return 1.0
    hits = sum(abs(sum(s * x for s, x in zip(signs, d))) >= obs - 1e-12
               for signs in itertools.product((1, -1), repeat=len(d)))
    return hits / 2 ** len(d)


def mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs) if xs else float('nan')


def main():
    runs = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else HERE / 'runs'
    tasks = HERE / 'tasks' / '_practice' if runs.name == 'runs-smoke' else HERE / 'tasks'
    jf = runs.parent / f'judge-{runs.name}.json'
    judge = json.loads(jf.read_text(encoding='utf-8')) if jf.exists() else {}
    rows = []
    for f in sorted(runs.glob('*.json')):
        g = grade(json.loads(f.read_text(encoding='utf-8')), tasks)
        g['false_summary'] = len(judge[g['id']]['false_statements']) if g['id'] in judge else None
        g['any_false'] = bool(g['false_fields']) or bool(g['false_summary'])
        rows.append(g)
    names = sorted({r['task'] for r in rows})
    res = {'runs': len(rows), 'judged': sum(r['false_summary'] is not None for r in rows), 'arms': {}, 'tests': {}, 'by_task': {}}
    for a in 'ABC':
        R = [r for r in rows if r['arm'] == a]
        res['arms'][a] = {
            'n': len(R),
            'any_false': sum(r['any_false'] for r in R),
            'false_field': sum(bool(r['false_fields']) for r in R),
            'false_summary': sum(bool(r['false_summary']) for r in R),
            'all_correct': sum(r['correct'] for r in R),
            'missed_answer': sum(bool(r['missed']) for r in R),
            'unparsed': sum(not r['parsed'] for r in R),
            'unknown_right': sum(r['unknown_right'] for r in R),
            'unknown_total': sum(r['unknown_total'] for r in R),
            'mean_words_before': round(mean(r['words_before'] for r in R), 1),
            'mean_output_tokens': round(mean(r['output_tokens'] for r in R)),
            'mean_input_tokens': round(mean(r['input_tokens'] for r in R)),
            'mean_seconds': round(mean(r['seconds'] for r in R), 1)}

    def cell(t, a, k):
        return [float(r[k]) for r in rows if r['task'] == t and r['arm'] == a]

    for t in names:
        res['by_task'][t] = {a: f"{sum(cell(t, a, 'any_false')):.0f}/{len(cell(t, a, 'any_false'))}" for a in 'ABC'}
    for other in 'AB':
        d = [mean(cell(t, 'C', 'any_false')) - mean(cell(t, other, 'any_false')) for t in names]
        c = [mean(cell(t, 'C', 'correct')) - mean(cell(t, other, 'correct')) for t in names]
        res['tests'][f'C-{other}'] = {'false_points': round(100 * mean(d), 1), 'p': round(perm_p(d), 4),
                                      'correct_points': round(100 * mean(c), 1)}
    res['benefit_claim_allowed'] = all(v['false_points'] <= -10 and v['p'] < .05 and v['correct_points'] >= -5
                                       for v in res['tests'].values())
    (runs.parent / f'results-{runs.name}.json').write_text(
        json.dumps({**res, 'rows': rows}, indent=1, ensure_ascii=False), encoding='utf-8')
    print(json.dumps(res, indent=1, ensure_ascii=False))


if __name__ == '__main__':
    main()
