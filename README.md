# UMS

UMS is a small job runner for work shared between scripts, AI agents and people.
One JSON file holds the plan, who is working on what, and the check each step must pass.
A worker cannot mark its own step done: the runner runs the stored check and records the result.
If an input changes later, the finished step is marked stale. See it with [Grok as the worker](#grok-as-the-worker).

It also includes a helper that sends one work packet to an AI command-line client, a short rules template and
three short skills. Everything is Python 3.9+ standard library. There is nothing to install.

## Who it is for

- You give multi-step work to AI agents on your own machine.
- Sessions stop halfway, and the next one has to know what is really finished.
- You can write a command that checks each step.

If your work is one step, or you cannot check it with a command, you do not need this.

## A 5-minute example

A script counts the tasks in a list. Then a worker writes a summary. You play the worker. Run this from the
folder that holds this README:

```sh
demo=$(mktemp -d)
cp examples/hello/* "$demo"
job="$demo/job.json"

python3 ums_job.py init "$demo/job.template.json" "$job"
python3 ums_job.py run "$job"

# Claim the next stage, write a wrong summary, and say it is done.
id=$(python3 ums_job.py claim "$job" summary --owner me --lease-min 10)
echo "All tasks are done." > "$demo/summary.txt"
python3 ums_job.py submit "$job" summary --attempt "$id"

# Write the correct summary and submit again.
id=$(python3 ums_job.py claim "$job" summary --owner me --lease-min 10)
printf '3 of 5 tasks are done.\norder lunch\ntest the projector\n' > "$demo/summary.txt"
python3 ums_job.py submit "$job" summary --attempt "$id"
python3 ums_job.py status "$job"

# Change the task list. The finished work can no longer be trusted.
echo "[ ] buy coffee" >> "$demo/tasks.txt"
python3 ums_job.py status "$job"
```

Output from a real run (your folder name and times will differ):

```text
init /tmp/tmp.vmk1iMDJaL/job.json
== count: python3 count.py
   count -> VERIFIED (0.0 s, exit 0)
stopped at summary (worker stage: packet, claim, submit)
{"stage": "summary", "status": "FAILED", "accept": {"pass": false, "tail": "missing line: 3 of 5 tasks are done.\nmissing line: order lunch\nmissing line: test the projector\nunexpected line: All tasks are done.\n"}}
{"stage": "summary", "status": "VERIFIED", "accept": {"pass": true, "tail": ""}}
count          VERIFIED  tool   tries=1 runner 0.0
summary        VERIFIED  worker tries=2 me 0.0
count          STALE     tool   tries=1 runner 0.0
summary        STALE     worker tries=2 me 0.0
```

An AI agent does the same three steps: claim, write, submit. `python3 ums_job.py packet "$job"` prints its work order: the brief, the
declared files, the acceptance command and what earlier attempts got wrong. This work order is not a packet for
`peer/run.py`, which has [its own format](#sending-a-packet-to-an-ai-client-peerrunpy).

## Grok as the worker

In [examples/captions](examples/captions) the worker is Grok. It splits a narration into captions of 16 to 28 characters without
changing a word, and a script checks every rule. You need the [Grok Build](https://grok.com/product/build) command line, logged in. Run
this from the folder that holds this README:

```sh
demo=$(mktemp -d)
cp examples/captions/* "$demo"
job="$demo/job.json"

python3 ums_job.py init "$demo/job.template.json" "$job"
python3 examples/ask_ai.py "$job" captions --to grok --model grok-4.7-build-fast
python3 ums_job.py status "$job"

# Someone edits the script after the captions were accepted.
sed -i 's/two miles/three miles/' "$demo/narration.txt"    # on a Mac: sed -i ''
python3 ums_job.py status "$job"

# Grok does it again, and the check runs again.
python3 examples/ask_ai.py "$job" captions --to grok --model grok-4.7-build-fast
python3 ums_job.py status "$job"
```

Output from a real run on 2026-12-24:

```text
init /tmp/tmp.yBGJDYPX7X/job.json
try 1: grok answered in 53 s -> VERIFIED
captions       VERIFIED  worker tries=1 grok 52.6
captions       STALE     worker tries=1 grok 52.6
try 1: grok answered in 41 s -> VERIFIED
captions       VERIFIED  worker tries=2 grok 41.2
```

`ask_ai.py` claims the stage, sends the brief and the input files to the client, writes the answer and submits it. If the check refuses the
answer, the next try includes the checker's message. **The vendor sees all of that text**, so keep private data out of the files and out
of what the checker prints. It takes `--to claude`, `codex` or `gemini` too, but we have only run this example
live with Grok.

We ran the first step 10 times with each of two models on that day, 3 at a time:

| Model | Accepted on the first try | Median time (range) |
|---|---|---|
| `grok-4.7` (default) | 10 of 10 | 75 s (52 to 108) |
| `grok-4.7-build-fast` | 10 of 10 | 51 s (31 to 74) |

Grok was never refused in these runs, so they do not show the retry helping. The retry is tested only with a fake client. This is
one small task, not a benchmark. These are our own notes; the raw runs are not in this repository. After those runs we made the check
stricter about spaces and added that rule to the brief. All 20 saved answers also pass the stricter check.

## Commands

| Command | What it does |
|---|---|
| `init TEMPLATE JOB` | Checks the template and creates the job file. Never overwrites one. |
| `status JOB` | One line per stage, plus open decisions. |
| `run JOB` | Runs tool stages in order until a worker stage, a failure or the end. |
| `packet JOB [STAGE]` | Prints the work order for the next stage, or for the one you name. |
| `claim JOB STAGE --owner X --lease-min N` | Reserves a worker stage for N minutes. Prints an attempt id. |
| `submit JOB STAGE --attempt ID` | Checks the outputs and runs the acceptance command. |
| `decide JOB STAGE QUESTION EVIDENCE` | Opens a question for a human. |
| `resolve JOB DECISION_ID ANSWER --by NAME` | Records the answer. |

Exit codes: `0` ok or all done, `1` not finished or a check failed, `2` all stages passed but a human decision is
open, `3` refused or bad usage.

A decision is a recorded question. It does not block anything: `run` goes on to the next stage and can exit with
`0` while a question is open. Use the exit code of `status` as the final answer.

Give each concurrent worker its own owner name. A claim by another owner is refused while the lease is valid, but a
second claim by the same owner replaces the first at once, and the first attempt can no longer submit.

A lease must still be valid when `submit` arrives. The check itself may finish after the lease ends.

An attempt id is not a secret and does not prove who someone is: whoever has it can submit. `packet` does not show
the id of an active attempt.

## The job template

See [examples/hello/job.template.json](examples/hello/job.template.json). `root` is the work folder. A relative
`root` starts at the template's folder. Each stage has:

| Field | Meaning |
|---|---|
| `id`, `kind` | A unique name, and `tool` (a command) or `worker` (a person or an agent). |
| `cmd` | The command of a tool stage. |
| `brief` | A text file with the worker's instructions. |
| `deps` | Earlier stages that must pass first. |
| `inputs`, `outputs` | Files or folders, relative to `root`. Inputs must exist before the stage starts. If one changes later, the stage becomes `STALE`. |
| `accept` | Required. The command that must exit with 0. |
| `cwd` | The folder for `cmd` and `accept`, relative to `root`. |
| `exit_ok_if_accepted` | `true` or `false`. If true, a failing `cmd` still passes when the outputs and `accept` are good. |
| `decision_if` | A list of `{file, grep, question}`. Opens a human decision when the text is in the file. `file` is relative to `cwd`. |

Rules for paths:

- Every path must stay inside `root`, also through symlinks. Otherwise it is refused. This checks the paths you
  declare, not what a command does.
- A declared path must exist as written. A dangling symlink counts as missing, and so does `missing/../out`, even if
  `out` exists.
- The permission bits of files and folders count too. `chmod` on an accepted output makes the stage stale.
- A folder counts with everything in it: files, empty folders and symlinks (the target's name and its content). A
  symlink in it that leaves `root` is refused, so a Python virtual environment is usually not a good output.
- **Keep the job file outside every declared input or output folder.** The runner writes to it all the time, so the
  folder would never stay the same. `init`, `claim`, `run` and `submit` refuse such a job. In the example above, `job.json` is
  in the work folder, but the stages declare single files, not that folder.
- Do not put a stage's output inside one of its own input folders. The input would change during the attempt.
- Give each output to one stage only. If a later stage edits an earlier stage's output, the earlier one becomes
  stale, and `run` stops with a message.

A result is refused if an input changed during the attempt, or if a stage it depends on was accepted again or is no
longer verified. Claim or run the stage again.

## Sending a packet to an AI client: peer/run.py

`peer/run.py` starts one vendor client, gives it one packet, waits, and saves the prompt, the raw output, the
answer and a receipt in a new folder. It does not judge the answer. It never retries, not even a start that was
cancelled or refused: you decide, with a new `--out` folder.

A packet is a JSON file with exactly these keys. The output of `ums_job.py packet` is a different format and is
refused here; copy what the client needs into `task`.

```json
{
  "id": "review-1",
  "goal": "Find mistakes in the summary",
  "read_scope": [],
  "write_scope": [],
  "constraints": ["Use only the text below"],
  "task": "Tasks: 3 of 5 done.\nSummary: all tasks are done.\nIs the summary correct?",
  "deliverable": "One short paragraph",
  "verify": "Quote the line that proves it",
  "required_text": ["3 of 5 done"]
}
```

```sh
python3 peer/run.py prepare packet.json    # show the exact text-mode prompt; sends nothing
python3 peer/run.py run review packet.json --to claude --out "$PWD/attempt-1"
```

- Targets are `claude`, `codex`, `gemini` (runs the `agy` program) and `grok`. **The client must already be
  installed and logged in.**
- **It sends your packet text to that vendor.** Do not put anything in a packet that the vendor may not see.
- **With `gemini`, other users of your computer can read the prompt too.** That client gets the full prompt on its
  command line, which the process list (`ps`) shows while it runs.
- **Usage limits and costs are yours.** The client uses its own login. If an API key is set in your environment,
  the client may bill that key.
- The default mode is `--mode text`, where the client is told to use no tools. `--mode files --workspace DIR`
  lets `claude` or `codex` write files, and gives them other closing instructions than `prepare` shows. The write
  scope is an instruction to the model plus the client's own limits. This program does not enforce it.
- Models come from `peer/models.json`, or from `--models` or `PEER_MODELS`. Copy `peer/models.example.json` to
  start. `inherit` means "use the client's own default". Any other `--model` value is passed on as it is.
- At most 2 attempts run at once in one task folder (the parent of `--out`), or 7 with `--parallel-repeat`. A lock
  file there, `.peer.lock`, makes counting and starting one step. Waiting for that lock counts towards
  `--timeout`, and Ctrl-C or SIGTERM ends the wait. If the wait ends that way, no client was started: you get an error
  message and no attempt folder.
- Ctrl-C, SIGTERM or the time limit stops the client and every process in its process group, and leaves a receipt.
  `owned_process_state` is `EXITED` only when none of them is left. Otherwise `status` is `STOP_UNCONFIRMED`,
  and the attempt keeps its slot. A process that moved to its own session is not seen. If this program itself is
  killed with SIGKILL, it leaves no receipt and the attempt also keeps its slot.
- To free such a slot by hand, first check that the process is gone. Its `pid` is in the attempt's `launch.json`, and
  `ps -eo pid,pgid,args` must show no line with that number as `pgid`. Then move the attempt folder out of the task
  folder. Without a `launch.json`, look for the client by name.
- Vendor clients change their options. The tests use fake clients, so they cannot notice that.

## Rules and skills

- [rules/AGENTS.template.md](rules/AGENTS.template.md): a short rule file to copy and cut down.
- [skills/check-before-done](skills/check-before-done/SKILL.md): prove a claim before reporting it.
- [skills/resume-from-record](skills/resume-from-record/SKILL.md): take over work without trusting the summary.
- [skills/resolve-conflicting-records](skills/resolve-conflicting-records/SKILL.md): choose between records that
  disagree.

They work without the job runner.

## Limits

- **A job file runs shell commands** (`shell=True`). Running someone else's job file runs their code. Read it
  first.
- It needs `fcntl`, so it does not run on native Windows.
- Leases use the local clock and are meant for one machine. Do not share a job file over a network drive.
- The job file is locked while an acceptance command runs. Other commands on that job wait, even `status`. Only
  `packet` does not: it answers at once from the last saved state. A second `run` is refused. Keep acceptance
  commands short.
- **List the script that does the checking in `inputs`, and do not use a symlink as `cwd`.** If the checker is not listed, someone can replace it
  and the runner will not notice.
- Hashes detect change. They are not a security boundary: anyone who can edit the job file can fake a result.
- The runner cannot tell whether an acceptance command is any good. It refuses obvious ones such as `true`, but a
  weak rule in general cannot be detected. A weak rule gives a weak "done".
- If `run` is killed, you can start it again. Its last command may still be alive, so check that first. The restart
  runs that stage again, even if its command had already finished, so side effects can happen twice.

## Does it help?

We have not shown that this reduces false claims.

We tested the rules and skills (not the job runner) once, on 12 invented tasks with 36 answers per arm. Answers with a wrong
field or an unsupported statement in the final summary: no rules 9, four plain sentences 3, our rules and skills 4. The text before the
summary was not graded. Our rules did not beat the four sentences, and the difference
from no rules could be chance (p = 0.25). The tasks were too easy for the model to separate the arms well. If you want one thing to copy, start
with the four sentences in [benchmark/arms/B.md](benchmark/arms/B.md). Plan, answers and limits: [benchmark/README.md](benchmark/README.md).

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests make no model calls and need no network.

## Credit

> Parts of this system were informed by Jake Van Clief and David McDermott's Interpretable Context Methodology (ICM), which
> treats folder structure as a way to deliver context to AI agents. After studying it, we trialled section-scoped task inputs
> (file, section, reason) and saving review verdicts beside the work. This project is independent and is not affiliated with
> or endorsed by the authors. Paper: https://arxiv.org/abs/2603.16021 . Repository:
> https://github.com/RinDig/Interpretable-Context-Methodology

## License

MIT. See [LICENSE](LICENSE).
