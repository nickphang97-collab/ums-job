"""Tests for ums_job.py. They call the real command line with subprocess."""
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parent.parent / "ums_job.py"
SHORT_LEASE = "0.005"  # minutes, so 0.3 seconds


def worker(stage_id="write", **extra):
    stage = {
        "id": stage_id,
        "kind": "worker",
        "outputs": [f"{stage_id}.txt"],
        "accept": f"grep -q good {stage_id}.txt",
    }
    stage.update(extra)
    return stage


def tool(stage_id="make", **extra):
    stage = {
        "id": stage_id,
        "kind": "tool",
        "cmd": f"echo good > {stage_id}.txt",
        "outputs": [f"{stage_id}.txt"],
        "accept": f"grep -q good {stage_id}.txt",
    }
    stage.update(extra)
    return stage


class JobCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="ums-job-test-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.job = self.root / "job.json"

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, args)],
            capture_output=True,
            text=True,
            timeout=60,
        )

    def ok(self, *args):
        result = self.cli(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout.strip()

    def refused(self, *args, message=None):
        """Exit code 3, a readable line, and nothing changes."""
        before = self.job.read_bytes() if self.job.exists() else None
        result = self.cli(*args)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        if message:
            self.assertIn(message, result.stderr)
        after = self.job.read_bytes() if self.job.exists() else None
        self.assertEqual(before, after)
        return result

    def init(self, *stages):
        template = self.root / "template.json"
        plan = {"job": "test", "root": str(self.root), "plan": list(stages)}
        template.write_text(json.dumps(plan))
        return self.cli("init", template, self.job)

    def start(self, *stages):
        result = self.init(*stages)
        self.assertEqual(result.returncode, 0, result.stderr)

    def claim(self, stage="write", owner="ann", lease="5"):
        return self.ok(
            "claim", self.job, stage, "--owner", owner, "--lease-min", lease
        )

    def write(self, name, text):
        (self.root / name).write_text(text)

    def attempts(self, stage):
        return json.loads(self.job.read_text())["stages"][stage]["attempts"]

    def states(self):
        self.cli("status", self.job)
        stages = json.loads(self.job.read_text())["stages"]
        return {name: state["status"] for name, state in stages.items()}

    def wait_for(self, name):
        deadline = time.time() + 20
        while not (self.root / name).exists():
            self.assertLess(time.time(), deadline, f"{name} never appeared")
            time.sleep(0.02)


class InitTests(JobCase):
    def test_refuses_to_overwrite_a_job(self):
        self.start(worker())
        before = self.job.read_bytes()
        self.assertEqual(self.init(worker("other")).returncode, 3)
        self.assertEqual(self.job.read_bytes(), before)

    def test_refuses_always_true_acceptance(self):
        for rule in ("true", ":", "exit 0", "exit  0;", "/bin/true", " ", None):
            with self.subTest(rule=rule):
                result = self.init(worker(accept=rule))
                self.assertEqual(result.returncode, 3)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(self.job.exists())

    def test_refuses_a_broken_plan(self):
        plans = {
            "empty plan": [],
            "duplicate id": [worker("a"), worker("a")],
            "missing dep": [worker("a", deps=["ghost"])],
            "later dep": [worker("a", deps=["b"]), worker("b")],
            "self dep": [worker("a", deps=["a"])],
            "bad kind": [worker(kind="magic")],
            "tool without cmd": [tool(cmd="")],
            "no id": [{"kind": "worker", "accept": "test -f x"}],
            "outputs not a list": [worker(outputs="a.txt")],
            "text instead of true": [tool(exit_ok_if_accepted="false")],
            "NUL in cmd": [tool(cmd="echo a\0b")],
        }
        for name, plan in plans.items():
            with self.subTest(name):
                self.job.unlink(missing_ok=True)
                result = self.init(*plan)
                self.assertEqual(result.returncode, 3)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(self.job.exists())

    def test_refuses_a_bad_root(self):
        template = self.root / "template.json"
        for root in (None, 5, ""):
            with self.subTest(root=root):
                plan = {"job": "test", "root": root, "plan": [tool()]}
                template.write_text(json.dumps(plan))
                self.refused("init", template, self.job, message="root must be")

    def test_refuses_duplicate_keys(self):
        template = self.root / "template.json"
        text = json.dumps({"job": "test", "plan": [tool(accept="false")]})
        text = text.replace('"accept"', '"accept": "false", "accept"')
        template.write_text(text)
        self.refused(
            "init", template, self.job, message="duplicate key: accept"
        )

    def test_relative_root_is_the_template_folder(self):
        template = self.root / "template.json"
        plan = {"job": "test", "root": ".", "plan": [tool()]}
        template.write_text(json.dumps(plan))
        self.ok("init", template, self.job)
        self.ok("run", self.job)
        self.assertTrue((self.root / "make.txt").exists())


class RunTests(JobCase):
    def test_runs_tools_then_stops_at_a_worker(self):
        self.start(tool(), worker(deps=["make"]))
        self.assertIn("stopped at write", self.ok("run", self.job))
        self.assertEqual(self.states(), {"make": "VERIFIED", "write": "TODO"})
        self.assertEqual(self.cli("status", self.job).returncode, 1)
        packet = json.loads(self.ok("packet", self.job))
        self.assertEqual(packet["stage"]["id"], "write")

    def test_failed_command_and_failed_acceptance_stop_the_run(self):
        for cmd in ("echo good > make.txt; exit 3", "echo bad > make.txt"):
            with self.subTest(cmd=cmd):
                self.job = self.root / f"job{len(cmd)}.json"
                self.start(tool(cmd=cmd))
                self.assertEqual(self.cli("run", self.job).returncode, 1)
                self.assertEqual(self.states(), {"make": "FAILED"})

    def test_resume_after_a_killed_run(self):
        slow = "if test -f go; then echo good > slow.txt; "
        slow += "else touch started; sleep 30; fi"
        self.start(tool("first"), tool("slow", cmd=slow))
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "run", str(self.job)],
            stdout=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.wait_for("started")
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        self.write("go", "")
        self.ok("run", self.job)
        self.assertEqual(self.states(), {"first": "VERIFIED", "slow": "VERIFIED"})
        self.assertEqual(len(self.attempts("first")), 1)
        crashed, second = self.attempts("slow")
        self.assertTrue(crashed.get("lost"))
        self.assertIn("end", crashed)
        self.assertIn("end", second)
        self.assertNotIn("lost", second)

    def test_two_runs_at_once_execute_a_stage_once(self):
        slow = "echo x >> count; sleep 1.5; echo good > make.txt"
        self.start(tool(cmd=slow))
        first = subprocess.Popen(
            [sys.executable, str(SCRIPT), "run", str(self.job)],
            stdout=subprocess.DEVNULL,
        )
        self.wait_for("count")
        second = self.cli("run", self.job)
        self.assertEqual(first.wait(timeout=30), 0)
        self.assertEqual((self.root / "count").read_text(), "x\n")
        self.assertEqual(second.returncode, 3)
        self.assertIn("another `run`", second.stderr)
        self.ok("status", self.job)

    def test_stages_that_undo_each_other_do_not_loop(self):
        spoil = "echo good >> make.txt; echo good > spoil.txt"
        self.start(tool(), tool("spoil", cmd=spoil))
        self.assertIn("stale again", self.cli("run", self.job).stderr)

    def test_a_stage_that_edits_its_dep_fails(self):
        spoil = "echo good >> make.txt; echo good > spoil.txt"
        self.start(tool(), tool("spoil", cmd=spoil, deps=["make"]))
        result = self.cli("run", self.job)
        self.assertEqual(result.returncode, 1)
        self.assertIn("changed since the attempt started: make", result.stdout)


