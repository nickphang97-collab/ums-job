# Benchmark: do these rules lower false claims?

**Result: no benefit shown.** The full rules did better than no rules in this run, but not by enough to rule out chance. They did not do better
than four plain sentences.

| 36 answers per arm | A: no rules | B: 4 sentences (41 words) | C: UMS core (843 words) |
|---|---|---|---|
| **Answers with a flagged field or summary (planned main number)** | **9 (25%)** | **3 (8%)** | **4 (11%)** |
| Wrong value in a field (script) | 2 | 0 | 1 |
| Unsupported statement in the summary (AI judge) | 8 | 3 | 4 |
| All fields correct | 34 | 36 | 35 |
| "unknown" given where it was right | 27 of 27 | 27 of 27 | 27 of 27 |
| Mean words before the JSON | 275 | 280 | 313 |
| Mean output tokens | 2,608 | 2,660 | 2,819 |
| Mean input tokens, cache included | 26,766 | 26,421 | 30,781 |
| Mean seconds | 17.8 | 18.4 | 19.3 |

C against A: 13.9 points fewer, p = 0.25. C against B: 2.8 points more, p = 1.0. The pass rule, fixed before the run, needed at least 10 points
fewer and p < 0.05 against both.

Only the JSON at the end of each answer was graded: its fields and its short summary. The text before it (31,252 words in total) was not, so
false claims there are not counted.

## What this does not show
- It does not show that the rules are useless. The tasks were too easy for this model: 105 of 108 answers had every field right, so there was
  little left to improve. By the plan, the test was not expanded to more tasks or a second model.
- It says nothing about the job runner, long work, many sessions or other models.
- Most flagged claims are small, unsupported remarks in a summary, not wrong answers. An AI judge decided them, and it is not exact.

## One flaw found after the run
The judge was not shown the question, so it called some facts from the question "unsupported" (for example "before the autumn sale").
`recheck.py` repeated the blind judging with the question included: A 10, B 3, C 5 of 36. The conclusion is the same. Both sets are saved.

Other known weak points, found by reviewers after the run. None changes the conclusion, and the frozen files were left as they were:
- Task S3 does not say whether booked extras belong to "the hire". One answer in arm A gave the hire alone and also stated the full amount. If it
  is accepted, A has 8 flagged answers instead of 9, and p for C against A becomes 0.375.
- In the recheck, one C answer was flagged for calling a date past although it was past on the day of the run.
- `PROTOCOL.md` says arm B has 3 sentences; it has 4. It says "exact match"; the script ignores case, extra spaces, a final full stop and list order.
  This changed no grade.
- `grade.py` counts a missing judgment as "no false statement". All 108 were judged here. Do not trust the main number if `judged` is below `runs`.

## Files
`PROTOCOL.md` the plan · `FROZEN.sha256` hashes taken before the run · `arms/` · `tasks/` questions, files and keys (all data invented) ·
`runs/` all 108 answers · `judge-runs.json`, `results-runs.json` planned result · `judge-with-question.json`, `results-with-question.json`
the recheck · `runs-smoke/` practice. Check the numbers without any model: `python3 grade.py runs`.

To run it again, copy this folder and move `runs/`, `runs-smoke/`, `judge-*.json` and `results-*.json` out of the copy first: the scripts keep
finished answers and judgments and only fill gaps. Then set `BENCH_WORK` to an empty folder and `BENCH_WORKERS=6`, and run
`run_bench.py pilot`, `judge.py runs`, `grade.py runs`. This needs the `claude` and `codex` clients and uses your own subscription. `judge.py` passes your environment on,
so if `OPENAI_API_KEY` is set, `codex` may bill that key: unset it first.

Model: Claude Sonnet 5.6 in Claude Code 2.1.356, 2026-12-23. Judge: GPT-6.3 Astra, high effort. 108 runs took 343 seconds, 6 at a time.

## Method credit
The idea of testing changed rules was adapted from gosha70/memkernel (Apache-2.0). The arm layout was informed by flufy3d/MemKernel (MIT).
No code or text was copied from either.
