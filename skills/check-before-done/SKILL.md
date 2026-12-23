---
name: check-before-done
description: Use before reporting any task or step as done, fixed, passing or complete.
---

# Check before done

"I wrote it" and "it works" are different claims. Only the second one is done.

1. Write the claim in one sentence: "The export contains all 12 rows."
2. Pick a check that would fail if the claim were false. Counting the rows is a check. Seeing that the file
   exists is not.
3. Run it now, on the final files. A result from before your last edit does not count.
4. Read the output itself, not only the exit code. Look for zero tests run, skipped items and warnings.
5. For a bug fix, show that the check fails on the old version and passes on the new one.
6. Report the claim, the check and the result together.

## If the check fails or cannot run

- It fails: the step is not done. Say what failed, then fix it or stop.
- It cannot run: say "not verified" and why. Do not replace it with an easier check without saying so.
- Never weaken a check to make it pass. If the check is wrong, say that first, then change it.

## Report format

    Done: <claim>. Checked with <command or file>. Result: <what it showed>.
    Not verified: <claim>. Reason: <why>.