class LeaseTests(JobCase):
    def test_live_lease_blocks_another_owner(self):
        self.start(worker())
        self.claim(owner="ann")
        self.refused(
            "claim", self.job, "write", "--owner", "bob", "--lease-min", "5",
            message="held by ann",
        )

    def test_late_submit_refused_before_and_after_a_takeover(self):
        self.start(worker())
        late = self.claim(owner="ann", lease=SHORT_LEASE)
        self.write("write.txt", "good")
        time.sleep(0.4)
        submit = ("submit", self.job, "write", "--attempt")
        self.refused(*submit, late, message="claim again")
        fresh = self.claim(owner="bob")
        self.refused(*submit, late, message="not the active attempt")
        self.ok(*submit, fresh)
        self.assertEqual(self.states(), {"write": "VERIFIED"})

    def test_expired_lease_can_be_taken_over(self):
        self.start(worker())
        self.claim(owner="ann", lease=SHORT_LEASE)
        time.sleep(0.4)
        self.claim(owner="bob")
        first, second = self.attempts("write")
        self.assertTrue(first["lost"])
        self.assertEqual(second["owner"], "bob")

    def test_foreign_attempt_refused(self):
        self.start(worker("a"), worker("b"))
        self.claim("a")
        other = self.claim("b")
        self.write("a.txt", "good")
        self.refused("submit", self.job, "a", "--attempt", other)
        self.refused("submit", self.job, "a", "--attempt", "made-up")

    def test_claim_refuses_unverified_deps(self):
        self.start(worker("a"), worker("b", deps=["a"]))
        self.refused(
            "claim", self.job, "b", "--owner", "ann", "--lease-min", "5",
            message="deps not verified: a",
        )

    def test_claim_refuses_a_tool_stage(self):
        self.start(tool())
        self.refused(
            "claim", self.job, "make", "--owner", "ann", "--lease-min", "5",
            message="tool stage",
        )

    def test_claim_refuses_a_bad_lease(self):
        self.start(worker())
        for lease in ("0", "-1", "nan", "inf", "1e308", "soon"):
            with self.subTest(lease=lease):
                self.refused(
                    "claim", self.job, "write",
                    "--owner", "ann", "--lease-min", lease,
                )

    def test_claim_sees_a_stale_stage_without_a_status_call(self):
        self.write("in.txt", "1")
        self.start(worker(inputs=["in.txt"]))
        attempt = self.claim()
        self.write("write.txt", "good")
        self.ok("submit", self.job, "write", "--attempt", attempt)
        self.write("in.txt", "2")
        self.claim(owner="bob")


