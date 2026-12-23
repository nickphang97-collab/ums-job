#!/usr/bin/env python3
"""Job runner for work that is shared between scripts, AI agents and people.

One JSON job file holds everything a new worker needs: the plan (per stage: a
command or a brief, dependencies, inputs, outputs and the acceptance rule),
every attempt with its owner and lease, the hashes of accepted files, and the
open human decisions. Only this program writes the job file.

A worker never marks its own stage done. It claims the stage, writes the
declared outputs and submits; this program then runs the stored acceptance
command and records the result.

A stage that passed is trusted only while its files stay the same. If a
declared input or output changes later, the stage becomes STALE, and so does
every stage that depends on it.

Exit codes: 0 ok or all done; 1 not finished, or a check failed;
2 all stages verified but a human decision is open; 3 refused or bad usage.

A job file runs shell commands. Run only job files you trust.
"""
import argparse
import fcntl
import hashlib
import json
import math
import os
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

EXIT_OK = 0
EXIT_NOT_DONE = 1
EXIT_NEEDS_HUMAN = 2
EXIT_REFUSED = 3

KINDS = ("tool", "worker")
ALWAYS_TRUE = ("true", ":", "exit", "exit 0", "/bin/true", "/usr/bin/true")
PACKET_ATTEMPT_KEYS = ("id", "owner", "exit", "seconds", "accept", "lost")
PACKET_RULES = (
    "Write only the declared outputs. You cannot mark the stage done: "
    "run `ums_job.py submit` and the runner checks it."
)


class JobError(Exception):
    """A refusal or a bad request. Shown to the user as one line."""


# ---------- files and hashes ----------

def hash_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest


def root_of(job):
    return Path(job["root"]).resolve()


def inside(root, path):
    """Return the real path. Refuse one that is outside root."""
    try:
        real = path.resolve()
    except (OSError, RuntimeError) as error:  # for example a symlink loop
        raise JobError(f"cannot resolve {path}: {error}")
    if real != root and root not in real.parents:
        raise JobError(f"path leaves the root folder: {path}")
    return real


def walk(root, path, name="", seen=None):
    """Yield (name, type, real path) for a path and everything below it.

    A symlink yields its target name first, then what it points to. A folder
    that is reached twice is listed once, so links in a circle end.
    """
    seen = set() if seen is None else seen
    real = inside(root, path)
    if path.is_symlink():
        yield name, f"link:{os.readlink(path)}", real
    # Ask about path, not real: resolve() also accepts missing/../name.
    if path.is_dir():
        yield name, "dir", real
        if real not in seen:
            seen.add(real)
            for item in sorted(real.iterdir()):
                yield from walk(root, item, f"{name}/{item.name}", seen)
    elif path.is_file():
        yield name, "file", real
    else:
        yield name, "other" if path.exists() else "missing", real


def permissions(path):
    return path.stat().st_mode & 0o777


def fingerprint(root, path):
    """Return a short hash of a file or a folder, or None if it is missing.

    The permission bits count too: an output may have to be executable.
    """
    real = inside(root, path)
    if not (path.is_file() or path.is_dir()):
        return None
    if path.is_file() and not path.is_symlink():
        return f"{hash_file(real).hexdigest()[:16]}:{permissions(real):o}"
    digest = hashlib.sha256()
    for name, kind, item in walk(root, path):
        content = hash_file(item).hexdigest() if kind == "file" else ""
        mode = permissions(item) if kind in ("file", "dir") else None
        digest.update(json.dumps([name, kind, content, mode]).encode())
    return "tree:" + digest.hexdigest()[:16]


def fingerprints(job, stage, key):
    root = root_of(job)
    return {name: fingerprint(root, root / name) for name in stage.get(key, [])}


def work_dir(job, stage):
    root = root_of(job)
    folder = root / stage.get("cwd", ".")
    real = inside(root, folder)
    if folder.is_symlink() or any(
        parent.is_symlink()
        for parent in folder.parents
        if parent != root and root in parent.parents
    ):
        raise JobError(f"cwd must not be a symlink: {folder}")
    if not folder.is_dir():
        raise JobError(f"cwd is not a folder: {folder}")
    return real


