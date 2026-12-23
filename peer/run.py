#!/usr/bin/env python3
"""Send one bounded work packet to a vendor's command-line AI client.

One foreground attempt per call, with the full prompt, raw output, answer and a
receipt saved in a new folder. There is no scheduler, no retry and no automatic
merge. A receipt says that an answer arrived, never that the answer is right.
"""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import re

from packet import accept, render, validate

HERE = Path(__file__).resolve().parent
TARGETS = ('codex', 'claude', 'gemini', 'grok')
CALLERS = TARGETS + ('other',)
DEFAULT_ROLES = ('FAST', 'REASONING')
SID_RE = re.compile(r'^[A-Za-z0-9_-]{1,128}$')
DEFAULT_TIMEOUT = 7200


def digest(data):
    return hashlib.sha256(data).hexdigest()


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key: ' + key)
        result[key] = value
    return result


def read_packet(path):
    data = Path(path).read_bytes()
    if len(data) > 64000:
        raise ValueError('packet exceeds 64000 bytes')
    parsed = json.loads(data, object_pairs_hook=unique_pairs,
        parse_constant=lambda value: (_ for _ in ()).throw(ValueError('invalid JSON constant')))
    return validate(parsed), data


def models_path(given=None):
    """--models, then PEER_MODELS, then models.json, then the shipped example."""
    chosen = given or os.environ.get('PEER_MODELS')
    if chosen:
        return Path(chosen)
    local = HERE / 'models.json'
    return local if local.is_file() else HERE / 'models.example.json'


def resolve_model(seat, role, given=None):
    """Turn a role into a model id. A role that is not a key is a literal id."""
    path = models_path(given)
    try:
        table = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_pairs)
    except ValueError as error:
        raise ValueError('invalid models file '+str(path)+': '+str(error))
    if not isinstance(table, dict) or not isinstance(table.get(seat, {}), dict):
        raise ValueError('models file must map each provider to an object of roles')
    roles = table.get(seat, {})
    if role in DEFAULT_ROLES and role not in roles:
        raise ValueError('models file has no '+role+' entry for '+seat)
    model = roles.get(role, role)
    if not isinstance(model, str) or not model.strip():
        raise ValueError('unresolved provider/model')
    return {'seat': seat, 'role': role, 'model': model}


