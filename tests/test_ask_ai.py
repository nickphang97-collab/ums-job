"""examples/ask_ai.py with a fake client: no model calls, no network."""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GOOD = "3 of 5 tasks are done.\norder lunch\ntest the projector"
BAD = "All tasks are done."
FAKE_GROK = """#!{python}
import json, sys
from pathlib import Path
here = Path({here!r})
count = len(list(here.glob("prompt-*")))
prompt = Path(sys.argv[sys.argv.index("--prompt-file") + 1]).read_text(encoding="utf-8")
(here / f"prompt-{{count}}").write_text(prompt, encoding="utf-8")
(here / f"argv-{{count}}").write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
answers = json.loads((here / "answers.json").read_text(encoding="utf-8"))
print(json.dumps({{"text": answers[count], "sessionId": "s-1", "stopReason": "end_turn"}}))
"""


class AskAiTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.client = self.home / "client"
        self.client.mkdir()
        fake = self.client / "grok"
        fake.write_text(FAKE_GROK.format(python=sys.executable, here=str(self.client)), encoding="utf-8")
        fake.chmod(0o755)
        self.work = self.home / "work"
        shutil.copytree(REPO / "examples" / "hello", self.work)
        self.job = self.work / "job.json"
        self.env = {**os.environ, "PATH": f"{self.client}{os.pathsep}{os.environ['PATH']}"}
        self.call("ums_job.py", "init", self.work / "job.template.json", self.job)
        self.call("ums_job.py", "run", self.job)

    def call(self, script, *args):
        return subprocess.run(
            [sys.executable, "-B", str(REPO / script), *map(str, args)],
            capture_output=True, text=True, env=self.env,
        )

    def ask(self, answers, *extra):
        (self.client / "answers.json").write_text(json.dumps(answers), encoding="utf-8")
        return self.call("examples/ask_ai.py", self.job, "summary", "--to", "grok", *extra)

    def test_refused_answer_goes_back_with_the_checkers_message(self):
        done = self.ask([BAD, GOOD])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("try 1: grok answered in", done.stdout)
        self.assertIn("-> FAILED", done.stdout)
        self.assertIn("-> VERIFIED", done.stdout)
        self.assertEqual((self.work / "summary.txt").read_text(encoding="utf-8"), GOOD + "\n")
        first = (self.client / "prompt-0").read_text(encoding="utf-8")
        second = (self.client / "prompt-1").read_text(encoding="utf-8")
        self.assertNotIn("refused", first)
        self.assertIn("Your last answer was refused:\n" + BAD, second)
        self.assertIn("missing line: order lunch", second)

    def test_never_reports_done_when_every_answer_is_wrong(self):
        done = self.ask([BAD, BAD], "--tries", "2")
        self.assertEqual(done.returncode, 1)
        self.assertNotIn("VERIFIED", done.stdout)
        self.assertIn("not done after 2 tries", done.stdout)

    def test_unusable_answer_stops_without_touching_the_output(self):
        done = self.ask([""])
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("no usable answer", done.stderr)
        self.assertFalse((self.work / "summary.txt").exists())

    def test_second_helper_on_the_same_stage_is_refused(self):
        runs = self.work / "ai-runs"
        runs.mkdir()
        with open(runs / "summary.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            done = self.ask([GOOD])
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("already working on summary", done.stderr)
        self.assertFalse((self.client / "prompt-0").exists())

    def test_unreadable_input_leaves_no_claim(self):
        (self.work / "facts.json").write_bytes(b"\xff\xfe")
        self.assertNotEqual(self.ask([GOOD]).returncode, 0)
        state = json.loads(self.job.read_text(encoding="utf-8"))
        self.assertEqual(state["stages"]["summary"]["attempts"], [])

    def test_caption_check_refuses_blank_lines_and_tabs(self):
        folder = self.home / "captions"
        shutil.copytree(REPO / "examples" / "captions", folder)
        (folder / "narration.txt").write_text(
            "We saw the light at dawn, all of us.\nThey all went home before it was dark.\n", encoding="utf-8")
        cases = {
            "good": (0, ["We saw the light", "at dawn, all of us.", "They all went home", "before it was dark."]),
            "blank": (1, ["We saw the light", " " * 16, "at dawn, all of us."]),
            "tab": (1, ["We saw the light", "at dawn, all of us.\tThey", "all went home", "before it was dark."]),
        }
        for name, (code, lines) in cases.items():
            with self.subTest(name):
                (folder / "captions.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
                done = subprocess.run([sys.executable, "-B", "check_captions.py"], cwd=folder,
                                      capture_output=True, text=True)
                self.assertEqual(done.returncode, code, done.stderr)
                self.assertEqual("extra spaces or tabs" in done.stderr, bool(code))

    def test_model_is_passed_on(self):
        self.ask([GOOD], "--model", "some-model")
        argv = json.loads((self.client / "argv-0").read_text(encoding="utf-8"))
        self.assertEqual(argv[:2], ["--model", "some-model"])


if __name__ == "__main__":
    unittest.main()