def check_paths(job, stage, job_path):
    """Refuse paths that leave root, or that contain the job file itself."""
    root = root_of(job)
    cwd = root / stage.get("cwd", ".")
    inside(root, cwd)
    inside(root, root / stage.get("brief", "."))
    for rule in stage.get("decision_if", []):
        inside(root, cwd / rule["file"])
    for name in stage.get("inputs", []) + stage.get("outputs", []):
        for _, _, real in walk(root, root / name):
            if real in (job_path, job_path.parent):
                raise JobError(
                    f"stage {stage['id']}: the job file must be outside the "
                    f"declared path {name}"
                )


# ---------- reading and writing the job file ----------

def unique_keys(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        names = [key for key, _ in pairs]
        twice = next(key for key in names if names.count(key) > 1)
        raise ValueError(f"duplicate key: {twice}")
    return data


def load_json(path):
    try:
        data = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys
        )
    except FileNotFoundError:
        raise JobError(f"file not found: {path}")
    except ValueError as error:
        raise JobError(f"not valid JSON: {path} ({error})")
    if not isinstance(data, dict):
        raise JobError(f"expected a JSON object: {path}")
    return data


def load_job(path):
    job = load_json(path)
    if any(key not in job for key in ("rev", "plan", "stages", "decisions")):
        raise JobError(f"not a job file (use init to make one): {path}")
    return job


def to_text(job):
    return json.dumps(job, indent=1, ensure_ascii=False) + "\n"


def open_lock(path):
    """Open a lock file. Never empties a file or follows a symlink."""
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    return os.fdopen(os.open(path, flags, 0o666), "r+b", buffering=0)


def save_job(path, job):
    """Replace the job file in one step and keep its permissions."""
    descriptor, temporary = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            os.fchmod(descriptor, stat.S_IMODE(path.stat().st_mode))
            handle.write(to_text(job))
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


@contextmanager
def locked(path):
    """Yield the job under an exclusive lock; save it if the body succeeds."""
    load_job(path)  # a wrong path must not leave a lock file behind
    with open_lock(f"{path}.lock") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        job = load_job(path)
        before = to_text(job)
        yield job
        if to_text(job) == before:
            return
        job["rev"] += 1
        save_job(path, job)


@contextmanager
def only_one_run(path):
    """Hold a second lock for a whole `run`. The OS drops it if we crash."""
    load_job(path)
    with open_lock(f"{path}.run.lock") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise JobError("another `run` is already working on this job")
        yield


# ---------- checking a template ----------

def is_text(value):
    """True for a usable text. A NUL cannot be part of a command or a path."""
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def is_always_true(command):
    return " ".join(command.split()).rstrip("; ") in ALWAYS_TRUE


def check_stage(stage, earlier):
    """Raise JobError if one stage of a template is not usable."""
    if not isinstance(stage, dict) or not is_text(stage.get("id")):
        raise JobError("every stage needs a non-empty text id")
    name = f"stage {stage['id']}"
    if stage["id"] in earlier:
        raise JobError(f"{name}: duplicate id")
    if stage.get("kind") not in KINDS:
        raise JobError(f"{name}: kind must be tool or worker")
    if stage["kind"] == "tool" and not is_text(stage.get("cmd")):
        raise JobError(f"{name}: a tool stage needs a cmd")
    for key in ("deps", "inputs", "outputs"):
        value = stage.get(key, [])
        if not isinstance(value, list) or not all(is_text(x) for x in value):
            raise JobError(f"{name}: {key} must be a list of names")
    for key in ("cwd", "brief"):
        if key in stage and not is_text(stage[key]):
            raise JobError(f"{name}: {key} must be a path")
    if not isinstance(stage.get("exit_ok_if_accepted", False), bool):
        raise JobError(f"{name}: exit_ok_if_accepted must be true or false")
    for dep in stage.get("deps", []):
        if dep not in earlier:
            raise JobError(f"{name}: dep {dep} is not an earlier stage")
    if not is_text(stage.get("accept")):
        raise JobError(f"{name}: an acceptance command is required")
    if is_always_true(stage["accept"]):
        raise JobError(f"{name}: the acceptance command always passes")
    rules = stage.get("decision_if", [])
    if not isinstance(rules, list):
        raise JobError(f"{name}: decision_if must be a list")
    for rule in rules:
        if not isinstance(rule, dict) or not all(
            is_text(rule.get(key)) for key in ("file", "grep", "question")
        ):
            raise JobError(f"{name}: decision_if needs file, grep, question")


