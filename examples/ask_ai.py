"""Let an AI client work on one worker stage until the stored check passes.

    python3 examples/ask_ai.py JOB STAGE --to grok --tries 5

Each try is: claim, ask the client, write its answer to the stage's output, submit. A refused answer goes
back to the client with the checker's message. The client never decides that the stage is done.
The stage needs a brief, one output file and text inputs.

The vendor of the client sees the brief, the inputs, refused answers and what the checker printed about them.
If the client gives no usable answer, the claim stays until its lease ends. You can run this again at once,
but a worker with another owner name has to wait.
"""
import argparse
import fcntl
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LEASE_MIN = 15
TIMEOUT_S = 600


def ums(*args):
    return subprocess.run(
        [sys.executable, "-B", str(REPO / "ums_job.py"), *map(str, args)],
        capture_output=True, text=True,
    )


def ums_ok(*args):
    done = ums(*args)
    if done.returncode:
        sys.exit(done.stderr.strip() or done.stdout.strip())
    return done.stdout


def build_packet(order, output, refused):
    """Turn the runner's work order into the format that peer/run.py sends."""
    root = Path(order["root"])
    parts = ["Brief:\n" + order["brief_text"]]
    for name in order["stage"]["inputs"]:
        parts.append(f"File {name}:\n" + (root / name).read_text(encoding="utf-8"))
    if refused:
        answer, message = refused
        parts.append("Your last answer was refused:\n" + answer)
        parts.append("What the check said:\n" + message)
    return {
        "id": order["stage"]["id"],
        "goal": "Write " + output,
        "read_scope": [],
        "write_scope": [],
        "constraints": ["Use only the text below"],
        "task": "\n\n".join(parts),
        "deliverable": f"Only the exact content of {output}, without a code fence",
        "verify": "Follow every rule in the brief",
        "required_text": [],
    }


def main():
    parser = argparse.ArgumentParser(description="Let an AI client work on one worker stage.")
    parser.add_argument("job", type=Path)
    parser.add_argument("stage")
    parser.add_argument("--to", required=True, choices=["claude", "codex", "gemini", "grok"])
    parser.add_argument("--model", help="model id for this client; default: the client's own default")
    parser.add_argument("--tries", type=int, default=5)
    args = parser.parse_args()
    job = args.job.resolve()

    ums_ok("packet", job, args.stage)  # stop here if the job or the stage is unknown
    runs = job.parent / "ai-runs"
    runs.mkdir(exist_ok=True)
    # Two helpers with the same owner name would replace each other's claim and overwrite the output.
    lock = open(runs / f"{args.stage}.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(f"another ask_ai.py is already working on {args.stage}")

    refused = None
    for number in range(1, args.tries + 1):
        order = json.loads(ums_ok("packet", job, args.stage))
        outputs = order["stage"]["outputs"]
        if len(outputs) != 1 or "brief_text" not in order:
            sys.exit("this helper needs a worker stage with a brief and exactly one output file")
        target = Path(order["root"]) / outputs[0]
        # Read everything before claiming, so that a bad input does not leave a claim behind.
        content = json.dumps(build_packet(order, outputs[0], refused), ensure_ascii=False)

        attempt = ums_ok(
            "claim", job, args.stage, "--owner", args.to, "--lease-min", LEASE_MIN
        ).strip()
        folder = runs / attempt
        packet = runs / f"{attempt}.packet.json"
        packet.write_text(content, encoding="utf-8")
        asked = subprocess.run(
            [sys.executable, "-B", str(REPO / "peer" / "run.py"), "run", "complex", str(packet),
             "--to", args.to, "--out", str(folder), "--timeout", str(TIMEOUT_S),
             *(["--model", args.model] if args.model else [])],
            capture_output=True, text=True,
        )
        if asked.returncode:
            sys.exit(f"{args.to} gave no usable answer, see {folder}\n{asked.stderr or asked.stdout}")

        answer = (folder / "answer.md").read_text(encoding="utf-8").strip("\n")
        seconds = json.loads((folder / "receipt.json").read_text(encoding="utf-8"))["elapsed_seconds"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(answer + "\n", encoding="utf-8")

        submitted = ums("submit", job, args.stage, "--attempt", attempt)
        if not submitted.stdout.strip():
            sys.exit(submitted.stderr.strip())
        result = json.loads(submitted.stdout)
        print(f"try {number}: {args.to} answered in {seconds:.0f} s -> {result['status']}")
        if submitted.returncode == 0:
            return 0
        message = result["accept"]["tail"].strip()
        print("   " + message.replace("\n", "\n   "))
        refused = (answer, message)
    print(f"not done after {args.tries} tries")
    return 1


if __name__ == "__main__":
    sys.exit(main())