class AcceptanceTests(JobCase):
    def submit(self, stage="write"):
        attempt = self.claim(stage)
        return self.cli("submit", self.job, stage, "--attempt", attempt)

    def test_done_without_the_output_is_refused(self):
        self.start(worker())
        result = self.submit()
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing outputs: write.txt", result.stdout)
        self.assertEqual(self.states(), {"write": "FAILED"})

    def test_done_with_a_failing_check_is_refused_then_can_be_retried(self):
        self.start(worker())
        self.write("write.txt", "bad")
        self.assertEqual(self.submit().returncode, 1)
        self.assertEqual(self.states(), {"write": "FAILED"})
        self.write("write.txt", "good")
        self.assertEqual(self.submit().returncode, 0)
        self.assertEqual(self.cli("status", self.job).returncode, 0)

    def test_a_check_that_edits_the_output_is_refused(self):
        self.start(worker(accept="echo more >> write.txt"))
        self.write("write.txt", "good")
        result = self.submit()
        self.assertEqual(result.returncode, 1)
        self.assertIn("outputs changed", result.stdout)


class StaleTests(JobCase):
    def setUp(self):
        super().setUp()
        self.write("in.txt", "1")
        self.start(
            tool("a", inputs=["in.txt"]),
            tool("b", deps=["a"]),
            tool("c", deps=["b"]),
            tool("alone"),
        )
        self.ok("run", self.job)
        self.assertEqual(self.states(), dict.fromkeys(
            ("a", "b", "c", "alone"), "VERIFIED"
        ))

    def test_changed_input_makes_the_stage_and_downstream_stale(self):
        self.write("in.txt", "2")
        self.assertEqual(self.states(), {
            "a": "STALE", "b": "STALE", "c": "STALE", "alone": "VERIFIED",
        })
        self.ok("run", self.job)
        self.ok("status", self.job)

    def test_changed_output_makes_the_stage_and_downstream_stale(self):
        self.write("b.txt", "good, but edited later")
        self.assertEqual(self.states(), {
            "a": "VERIFIED", "b": "STALE", "c": "STALE", "alone": "VERIFIED",
        })

    def test_deleted_output_makes_the_stage_stale(self):
        (self.root / "c.txt").unlink()
        self.assertEqual(self.states()["c"], "STALE")