def check_template(template):
    if not is_text(template.get("job")):
        raise JobError("the template needs a job name")
    if not is_text(template.get("root", ".")):
        raise JobError("root must be a path")
    plan = template.get("plan")
    if not isinstance(plan, list) or not plan:
        raise JobError("the template needs a plan with at least one stage")
    earlier = set()
    for stage in plan:
        check_stage(stage, earlier)
        earlier.add(stage["id"])


# ---------- job state ----------

def find_stage(job, stage_id):
    for stage in job["plan"]:
        if stage["id"] == stage_id:
            return stage
    raise JobError(f"unknown stage: {stage_id}")


def next_stage(job):
    """Return the first stage that is not VERIFIED, or None."""
    for stage in job["plan"]:
        if job["stages"][stage["id"]]["status"] != "VERIFIED":
            return stage
    return None


def files_changed(job, stage):
    accepted = job["stages"][stage["id"]]["accepted"]
    try:
        return any(
            accepted[key] != fingerprints(job, stage, key)
            for key in ("inputs", "outputs")
        )
    except (JobError, OSError):
        return True  # a path that cannot be checked cannot be trusted


def refresh(job):
    """Mark as STALE each VERIFIED stage that can no longer be trusted."""
    untrusted = set()
    for stage in job["plan"]:
        state = job["stages"][stage["id"]]
        if state["status"] == "VERIFIED":
            broken_dep = any(x in untrusted for x in stage.get("deps", []))
            if broken_dep or files_changed(job, stage):
                state["status"] = "STALE"
        if state["status"] != "VERIFIED":
            untrusted.add(stage["id"])


def open_attempts(state):
    return [x for x in state["attempts"] if "end" not in x]


def close_lost_attempts(state):
    """End every unfinished attempt; a later submit for it is refused."""
    for attempt in open_attempts(state):
        attempt["lost"] = True
        attempt["end"] = time.time()


def accepted_deps(job, stage):
    """Map each dep to its accepted attempt, or to None if it is not VERIFIED."""
    found = {}
    for dep in stage.get("deps", []):
        state = job["stages"][dep]
        verified = state["status"] == "VERIFIED"
        found[dep] = state["accepted"]["attempt"] if verified else None
    return found


def new_attempt(job, stage, owner, job_path):
    """Start an attempt and record exactly what it builds on."""
    check_paths(job, stage, job_path)
    inputs = fingerprints(job, stage, "inputs")
    missing = [name for name, value in inputs.items() if value is None]
    if missing:
        raise JobError(f"{stage['id']}: missing inputs: " + ", ".join(missing))
    attempt = {
        "id": uuid.uuid4().hex[:8],
        "owner": owner,
        "start": time.time(),
        "inputs": inputs,
        "deps": accepted_deps(job, stage),
    }
    job["stages"][stage["id"]]["attempts"].append(attempt)
    return attempt


def changed_since_start(job, stage, attempt):
    """Name the inputs and deps that are not what the attempt started with."""
    refresh(job)
    now = {
        "inputs": fingerprints(job, stage, "inputs"),
        "deps": accepted_deps(job, stage),
    }
    return [
        name
        for key in ("inputs", "deps")
        for name, value in attempt[key].items()
        if now[key][name] != value
    ]


def acceptance(job, stage, attempt, job_path):
    """Check the work of an attempt, return (passed, message)."""
    try:
        return check_work(job, stage, attempt, job_path)
    except (JobError, OSError) as error:
        return False, str(error)


