"""Count the tasks in tasks.txt and write facts.json."""
import json
from pathlib import Path

lines = Path("tasks.txt").read_text(encoding="utf-8").splitlines()
facts = {
    "total": sum(line.startswith("[") for line in lines),
    "done": sum(line.startswith("[x]") for line in lines),
    "open": [line[4:] for line in lines if line.startswith("[ ]")],
}
Path("facts.json").write_text(json.dumps(facts, indent=1) + "\n", encoding="utf-8")