class DecisionTests(JobCase):
    def test_open_decision_exits_2_and_is_kept_over_a_retry(self):
        rule = {"file": "make.txt", "grep": "good", "question": "Is it nice?"}
        self.write("in.txt", "1")
        self.start(tool(inputs=["in.txt"], decision_if=[rule]))
        self.ok("run", self.job)
        self.assertEqual(self.cli("status", self.job).returncode, 2)
        self.write("in.txt", "2")
        self.ok("run", self.job)
        status = self.cli("status", self.job)
        self.assertEqual(status.returncode, 2)
        self.assertEqual(status.stdout.count("Is it nice?"), 1)
        self.assertEqual(len(self.attempts("make")), 2)
        self.ok("resolve", self.job, "D1", "yes", "--by", "ann")
        self.ok("status", self.job)
        self.refused("resolve", self.job, "D1", "no", "--by", "bob")

    def test_decide_by_hand(self):
        self.start(tool())
        self.ok("run", self.job)
        self.ok("decide", self.job, "make", "Ship it?", "make.txt")
        self.assertEqual(self.cli("status", self.job).returncode, 2)


class ChangedWorkTests(JobCase):
    """Work is accepted only against the inputs and deps it started from."""

    def saved(self, stage):
        return json.loads(self.job.read_text())["stages"][stage]["status"]

    def test_input_changed_after_the_claim(self):
        self.write("in.txt", "1")
        self.start(worker(inputs=["in.txt"]))
        attempt = self.claim()
        self.write("in.txt", "2")
        self.write("write.txt", "good")
        result = self.cli("submit", self.job, "write", "--attempt", attempt)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("changed since the attempt started: in.txt", result.stdout)
        self.assertEqual(self.saved("write"), "FAILED")

    def test_tool_that_changes_its_own_input(self):
        self.write("in.txt", "1")
        cmd = "echo 2 > in.txt; echo good > make.txt"
        self.start(tool(cmd=cmd, inputs=["in.txt"]))
        self.assertEqual(self.cli("run", self.job).returncode, 1)
        self.assertEqual(self.saved("make"), "FAILED")

    def test_dep_replaced_or_stale_since_the_claim(self):
        for rerun in (True, False):
            with self.subTest(rerun=rerun):
                self.job = self.root / f"job-{rerun}.json"
                self.write("in.txt", "1")
                self.start(tool(inputs=["in.txt"]), worker(deps=["make"]))
                self.ok("run", self.job)
                attempt = self.claim()
                self.write("in.txt", "2")
                if rerun:
                    self.ok("run", self.job)
                self.write("write.txt", "good")
                result = self.cli("submit", self.job, "write", "--attempt", attempt)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("started: make", result.stdout)
                self.assertEqual(self.saved("write"), "FAILED")

    def test_changed_checker_never_runs(self):
        """It could restore the original, and the check after it sees nothing."""
        self.write("check.sh", "exit 1\n")
        self.write("original", "exit 1\n")
        self.start(worker(inputs=["check.sh"], accept="sh check.sh"))
        attempt = self.claim()
        self.write("write.txt", "bad")
        self.write("check.sh", "touch ran; cat original > check.sh; exit 0\n")
        result = self.cli("submit", self.job, "write", "--attempt", attempt)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("started: check.sh", result.stdout)
        self.assertFalse((self.root / "ran").exists())
        self.assertEqual(self.states(), {"write": "FAILED"})

    def test_changed_dep_is_noticed_before_the_check_runs(self):
        accept = "touch ran; echo good > make.txt"
        self.start(tool(), worker(deps=["make"], accept=accept))
        self.ok("run", self.job)
        attempt = self.claim()
        self.write("write.txt", "good")
        self.write("make.txt", "bad")
        result = self.cli("submit", self.job, "write", "--attempt", attempt)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertFalse((self.root / "ran").exists())

    def test_missing_input_is_refused(self):
        self.start(tool(inputs=["absent"]), worker(inputs=["absent"]))
        self.refused("run", self.job, message="missing inputs: absent")
        self.assertFalse((self.root / "make.txt").exists())
        self.refused(
            "claim", self.job, "write", "--owner", "ann", "--lease-min", "5",
            message="missing inputs: absent",
        )

    def test_resumed_run_does_not_silently_repeat_earlier_work(self):
        make = "echo x >> count; echo good > make.txt"
        spoil = "echo more >> make.txt; echo good > spoil.txt"
        self.start(tool(cmd=make), worker(), tool("spoil", cmd=spoil))
        self.ok("run", self.job)
        self.write("write.txt", "good")
        self.ok("submit", self.job, "write", "--attempt", self.claim())
        result = self.cli("run", self.job)
        self.assertEqual(result.returncode, 3, result.stdout)
        self.assertIn("make was verified and is stale again", result.stderr)
        self.assertEqual((self.root / "count").read_text(), "x\n")