def check_work(job, stage, attempt, job_path):
    """Check that nothing moved, run the stored command, check again.

    The first check matters: a changed input may be the checker itself, and it
    could put the original back while it runs.
    """
    check_paths(job, stage, job_path)
    changed = changed_since_start(job, stage, attempt)
    if changed:
        return False, "changed since the attempt started: " + ", ".join(changed)
    outputs = fingerprints(job, stage, "outputs")
    attempt["outputs"] = outputs
    missing = [name for name, value in outputs.items() if value is None]
    if missing:
        return False, "missing outputs: " + ", ".join(missing)
    result = subprocess.run(
        stage["accept"],
        shell=True,
        cwd=work_dir(job, stage),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
    )
    if result.returncode != 0:
        tail = (result.stdout + result.stderr)[-500:]
        return False, tail or f"acceptance exit code {result.returncode}"
    if fingerprints(job, stage, "outputs") != outputs:
        return False, "outputs changed while the acceptance command ran"
    changed = changed_since_start(job, stage, attempt)
    if changed:
        return False, "changed since the attempt started: " + ", ".join(changed)
    return True, (result.stdout + result.stderr)[-500:]


def add_decision(job, stage_id, question, evidence):
    job["decisions"].append({
        "id": f"D{len(job['decisions']) + 1}",
        "stage": stage_id,
        "question": question,
        "evidence": evidence,
        "status": "open",
        "opened": time.time(),
    })


def open_decisions(job):
    return [x for x in job["decisions"] if x["status"] == "open"]


def raise_decisions(job, stage):
    """Open the template's human questions; a retry never repeats one."""
    asked = {(x["stage"], x["question"]) for x in job["decisions"]}
    for rule in stage.get("decision_if", []):
        path = inside(root_of(job), work_dir(job, stage) / rule["file"])
        if (stage["id"], rule["question"]) in asked or not path.is_file():
            continue
        if rule["grep"] in path.read_text(encoding="utf-8", errors="ignore"):
            add_decision(job, stage["id"], rule["question"], rule["file"])


def finish(job, stage, attempt, passed, message):
    """Record the end of an attempt; return whether the stage is VERIFIED."""
    try:
        raise_decisions(job, stage)
    except (JobError, OSError) as error:
        passed, message = False, f"{message}\n{error}".strip()
    state = job["stages"][stage["id"]]
    attempt["accept"] = {"pass": passed, "tail": message}
    attempt["end"] = time.time()
    attempt["seconds"] = round(attempt["end"] - attempt["start"], 1)
    state["status"] = "VERIFIED" if passed else "FAILED"
    if passed:
        state["accepted"] = {
            "inputs": attempt["inputs"],
            "outputs": attempt["outputs"],
            "attempt": attempt["id"],
        }
    return passed


# ---------- commands ----------

def cmd_init(args):
    """Create JOB from TEMPLATE. Never overwrites a job."""
    source = Path(args.template).resolve()
    target = Path(args.job)
    if target.exists():
        raise JobError("job exists: refusing to overwrite its history")
    job = load_json(source)
    check_template(job)
    # A relative root is relative to the template, not to the caller.
    root = (source.parent / job.get("root", ".")).resolve()
    if not root.is_dir():
        raise JobError(f"root is not a folder: {root}")
    job.update(
        root=str(root),
        rev=0,
        created=time.time(),
        template=str(source),
        template_sha=hash_file(source).hexdigest()[:16],
        decisions=[],
        stages={x["id"]: {"status": "TODO", "attempts": []} for x in job["plan"]},
    )
    for stage in job["plan"]:
        check_paths(job, stage, target)
    with open(target, "x", encoding="utf-8") as handle:
        handle.write(to_text(job))
    print("init", target)
    return EXIT_OK


def cmd_status(args):
    """Print one line per stage and each open decision."""
    with locked(args.job) as job:
        refresh(job)
    for stage in job["plan"]:
        state = job["stages"][stage["id"]]
        last = state["attempts"][-1] if state["attempts"] else {}
        line = (
            f"{stage['id']:14} {state['status']:9} {stage['kind']:6} "
            f"tries={len(state['attempts'])} "
            f"{last.get('owner', '')} {last.get('seconds', '')}"
        )
        print(line.rstrip())
    waiting = open_decisions(job)
    for item in waiting:
        print(
            f"DECISION {item['id']} [{item['stage']}] {item['question']} "
            f"(evidence {item['evidence']})"
        )
    if next_stage(job):
        return EXIT_NOT_DONE
    return EXIT_NEEDS_HUMAN if waiting else EXIT_OK