def save(path, value):
    with Path(path).open('x', encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write('\n')


def argv_for(seat, model, prompt_path, timeout=DEFAULT_TIMEOUT, *, mode='text', resume_session=None, effort=None):
    """Return the fixed native-client argv for a caller-neutral foreground run."""
    if mode not in ('text', 'files'):
        raise ValueError('mode must be text or files')
    flags = [] if model == 'inherit' else ['--model', model]
    if seat == 'codex':
        if effort:
            flags += ['-c', f'model_reasoning_effort="{effort}"']
        sandbox = 'workspace-write' if mode == 'files' else 'read-only'
        if resume_session:
            return ['codex', 'exec', '-c', 'sandbox_mode="'+sandbox+'"', 'resume',
                    resume_session, *flags, '--json', '--skip-git-repo-check', '-']
        return ['codex', 'exec', *flags, '--sandbox', sandbox, '--json',
                '--skip-git-repo-check', '-']
    if seat == 'claude':
        if effort:
            flags += ['--effort', effort]
        argv = ['claude', '--print', *flags, '--restricted']
        if mode == 'files':
            argv += ['--tools', 'Read,Write,Edit', '--allowedTools', 'Read,Write,Edit']
        else:
            argv += ['--tools', '']
        argv += ['--disable-slash-commands', '--strict-mcp-config', '--mcp-config',
                 '{"mcpServers":{}}', '--permission-prompts', 'none', '--output-format', 'json']
        if resume_session:
            argv += ['--resume', resume_session]
        return argv
    if seat == 'gemini':
        if effort:
            flags += ['--effort', effort]
        argv = ['agy', *flags, '--mode', 'plan', '--sandbox',
                '--disable-slash-commands', '--print-timeout', str(max(1, timeout-5))+'s', '--output-format',
                'json']
        if resume_session:
            argv += ['--conversation', resume_session]
        return argv + ['--print', prompt_path.read_text(encoding='utf-8')]
    argv = ['grok', *flags, '--prompt-file', str(prompt_path), '--tools', '',
            '--no-subagents', '--disable-web-search', '--output-format', 'json']
    if resume_session:
        argv += ['--resume', resume_session]
    return argv


def _inside(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def workspace_for(args, packet, seat):
    if args.mode == 'text':
        return None
    if seat not in ('codex', 'claude'):
        raise ValueError('files mode is currently supported only by Codex or Claude; use that platform\'s native front end for other file work')
    if not args.workspace:
        raise ValueError('--workspace is required for files mode')
    given = Path(args.workspace)
    if not given.is_absolute() or not given.is_dir():
        raise ValueError('workspace must be an existing absolute directory')
    workspace = given.resolve()
    for name in ('read_scope', 'write_scope'):
        for value in packet[name]:
            resolved_path = Path(value).resolve(strict=False)
            if resolved_path == workspace:
                raise ValueError('scope must name paths below workspace, not the workspace itself')
            if not _inside(resolved_path, workspace):
                raise ValueError(name+' path outside workspace: '+value)
    if not packet['write_scope']:
        raise ValueError('files mode requires a nonempty write_scope')
    return workspace


def resume_details(args, seat, workspace):
    if not args.resume_from:
        return None
    prior_path = Path(args.resume_from)
    if not prior_path.is_absolute() or not prior_path.is_file():
        raise ValueError('resume-from must be an existing absolute receipt.json')
    try:
        prior = json.loads(prior_path.read_text(encoding='utf-8'), object_pairs_hook=unique_pairs)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ValueError('invalid prior receipt: '+str(error))
    if not isinstance(prior, dict):
        raise ValueError('prior receipt must be a JSON object')
    required = ('status', 'selectedprovider', 'mode', 'role_resolution', 'session_id')
    if any(key not in prior for key in required):
        raise ValueError('prior receipt lacks caller-neutral resume metadata')
    if prior['status'] != 'RECEIVED' or prior['selectedprovider'] != seat:
        raise ValueError('prior receipt does not bind this selected provider')
    if prior['mode'] != args.mode:
        raise ValueError('prior receipt mode does not match')
    if not isinstance(prior['role_resolution'], dict) or not prior['role_resolution'].get('model'):
        raise ValueError('prior receipt lacks model resolution')
    session = prior['session_id']
    if not isinstance(session, str) or not SID_RE.fullmatch(session):
        raise ValueError('prior receipt has invalid session_id')
    if args.mode == 'files':
        if (not isinstance(prior.get('workspace'), str) or not Path(prior['workspace']).is_absolute()
                or Path(prior['workspace']).resolve() != workspace):
            raise ValueError('prior receipt workspace does not match')
    return prior


WORKER_LIMIT = 2
PARALLEL_REPEAT_LIMIT = 7


def may_be_running(folder):
    """True until a complete receipt says that no process of this attempt is left."""
    try:
        receipt = json.loads((folder / 'receipt.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):  # not there yet, or only half written
        return True
    return not isinstance(receipt, dict) or receipt.get('status') == 'STOP_UNCONFIRMED'


def running_attempts(out):
    """Count sibling attempts under out's parent that still hold a slot.

    An attempt owns reserved.json before its client starts and launch.json after; a finished one
    owns receipt.json. A receipt with STOP_UNCONFIRMED keeps the slot, because its client may
    still be alive. This counts only attempts in the
    same task directory: the worker limit is per task, and a global count across tasks is not
    knowable from disk.
    """
    count = 0
    for sibling in Path(out).parent.iterdir():
        started = any((sibling / name).is_file() for name in ('reserved.json', 'launch.json'))
        if started and may_be_running(sibling):
            count += 1
    return count


def check_worker_limit(out, parallel_repeat=False):
    limit = PARALLEL_REPEAT_LIMIT if parallel_repeat else WORKER_LIMIT
    running = running_attempts(out)
    if running >= limit:
        raise ValueError('worker limit: %d attempt(s) in this task directory still running (reserved.json or '
                         'launch.json without receipt.json, or a STOP_UNCONFIRMED receipt); limit is %d '
                         '(--parallel-repeat raises it to %d). Wait for a receipt. For a stale attempt, check that '
                         'its process is gone, then move its folder out of the task directory.'
                         % (running, limit, PARALLEL_REPEAT_LIMIT))


@contextmanager
def task_lock(out, stop, deadline):
    """One lock per task directory, so that counting and reserving are one step.

    Waiting for it ends at the deadline, or when stop has caught a signal.
    """
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    with os.fdopen(os.open(Path(out).parent / '.peer.lock', flags, 0o666), 'r+b', buffering=0) as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                why = 'cancelled' if stop.caught else 'timeout' if time.monotonic() >= deadline else None
            if why:
                raise ValueError(why+' while waiting for the task lock .peer.lock; no client was started')
            time.sleep(0.05)
        yield


def reserve(out, parallel_repeat, details, stop, deadline):
    """Create out and take one slot, before any client starts."""
    with task_lock(out, stop, deadline):
        check_worker_limit(out, parallel_repeat)
        out.mkdir()  # Exclusive allocation. Existing run stays intact; no silent resubmission.
        save(out / 'reserved.json', details)


class StopSignals:
    """Turn one SIGTERM or SIGINT into KeyboardInterrupt, but only while armed.

    Outside that window a signal is remembered, so it can neither lose a client that is just
    starting nor cut off the cleanup and the receipt.
    """
    def __init__(self):
        self.caught = False
        self.armed = False
        self.previous = {}

    def __enter__(self):
        if threading.current_thread() is threading.main_thread():
            for number in (signal.SIGTERM, signal.SIGINT):
                self.previous[number] = signal.signal(number, self._on_signal)
        return self

    def __exit__(self, *_details):
        for number, handler in self.previous.items():
            signal.signal(number, handler)

    def _on_signal(self, _number, _frame):
        self.caught = True
        self._raise_if_armed()

    def _raise_if_armed(self):
        if self.caught and self.armed:
            self.armed = False
            raise KeyboardInterrupt

    def arm(self):
        self.armed = True
        self._raise_if_armed()

    def disarm(self):
        self.armed = False


STOP_WAIT = 5  # seconds to wait after SIGTERM, and again after SIGKILL


def group_alive(proc):
    """True while any process of the client's own process group is left."""
    if proc.poll() is None:  # poll also reaps the leader, which would count as alive
        return True
    try:
        os.killpg(proc.pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return True


def stop_owned(proc):
    # This process created this new process group; never inspect or kill other jobs.
    for number in (signal.SIGTERM, signal.SIGKILL):
        if not group_alive(proc):
            return 'EXITED'
        try:
            os.killpg(proc.pid, number)
        except OSError:
            pass
        deadline = time.monotonic() + STOP_WAIT
        while time.monotonic() < deadline:
            if not group_alive(proc):
                return 'EXITED'
            time.sleep(0.02)
    return 'UNCONFIRMED'


def build_prompt(packet, mode='text', seat=None):
    """Return the exact text a client receives. Used by both prepare and run."""
    prompt = render(packet)
    if mode == 'files':
        prompt += ('\nYou may read only the exact Read scope paths and write only the exact Write scope paths. '
                   'Write only your own candidate. Do not delegate, install packages, browse or access external services. ')
        prompt += ('Use native file/shell tools for these named artifacts and the named verifier only. '
                   if seat == 'codex' else 'Use Read, Write and Edit only; command execution is unavailable. ')
        prompt += 'The caller independently verifies the result; report which checks you actually ran.\n'
    else:
        prompt += '\nReturn only the requested answer. Do not call tools, browse, write files or delegate. The caller saves and verifies the candidate.\n'
    return prompt


def run(args):
    packet, original_bytes = read_packet(args.packet)
    # Validate everything that can fail before allocating a run or starting a model.
    caller = getattr(args, 'caller', 'other')
    target = getattr(args, 'to', None)
    requested_role = getattr(args, 'role', None)
    mode = getattr(args, 'mode', 'text')
    workspace_arg = getattr(args, 'workspace', None)
    resume_arg = getattr(args, 'resume_from', None)
    if caller not in CALLERS:
        raise ValueError('unknown caller label')
    if target is not None and target not in TARGETS:
        raise ValueError('unknown target provider')
    if mode not in ('text', 'files'):
        raise ValueError('mode must be text or files')
    if not 1 <= args.timeout <= 7200:
        raise ValueError('timeout must be 1..7200 seconds')
    if target is None:
        raise ValueError('--to is required: name the target seat (codex|claude|gemini|grok); there is no default route')
    seat = target
    # Make the normalized attributes available to the small validation helpers and old callers.
    args.mode, args.workspace, args.resume_from, args.to = mode, workspace_arg, resume_arg, target
    workspace = workspace_for(args, packet, seat)
    prior = resume_details(args, seat, workspace)
    previous = prior['role_resolution'] if prior else {}
    resume = prior['session_id'] if prior else None
    role = requested_role or previous.get('role') or ('FAST' if args.kind == 'simple' else 'REASONING')
    effort = getattr(args, 'effort', None) or previous.get('effort')
    if not isinstance(role, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._:/-]*', role):
        raise ValueError('invalid role or model')
    if effort is not None and (seat == 'grok' or not isinstance(effort, str) or not re.fullmatch('[a-z]+', effort)):
        raise ValueError('unsupported effort for this launch')
    selected = resolve_model(seat, role, getattr(args, 'models', None))
    if prior and previous['model'] != selected['model']:
        raise ValueError('resume requires the same model; use a fresh job to switch models')
    if effort:
        selected['effort'] = effort
    out = Path(args.out)
    if not out.is_absolute() or not out.parent.is_dir() or out.is_symlink():
        raise ValueError('out must be a new absolute directory under an existing task directory')
    out_resolved = out.resolve(strict=False)
    if workspace is not None and (_inside(out_resolved, workspace) or _inside(workspace, out_resolved)):
        raise ValueError('out and workspace must be disjoint so receipts stay outside worker write scope')
    prompt = build_prompt(packet, mode, seat)
    started = time.time()
    deadline = time.monotonic() + args.timeout  # covers the wait for the lock and the client
    receipt = dict(id=packet['id'], provider=seat, selectedprovider=seat,
                   caller_label=caller, kind=args.kind, mode=mode,
                   workspace=str(workspace) if workspace is not None else None,
                   resume_from=str(Path(args.resume_from).resolve()) if args.resume_from else None,
                   role_resolution=selected, packet_sha256=digest(original_bytes),
                   prompt_sha256=digest(prompt.encode()), started=started,
                   timeout_seconds=args.timeout,
                   status='NOT_STARTED', business_verdict='NOT_VERIFIED',
                   execution_mode='bounded text candidate/opinion' if mode == 'text' else 'bounded workspace candidate; native sandbox policy applies',
                   tool_enforcement='Requested CLI flags constrain the native client; scope enforcement beyond that is not claimed')

    def client_argv(prompt_path, seconds_left):
        return argv_for(seat, selected['model'], prompt_path, math.ceil(seconds_left),
                        mode=mode, resume_session=resume, effort=effort)

    with StopSignals() as stop:
        reserve(out, bool(getattr(args, 'parallel_repeat', False)),
                dict(wrapper_pid=os.getpid(), provider=seat, started=started, id=packet['id']),
                stop, deadline)
        code = attempt(stop, out, workspace, original_bytes, prompt, client_argv, resume, receipt, deadline)
    print(json.dumps(dict(status=receipt['status'], receipt=str(out / 'receipt.json'),
                         business_verdict='NOT_VERIFIED'), ensure_ascii=False))
    return code


def attempt(stop, out, workspace, packet_bytes, prompt, client_argv, resume, receipt, deadline):
    """Start the client in the reserved folder, wait, and always leave a receipt."""
    seat, started = receipt['provider'], receipt['started']
    proc = None
    code = 1
    try:
        prompt_path = out / 'prompt.md'
        prompt_path.write_bytes(prompt.encode())
        (out / 'packet.json').write_bytes(packet_bytes)  # the bytes that packet_sha256 covers
        with (out / 'stdout.json').open('x') as stdout, (out / 'stderr.log').open('x') as stderr:
            argv = client_argv(prompt_path, deadline - time.monotonic())
            if stop.caught or time.monotonic() >= deadline:
                receipt['status'] = 'CANCELLED_OR_TIMEOUT'
                raise ValueError('cancelled or timed out before the client was started')
            proc = subprocess.Popen(argv,
                cwd=workspace if workspace is not None else out, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
                encoding='utf-8', errors='strict', start_new_session=True)
            try:
                stop.arm()
                save(out / 'launch.json', dict(pid=proc.pid, owned_process_group=True,
                     provider=seat, started=started, id=receipt['id'], prompt_sha256=receipt['prompt_sha256']))
                proc.communicate(input=prompt if seat in ('claude', 'codex') else '',
                                 timeout=max(0, deadline - time.monotonic()))
                stop.disarm()
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                stop.disarm()
                receipt['status'] = 'CANCELLED_OR_TIMEOUT'
                raise ValueError('stop requested for owned foreground attempt; inspect receipt before any new attempt')
        receipt['exit_code'] = proc.returncode
        if proc.returncode != 0:
            raise ValueError('native process failed')
        receipt['owned_process_state'] = stop_owned(proc)  # the client may leave helpers behind
        if receipt['owned_process_state'] != 'EXITED':
            raise ValueError('the client ended but processes of its group are still running')
        raw_bytes = (out / 'stdout.json').read_bytes()
        receipt['raw_sha256'] = digest(raw_bytes)
        result = accept(seat, raw_bytes.decode('utf-8'))
        if resume and result['session_id'] != resume:
            raise ValueError('native client returned a different session on resume')
        answer = result['answer'].encode()
        (out / 'answer.md').write_bytes(answer)
        receipt.update(status='RECEIVED', session_id=result['session_id'], answer_sha256=digest(answer))
        code = 0
    except (ValueError, OSError, UnicodeError) as error:
        stop.disarm()
        if receipt['status'] != 'CANCELLED_OR_TIMEOUT':
            receipt['status'] = 'FAILED'
        receipt['error'] = str(error)
        if proc is not None:
            if 'owned_process_state' not in receipt:
                receipt['owned_process_state'] = stop_owned(proc)
            if receipt['owned_process_state'] != 'EXITED':
                receipt['status'] = 'STOP_UNCONFIRMED'
            receipt['exit_code'] = proc.returncode
    finally:
        stop.disarm()
        if proc is not None and receipt['status'] == 'NOT_STARTED':
            # A late interruption/internal error must not look safe to resubmit.
            receipt['status'] = 'FAILED'
            receipt['error'] = 'unexpected interruption or internal failure after native launch; inspect raw output before another attempt'
            receipt['owned_process_state'] = stop_owned(proc)
            receipt['exit_code'] = proc.returncode
            if receipt['owned_process_state'] != 'EXITED':
                receipt['status'] = 'STOP_UNCONFIRMED'
        if proc is not None and proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except OSError:
                pass
        receipt['ended'] = time.time()
        receipt['elapsed_seconds'] = receipt['ended'] - started
        save(out / 'receipt.json', receipt)
    return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    prepare = sub.add_parser('prepare', help='validate and print the exact text-mode prompt; sends nothing')
    prepare.add_argument('packet')
    recv = sub.add_parser('accept', help='parse existing native stdout; not business verification')
    recv.add_argument('provider', choices=TARGETS)
    recv.add_argument('raw')
    execute = sub.add_parser('run', help='one bounded foreground subscription-client attempt')
    execute.add_argument('kind', choices=('simple', 'complex', 'review'), help='sets the default --role only: FAST for simple, REASONING otherwise')
    execute.add_argument('packet')
    execute.add_argument('--out', required=True)
    execute.add_argument('--caller', choices=CALLERS, default='other', help='label only; not an authenticated identity')
    execute.add_argument('--to', choices=TARGETS, required=True, help='target seat; required, there is no default route')
    execute.add_argument('--role', '--model-role', '--model', help='one job only: a role from the models file, or a literal model id')
    execute.add_argument('--models', help='models JSON file; default: PEER_MODELS, then models.json, then models.example.json')
    execute.add_argument('--effort', type=str.lower, help='one job only; omit to keep the selected model setting')
    execute.add_argument('--mode', choices=('text', 'files'), default='text')
    execute.add_argument('--workspace')
    execute.add_argument('--resume-from')
    execute.add_argument('--parallel-repeat', action='store_true',
                         help='for repeated planned jobs with separate write_scope folders and read-only shared '
                              'inputs; raises the running-attempt limit in this task directory from %d to %d'
                              % (WORKER_LIMIT, PARALLEL_REPEAT_LIMIT))
    execute.add_argument('--timeout', type=int, default=DEFAULT_TIMEOUT,
                         help='1..7200 seconds; default 7200 (2h); deadline, not target duration or capability proof')
    args = parser.parse_args()
    try:
        if args.command == 'prepare':
            sys.stdout.write(build_prompt(read_packet(args.packet)[0]))
            return 0
        if args.command == 'accept':
            raw = Path(args.raw).read_text(encoding='utf-8')
            print(json.dumps(accept(args.provider, raw), ensure_ascii=False))
            return 0
        if not 1 <= args.timeout <= 7200:
            raise ValueError('timeout must be 1..7200 seconds')
        return run(args)
    except (ValueError, OSError, UnicodeError, subprocess.SubprocessError) as error:
        print(json.dumps({'status': 'FAILED', 'error': str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