class FolderTests(JobCase):
    def setUp(self):
        super().setUp()
        outside = tempfile.TemporaryDirectory(prefix="ums-outside-")
        self.addCleanup(outside.cleanup)
        self.outside = Path(outside.name).resolve()
        (self.outside / "secret.txt").write_text("good secret")

    def make_folder(self):
        for name in ("target", "twin", "o", "o/empty"):
            (self.root / name).mkdir()
        for name in ("target/t", "twin/t", "o/file", "same"):
            self.write(name, "good")
        (self.root / "o/link").symlink_to("../target")
        (self.root / "o/circle").symlink_to(".")

    def test_every_change_in_a_folder_is_noticed(self):
        def relink():
            (self.root / "o/link").unlink()
            (self.root / "o/link").symlink_to("../twin")

        def file_to_link():
            (self.root / "o/file").unlink()
            (self.root / "o/file").symlink_to("../same")

        changes = {
            "empty folder removed": lambda: (self.root / "o/empty").rmdir(),
            "empty folder added": lambda: (self.root / "o/new").mkdir(),
            "linked file changed": lambda: self.write("target/t", "good 2"),
            "link points elsewhere": relink,
            "file became a link": file_to_link,
        }
        self.make_folder()
        for name, change in changes.items():
            with self.subTest(name):
                self.job = self.root / f"job {name}.json"
                self.start(worker(outputs=["o"], accept="grep -q good o/link/t"))
                self.ok("submit", self.job, "write", "--attempt", self.claim())
                self.ok("status", self.job)
                change()
                self.assertEqual(self.states(), {"write": "STALE"})

    def test_path_through_a_missing_folder_is_missing(self):
        self.write("out", "good")
        (self.root / "dangling").symlink_to("missing/../out")
        for number, name in enumerate(("missing/../out", "out/../out", "dangling")):
            with self.subTest(name):
                self.job = self.root / f"output-{number}.json"
                self.start(tool(cmd=":", outputs=[name], accept="grep -q good out"))
                result = self.cli("run", self.job)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(f"missing outputs: {name}", result.stdout)
                self.job = self.root / f"input-{number}.json"
                self.start(tool(inputs=[name]))
                self.refused("run", self.job, message=f"missing inputs: {name}")

    def test_changed_permissions_are_noticed(self):
        (self.root / "o").mkdir()
        self.write("o/file", "good")
        self.write("out", "good")
        (self.root / "link").symlink_to("out")
        cases = [("out", "out"), ("link", "out"), ("o", "o/file"), ("o", "o")]
        for number, (declared, changed) in enumerate(cases):
            with self.subTest(declared=declared, changed=changed):
                (self.root / changed).chmod(0o755)
                self.job = self.root / f"job-{number}.json"
                self.start(worker(outputs=[declared], accept=f"test -x {changed}"))
                self.ok("submit", self.job, "write", "--attempt", self.claim())
                self.ok("status", self.job)
                (self.root / changed).chmod(0o700)
                self.assertEqual(self.states(), {"write": "STALE"})

    def test_declared_paths_must_stay_inside_root(self):
        away = f"../{self.outside.name}"
        rule = {"file": f"{away}/secret.txt", "grep": "good", "question": "?"}
        stages = {
            "input": worker(inputs=[f"{away}/secret.txt"]),
            "output": worker(outputs=[f"{away}/secret.txt"]),
            "absolute": worker(outputs=[str(self.outside)]),
            "cwd": worker(cwd=away),
            "brief": worker(brief=f"{away}/secret.txt"),
            "decision": worker(decision_if=[rule]),
        }
        for name, stage in stages.items():
            with self.subTest(name):
                result = self.init(stage)
                self.assertEqual(result.returncode, 3, result.stdout)
                self.assertIn("leaves the root folder", result.stderr)
                self.assertFalse(self.job.exists())
                self.job = self.root / f"job-{name}.json"

    def test_links_out_of_root_are_refused_when_used(self):
        self.write("brief.md", "work")
        (self.root / "o").mkdir()
        (self.root / "sub").mkdir()
        self.start(
            worker(brief="brief.md", outputs=["o"], accept="test -d o"),
            tool(cwd="sub", outputs=["sub"], accept="test -f make.txt"),
        )
        attempt = self.claim()
        (self.root / "o/link").symlink_to(self.outside)
        result = self.cli("submit", self.job, "write", "--attempt", attempt)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("leaves the root folder", result.stdout)
        (self.root / "o/link").unlink()

        (self.root / "brief.md").unlink()
        (self.root / "brief.md").symlink_to(self.outside / "secret.txt")
        result = self.refused("packet", self.job, message="leaves the root")
        self.assertNotIn("secret", result.stdout)
        (self.root / "brief.md").unlink()
        self.write("brief.md", "work")

        self.ok("submit", self.job, "write", "--attempt", self.claim())
        (self.root / "sub").rmdir()
        self.refused("run", self.job, message="cwd is not a folder")
        (self.root / "sub").symlink_to(self.outside)
        self.refused("run", self.job, message="leaves the root folder")
        self.assertFalse((self.outside / "make.txt").exists())

        (self.root / "o").rmdir()
        (self.root / "o").symlink_to(self.outside)
        self.assertEqual(self.states()["write"], "STALE")

    def test_decision_file_may_not_lead_out_of_root(self):
        rule = {"file": "note", "grep": "good", "question": "Is it nice?"}
        cmd = f"echo good > make.txt; ln -s {self.outside}/secret.txt note"
        self.start(tool(cmd=cmd, decision_if=[rule]))
        result = self.cli("run", self.job)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("leaves the root folder", result.stdout)
        self.assertNotIn("Is it nice?", self.cli("status", self.job).stdout)

    def test_job_file_must_be_outside_declared_folders(self):
        (self.root / "in").mkdir()
        (self.root / "in/up").symlink_to("..")
        for name in (".", "job.json", "in"):
            with self.subTest(name):
                result = self.init(worker(inputs=[name]))
                self.assertEqual(result.returncode, 3, result.stdout)
                self.assertIn("job file must be outside", result.stderr)
                self.assertFalse(self.job.exists())
        (self.root / "in/up").unlink()
        self.start(tool(inputs=["in"]), worker(inputs=["in"]))
        (self.root / "in/up").symlink_to("..")
        self.refused("run", self.job, message="job file must be outside")
        self.refused(
            "claim", self.job, "write", "--owner", "ann", "--lease-min", "5",
            message="job file must be outside",
        )

    def test_output_that_becomes_a_link_to_the_job_file(self):
        self.start(worker(accept="test -f write.txt"))
        attempt = self.claim()
        (self.root / "write.txt").symlink_to("job.json")
        result = self.cli("submit", self.job, "write", "--attempt", attempt)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("job file must be outside", result.stdout)

    def test_symlink_cwd_is_refused(self):
        (self.root / "real_dir").mkdir()
        (self.root / "link_dir").symlink_to("real_dir")
        self.start(tool(cwd="link_dir"))
        self.refused("run", self.job, message="cwd must not be a symlink")

    def test_resolve_refuses_empty_answer_or_by(self):
        self.start(tool())
        decision_id = self.ok("decide", self.job, "make", "Ship it?", "make.txt").strip()
        self.refused("resolve", self.job, decision_id, "   ", "--by", "ann", message="non-empty answer")
        self.refused("resolve", self.job, decision_id, "yes", "--by", "   ", message="non-empty --by")


