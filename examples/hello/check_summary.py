"""Compare summary.txt with facts.json. Exit 1 and say why if they differ."""
import json
import sys
from pathlib import Path

facts = json.loads(Path("facts.json").read_text(encoding="utf-8"))
lines = Path("summary.txt").read_text(encoding="utf-8").splitlines()
expected = [f"{facts['done']} of {facts['total']} tasks are done.", *facts["open"]]
problems = [f"missing line: {x}" for x in expected if x not in lines]
problems += [f"unexpected line: {x}" for x in lines if x not in expected]
if lines != expected:
    sys.exit("\n".join(problems or ["the lines are repeated or in the wrong order"]))