def cmd_packet(args):
    """Print the work order for one stage. Changes nothing."""
    job = load_job(args.job)
    refresh(job)
    stage = find_stage(job, args.stage) if args.stage else next_stage(job)
    if stage is None:
        print(json.dumps({"next": None}))
        return EXIT_OK
    state = job["stages"][stage["id"]]
    packet = {
        "job": job["job"],
        "stage": stage,
        "status": state["status"],
        "root": job["root"],
        "deps": {x: job["stages"][x]["status"] for x in stage.get("deps", [])},
        "inputs_now": fingerprints(job, stage, "inputs"),
        "open_decisions": open_decisions(job),
        "previous_attempts": [
            {key: x[key] for key in PACKET_ATTEMPT_KEYS if key in x}
            for x in state["attempts"]
            if "end" in x  # an active attempt id belongs to its owner
        ],
        "rules": PACKET_RULES,
    }
    if stage.get("brief"):
        root = root_of(job)
        brief = inside(root, root / stage["brief"])
        packet["brief_text"] = brief.read_text(encoding="utf-8")
    print(json.dumps(packet, indent=1, ensure_ascii=False))
    return EXIT_OK


def verified_stages(path):
    with locked(path) as job:
        refresh(job)
    return {x for x, state in job["stages"].items() if state["status"] == "VERIFIED"}


def start_tool_stage(path, already_done):
    """Record a new attempt for the next stage if it is a tool stage."""
    with locked(path) as job:
        refresh(job)
        stage = next_stage(job)
        if stage is None or stage["kind"] != "tool":
            return job, stage, None
        if stage["id"] in already_done:
            raise JobError(
                f"stage {stage['id']} was verified and is stale again: something "
                "changed its inputs or outputs during this run"
            )
        work_dir(job, stage)  # refuse a bad cwd before the attempt starts
        state = job["stages"][stage["id"]]
        close_lost_attempts(state)  # we hold the run lock, so it crashed
        attempt = new_attempt(job, stage, "runner", path)
        state["status"] = "RUNNING"
    return job, stage, attempt["id"]


def finish_tool_stage(path, stage, attempt_id, exit_code):
    with locked(path) as job:
        attempts = job["stages"][stage["id"]]["attempts"]
        attempt = next(x for x in attempts if x["id"] == attempt_id)
        attempt["exit"] = exit_code
        if exit_code == 0 or stage.get("exit_ok_if_accepted"):
            passed, message = acceptance(job, stage, attempt, path)
        else:
            passed, message = False, f"command exit code {exit_code}"
        passed = finish(job, stage, attempt, passed, message)
    status = "VERIFIED" if passed else "FAILED"
    print(
        f"   {stage['id']} -> {status} "
        f"({attempt['seconds']} s, exit {exit_code})",
        flush=True,
    )
    if not passed:
        print(f"   {attempt['accept']['tail'].strip()}", flush=True)
    return passed


def cmd_run(args):
    """Run tool stages in order until a worker stage, a failure or the end."""
    with only_one_run(args.job):
        already_done = verified_stages(args.job)
        while True:
            job, stage, attempt_id = start_tool_stage(args.job, already_done)
            if attempt_id is None:
                break
            print(f"== {stage['id']}: {stage['cmd']}", flush=True)
            result = subprocess.run(
                stage["cmd"], shell=True, cwd=work_dir(job, stage)
            )
            already_done.add(stage["id"])
            if not finish_tool_stage(
                args.job, stage, attempt_id, result.returncode
            ):
                return EXIT_NOT_DONE
    if stage is None:
        print("stopped at end")
    else:
        print(f"stopped at {stage['id']} (worker stage: packet, claim, submit)")
    return EXIT_OK