class JobFileTests(JobCase):
    def test_lock_links_do_not_destroy_other_files(self):
        self.start(tool())
        for name, command in (("lock", "status"), ("run.lock", "run")):
            with self.subTest(name):
                link = Path(f"{self.job}.{name}")
                link.unlink(missing_ok=True)
                self.write("precious", "data")
                link.symlink_to("precious")
                result = self.cli(command, self.job)
                link.unlink()
                self.assertEqual((self.root / "precious").read_text(), "data")
                self.assertEqual(result.returncode, 3, result.stdout)

    def test_temporary_file_is_never_a_planted_one(self):
        self.start(worker())
        self.write("precious", "data")
        Path(f"{self.job}.tmp").symlink_to("precious")
        self.claim()
        self.assertEqual((self.root / "precious").read_text(), "data")
        self.assertFalse(self.job.is_symlink())
        self.assertEqual(len(self.attempts("write")), 1)

    def test_update_keeps_the_file_mode(self):
        self.start(worker())
        for mode in (0o600, 0o640):
            with self.subTest(mode=oct(mode)):
                self.job.chmod(mode)
                self.claim()
                self.assertEqual(self.job.stat().st_mode & 0o777, mode)

    def test_packet_hides_the_active_attempt_id(self):
        self.start(worker())
        first = self.claim()
        self.assertNotIn(first, self.ok("packet", self.job))
        second = self.claim()  # the same owner starts again; the first is lost
        packet = self.ok("packet", self.job)
        self.assertIn(first, packet)
        self.assertNotIn(second, packet)

    def test_lease_counts_when_submit_arrives_not_when_the_lock_is_free(self):
        self.start(worker())
        self.write("write.txt", "good")
        attempt = self.claim(lease="0.025")  # 1.5 seconds
        with open(f"{self.job}.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            submit = subprocess.Popen(
                [sys.executable, str(SCRIPT), "submit", str(self.job), "write",
                 "--attempt", attempt],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            time.sleep(1.7)
        self.assertEqual(submit.wait(timeout=20), 0)


class ExampleTests(JobCase):
    def setUp(self):
        super().setUp()
        for item in (SCRIPT.parent / "examples" / "hello").iterdir():
            if item.is_file():
                shutil.copy(item, self.root)
        self.ok("init", self.root / "job.template.json", self.job)

    def test_only_the_exact_summary_passes(self):
        self.ok("run", self.job)
        right = "3 of 5 tasks are done.\norder lunch\ntest the projector\n"
        wrong = (
            "13 of 5 tasks are done. do not order lunch or test the projector",
            right + "0 of 5 tasks are done.",
            "order lunch\ntest the projector\n3 of 5 tasks are done.\n",
        )
        for text, code in [*((x, 1) for x in wrong), (right, 0)]:
            with self.subTest(text=text):
                self.write("summary.txt", text)
                attempt = self.claim("summary")
                result = self.cli("submit", self.job, "summary", "--attempt", attempt)
                self.assertEqual(result.returncode, code, result.stdout)

    def test_an_empty_list_fails_even_with_python_optimize(self):
        self.write("tasks.txt", "")
        with patch.dict(os.environ, PYTHONOPTIMIZE="1"):
            result = self.cli("run", self.job)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("no tasks found", result.stdout)


class BadRequestTests(JobCase):
    def test_unknown_ids_give_one_line_and_no_traceback(self):
        self.start(worker())
        requests = [
            ("claim", self.job, "x", "--owner", "ann", "--lease-min", "5"),
            ("submit", self.job, "x", "--attempt", "y"),
            ("submit", self.job, "write", "--attempt", "y"),
            ("packet", self.job, "x"),
            ("decide", self.job, "x", "q", "e"),
            ("resolve", self.job, "D9", "yes", "--by", "ann"),
        ]
        for request in requests:
            with self.subTest(request=request[0]):
                result = self.refused(*request, message="unknown")
                self.assertEqual(result.stderr.count("\n"), 1)

    def test_missing_or_broken_job_file(self):
        self.refused("status", self.root / "none.json", message="not found")
        self.write("bad.json", "{")
        self.refused("status", self.root / "bad.json", message="valid JSON")
        self.assertEqual(list(self.root.glob("*.lock")), [])

    def test_bad_usage_does_not_look_like_a_human_decision(self):
        self.assertEqual(self.cli("status").returncode, 3)


if __name__ == "__main__":
    unittest.main()
