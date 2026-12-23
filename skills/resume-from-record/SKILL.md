---
name: resume-from-record
description: Use when continuing work that another agent, person or earlier session started.
---

# Resume from the record

A hand-off summary says what someone believed. The files and logs show what happened.

1. Find the record: the job file, state file, log or commit history. Note when it was last written.
2. List each step the summary calls done. For each one, find its output and its check result.
3. Sort the steps:
   - **Proven**: the output exists and its check passed on this version. Keep it.
   - **Claimed only**: no check result, or the files changed since. Run the check again.
   - **Failed or cut off**: read the error and look for half-written files before you retry.
4. Check that nobody is still working on it: a live lease, a running process, a very recent edit. If somebody
   is, stop and ask.
5. Before repeating a step with outside effects (send, pay, publish, delete), find out whether it already
   happened. If you cannot tell, ask.
6. Continue from the first step that is not proven. Do not redo proven work.
7. Update the record as each step ends, not at the end of the session.

## Say this before you continue

    Proven: <steps, with evidence>
    Summary was wrong or unproven about: <steps, or "nothing found">
    Starting at: <step>