def cmd_claim(args):
    """Give one owner a stage for a limited time and print the attempt id."""
    seconds = args.lease_min * 60
    if not math.isfinite(seconds) or seconds <= 0:
        raise JobError("lease minutes must be a finite number above 0")
    if not is_text(args.owner):
        raise JobError("an owner name is required")
    with locked(args.job) as job:
        refresh(job)
        stage = find_stage(job, args.stage)
        state = job["stages"][stage["id"]]
        if stage["kind"] == "tool":
            raise JobError(f"{stage['id']} is a tool stage: use run")
        if state["status"] == "VERIFIED":
            raise JobError(f"{stage['id']} is already verified")
        waiting = [
            x for x in stage.get("deps", [])
            if job["stages"][x]["status"] != "VERIFIED"
        ]
        if waiting:
            raise JobError("deps not verified: " + ", ".join(waiting))
        now = time.time()
        for attempt in open_attempts(state):
            left = attempt["lease_until"] - now
            if left > 0 and attempt["owner"] != args.owner:
                raise JobError(
                    f"held by {attempt['owner']} for another {left:.0f} s"
                )
        close_lost_attempts(state)
        attempt = new_attempt(job, stage, args.owner, args.job)
        attempt["lease_until"] = now + seconds
        state["status"] = "CLAIMED"
    print(attempt["id"])
    return EXIT_OK


def cmd_submit(args):
    """Check a claimed stage. Late, replaced or foreign attempts are refused."""
    arrived = time.time()  # waiting for the lock must not cost the lease
    with locked(args.job) as job:
        stage = find_stage(job, args.stage)
        state = job["stages"][stage["id"]]
        attempt = next(
            (x for x in state["attempts"] if x["id"] == args.attempt), None
        )
        if attempt is None:
            raise JobError(f"unknown attempt for {stage['id']}: {args.attempt}")
        if "end" in attempt or "lease_until" not in attempt:
            raise JobError(
                "refused: not the active attempt (lost, finished or replaced)"
            )
        if attempt["lease_until"] <= arrived:
            raise JobError("refused: the lease has expired; claim again")
        passed, message = acceptance(job, stage, attempt, args.job)
        passed = finish(job, stage, attempt, passed, message)
    print(json.dumps(
        {
            "stage": stage["id"],
            "status": state["status"],
            "accept": attempt["accept"],
        },
        ensure_ascii=False,
    ))
    return EXIT_OK if passed else EXIT_NOT_DONE


def cmd_decide(args):
    """Open a question that only a human may answer."""
    with locked(args.job) as job:
        find_stage(job, args.stage)
        add_decision(job, args.stage, args.question, args.evidence)
    print(job["decisions"][-1]["id"])
    return EXIT_OK


def cmd_resolve(args):
    """Record the answer to an open decision."""
    if not is_text(args.answer):
        raise JobError("a non-empty answer is required")
    if not is_text(args.by):
        raise JobError("a non-empty --by name is required")
    with locked(args.job) as job:
        for item in job["decisions"]:
            if item["id"] == args.decision:
                break
        else:
            raise JobError(f"unknown decision: {args.decision}")
        if item["status"] != "open":
            raise JobError(f"{args.decision} is already resolved")
        item.update(
            status="resolved", answer=args.answer, by=args.by, at=time.time()
        )
    return EXIT_OK


# ---------- command line ----------

class Parser(argparse.ArgumentParser):
    """Use our own exit code: argparse's 2 would read as 'needs a human'."""

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EXIT_REFUSED, f"error: {message}\n")


def build_parser():
    parser = Parser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, function, *positionals):
        command = commands.add_parser(
            name, help=function.__doc__, description=function.__doc__
        )
        command.set_defaults(function=function)
        for positional in positionals:
            command.add_argument(positional)
        return command

    add("init", cmd_init, "template", "job")
    add("status", cmd_status, "job")
    add("run", cmd_run, "job")
    packet = add("packet", cmd_packet, "job")
    packet.add_argument("stage", nargs="?", help="default: the next stage")
    claim = add("claim", cmd_claim, "job", "stage")
    claim.add_argument("--owner", required=True)
    claim.add_argument("--lease-min", required=True, type=float)
    submit = add("submit", cmd_submit, "job", "stage")
    submit.add_argument("--attempt", required=True)
    add("decide", cmd_decide, "job", "stage", "question", "evidence")
    resolve = add("resolve", cmd_resolve, "job", "decision", "answer")
    resolve.add_argument("--by", required=True)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    args.job = Path(args.job).resolve()
    try:
        return args.function(args)
    except (JobError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_REFUSED
    except KeyboardInterrupt:
        print("interrupted: run the same command again", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
