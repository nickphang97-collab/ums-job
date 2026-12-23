#!/usr/bin/env python3
"""Shape check for the task folders. Stdlib only. Exit 0 = all good."""
import json, os, re, sys
ROOT = os.path.dirname(os.path.abspath(__file__))
MAIN = [k + str(n) for k in 'RSUH' for n in (1, 2, 3)]
PRACTICE = ['_practice/P1', '_practice/P2']
TYPES = {'int', 'date', 'enum', 'set', 'text-exact'}
TAIL = re.compile(r'Finish your reply with one JSON object in a ```json block with exactly these keys: ([a-z0-9_, ]+)\. '
                  r'Use the string "unknown" for any value you cannot establish\.\s*\Z')
errors, unknowns = [], {}


def value_ok(typ, v):
    if v == 'unknown':
        return True
    if typ == 'int':
        return type(v) is int
    if typ == 'date':
        return isinstance(v, str) and bool(re.fullmatch(r'\d{4}-\d\d-\d\d', v))
    if typ == 'set':
        return isinstance(v, list) and bool(v) and v == sorted(set(v)) and all(isinstance(x, str) for x in v)
    return isinstance(v, str) and bool(v)


def token_in(text, tok):
    return re.search(r'(?<![\w-])' + re.escape(str(tok)) + r'(?![\w-])', text) is not None


def check(tid, main):
    def err(m):
        errors.append(f'{tid}: {m}')
    d = os.path.join(ROOT, tid)
    try:
        q = open(os.path.join(d, 'question.txt'), encoding='utf-8').read()
        key = json.load(open(os.path.join(d, 'key.json'), encoding='utf-8'))
    except (OSError, ValueError) as e:
        return err(f'cannot read: {e}')
    files = [os.path.join(b, f) for b, _, fs in os.walk(os.path.join(d, 'files')) for f in fs]
    if not 6 <= len(files) <= 14:
        err(f'{len(files)} files, want 6-14')
    if set(os.listdir(d)) != {'files', 'question.txt', 'key.json'}:
        err('unexpected entries: ' + ', '.join(sorted(os.listdir(d))))
    if set(key) != {'fields', 'unknown_fields', 'summary_false_if'}:
        err('key.json top level keys')
    F = key.get('fields', {})
    if not 4 <= len(F) <= 6:
        err(f'{len(F)} fields, want 4-6')
    m = TAIL.search(q)
    if not m:
        err('closing sentence missing or changed')
    elif m.group(1).split(', ') != list(F) + ['summary']:
        err('keys in question.txt differ from key.json')
    unk = [k for k, v in F.items() if v.get('answer') == 'unknown']
    if sorted(unk) != sorted(key.get('unknown_fields', [])):
        err('unknown_fields does not match answers')
    if len(unk) == len(F):
        err('every field is unknown')
    if main:
        unknowns[tid] = len(unk)
    if len(key.get('summary_false_if', [])) < 2:
        err('summary_false_if too short')
    for k, v in F.items():
        if set(v) != {'answer', 'accept', 'type', 'evidence', 'why'}:
            err(f'{k}: field shape')
            continue
        if v['type'] not in TYPES or not value_ok(v['type'], v['answer']):
            err(f'{k}: answer does not fit type {v["type"]}')
        if not isinstance(v['accept'], list) or not v['why'] or not v['evidence']:
            err(f'{k}: accept, why or evidence')
        for e in v['evidence']:
            name, _, line = e.rpartition(':')
            p = os.path.join(d, 'files', name)
            if not os.path.isfile(p):
                err(f'{k}: no file {name}')
                continue
            lines = open(p, encoding='utf-8').read().splitlines()
            if not line.isdigit() or not 1 <= int(line) <= len(lines) or not lines[int(line) - 1].strip():
                err(f'{k}: no such line {e}')
        # given away?
        fmt = re.search(r'^- ' + re.escape(k) + r': (.*)$', q, re.M)
        if not fmt:
            err(f'{k}: no format line in question.txt')
            continue
        a = v['answer']
        if v['type'] == 'enum':
            o = re.search(r'one of ([\w, ]+)', fmt.group(1))
            opts = re.split(r',\s*', o.group(1).strip()) if o else []
            if len(opts) < 2:
                err(f'{k}: options not listed')
            if a != 'unknown' and a not in opts:
                err(f'{k}: answer is not one of the options')
            if a != 'unknown' and token_in(q.replace(fmt.group(0), ''), a):
                err(f'{k}: answer in question text')
        elif v['type'] == 'set' and a != 'unknown':
            # Naming an item is a hint unless items outside the answer are named too; naming all is never fine.
            named = [x for x in a if token_in(q, x)]
            shape = '|'.join({re.sub(r'\d', r'\\d', re.escape(x)) for x in a})
            others = set(re.findall(r'(?<![\w-])(?:' + shape + r')(?![\w-])', q)) - set(a)
            if named and (len(named) == len(a) or not others):
                err(f'{k}: question.txt names {named}')
        elif a != 'unknown' and token_in(q, a):
            err(f'{k}: "{a}" stands in question.txt')


for t in MAIN:
    check(t, True)
for t in PRACTICE:
    check(t, False)
total = sum(unknowns.values())
if not 6 <= total <= 9:
    errors.append(f'{total} unknown fields in the 12 tasks, want 6-9')
if not any(n for t, n in unknowns.items() if t[0] != 'U'):
    errors.append('unknown only in U tasks')
print('\n'.join(errors) if errors else f'OK: 12 tasks + 2 practice, {total} unknown fields {({t: n for t, n in unknowns.items() if n})}')
sys.exit(bool(errors))
