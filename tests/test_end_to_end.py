"""End to end with real git: a local upstream, a live clone carrying a local patch, a fake native
update that stashes local work and fast-forwards, and the runner started like a scheduler starts
it (isolated interpreter, almost empty environment)."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from support import BIN

GIT = shutil.which("git")
# The interpreter that runs the runner; the unit's own tests always use this one (it has pytest).
RUNNER_PYTHON = os.environ.get("PATCH_QUEUE_RUNNER_PYTHON", sys.executable)
HAS_PYTEST = importlib.util.find_spec("pytest") is not None
IDENTITY_ENV = {"GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

APP = '''"""Fixture application."""

PREFIX = "Hello, "


def helper():
    return 1


def other():
    return 2


def greet(name):
    return PREFIX + name


def farewell(name):
    return "Bye, " + name
'''

UNIT_TEST = '''import app


def test_greet_exclaims():
    assert app.greet("Ada") == "Hello, Ada!"
'''

FAKE_UPDATE = '''import json, subprocess, sys, time
from pathlib import Path
live, receipts = sys.argv[1], Path(sys.argv[2])
def git(*args):
    return subprocess.run(["git", "-C", live, *args], check=True, capture_output=True, text=True)
if git("status", "--porcelain", "--untracked-files=all").stdout.strip():
    git("stash", "push", "--include-untracked", "-m", "fixture keep-stash")
git("fetch", "-q", "origin")
git("merge", "-q", "--ff-only", "origin/main")
receipts.mkdir(parents=True, exist_ok=True)
(receipts / ("update_%d.json" % time.time_ns())).write_text(json.dumps({"outcome": "success"}))
'''

RECORD_RESTART = "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('restarted')"


@unittest.skipUnless(GIT and HAS_PYTEST, "needs git, and pytest for the unit's own tests")
class EndToEndTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.env = {**os.environ, **IDENTITY_ENV}
        self.upstream = self.root / "upstream-work"
        self.bare = self.root / "upstream.git"
        self.home = self.root / "home"
        self.hermes_home = self.home / ".hermes"
        self.live = self.hermes_home / "hermes-agent"
        self.queue = self.hermes_home / "patch-queue"
        self.reports = self.hermes_home / "logs/patch-queue"
        self.receipts = self.hermes_home / "logs/update_receipts"
        self.restarted = self.root / "restarted"
        self.fake_update = self.root / "fake_update.py"
        self.fake_update.write_text(FAKE_UPDATE)
        (self.queue / "patches").mkdir(parents=True)

        self.upstream.mkdir()
        self.git(self.upstream, "init", "-q", "-b", "main")
        (self.upstream / "app.py").write_text(APP)
        (self.upstream / ".gitignore").write_text("__pycache__/\n")
        (self.upstream / "tests").mkdir()
        (self.upstream / "tests/test_base.py").write_text("def test_base():\n    assert True\n")
        self.commit("initial")
        self.git(self.root, "clone", "-q", "--bare", str(self.upstream), str(self.bare))
        self.git(self.root, "clone", "-q", str(self.bare), str(self.live))
        # The local fix, as the previous run left it: in the working tree, not committed.
        self.write_patch("patches/101-greet.patch", "return PREFIX + name", 'return PREFIX + name + "!"')
        self.git(self.live, "apply", str(self.queue / "patches/101-greet.patch"))
        self.unit = {"id": "101-greet", "file": "patches/101-greet.patch", "status": "active",
                     "effect": "gateway", "tests": ["tests/test_greet.py"]}
        self.save_queue([self.unit])

    # --- helpers -------------------------------------------------------------------------
    def git(self, where, *args):
        return subprocess.run([GIT, "-C", str(where), *args], check=True, capture_output=True,
                              text=True, env=self.env).stdout

    def commit(self, message):
        self.git(self.upstream, "add", "-A")
        self.git(self.upstream, "commit", "-q", "-m", message)

    def publish(self):
        self.git(self.upstream, "push", "-q", str(self.bare), "main")

    def edit_upstream(self, old, new, message):
        path = self.upstream / "app.py"
        path.write_text(path.read_text().replace(old, new, 1))
        self.commit(message)

    def write_patch(self, name, old, new):
        """A patch made against the upstream work tree as it stands, then undone there."""
        path = self.upstream / "app.py"
        original = path.read_text()
        assert old in original, old
        path.write_text(original.replace(old, new, 1))
        (self.upstream / "tests/test_greet.py").write_text(UNIT_TEST)
        self.git(self.upstream, "add", "-N", "tests/test_greet.py")
        (self.queue / name).write_text(self.git(self.upstream, "diff"))
        self.git(self.upstream, "reset", "-q")
        (self.upstream / "tests/test_greet.py").unlink()
        path.write_text(original)

    def save_queue(self, units):
        (self.queue / "queue.json").write_text(json.dumps({"schema": 1, "patches": units}, indent=2) + "\n")

    def run_update(self):
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
               "HERMES_HOME": str(self.hermes_home),
               "PATCH_QUEUE_UPDATE_CMD": json.dumps([sys.executable, str(self.fake_update),
                                                     str(self.live), str(self.receipts)]),
               "PATCH_QUEUE_RESTART_CMD": json.dumps([sys.executable, "-c", RECORD_RESTART,
                                                      str(self.restarted)]),
               "PATCH_QUEUE_TEST_PYTHON": sys.executable, **IDENTITY_ENV}
        proc = subprocess.run([RUNNER_PYTHON, "-I", str(BIN / "patch-queue-update")], env=env,
                              capture_output=True, text=True, timeout=300)
        report = json.loads((self.reports / "latest.json").read_text())
        return proc, report

    def live_app(self):
        return (self.live / "app.py").read_text()

    def status(self):
        return self.git(self.live, "status", "--porcelain", "--untracked-files=all").splitlines()

    def queue_units(self):
        return json.loads((self.queue / "queue.json").read_text())["patches"]

    # --- scenarios -----------------------------------------------------------------------
    def test_unrelated_upstream_change_the_unit_comes_back_tested(self):
        self.edit_upstream('"Bye, "', '"Goodbye, "', "upstream: longer farewell")
        self.publish()
        proc, report = self.run_update()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(report["alerts"], [])
        self.assertEqual(report["unapplied"], ["101-greet"])
        self.assertEqual([(p["id"], p["state"], p["tests"]) for p in report["patches"]],
                         [("101-greet", "applied", "pass")])
        self.assertEqual(self.git(self.live, "rev-parse", "HEAD"), self.git(self.bare, "rev-parse", "main"))
        self.assertIn('return PREFIX + name + "!"', self.live_app())
        self.assertIn('"Goodbye, "', self.live_app())
        self.assertEqual(report["receipts"][0]["outcome"], "success")
        self.assertEqual(self.git(self.live, "stash", "list"), "")  # the queue never reaches a stash
        self.assertTrue(self.restarted.exists())  # gateway identity unknown here: restart to be safe

    def test_upstream_absorbs_the_fix_the_unit_retires(self):
        self.git(self.upstream, "apply", str(self.queue / "patches/101-greet.patch"))
        self.commit("upstream: same fix")
        self.publish()
        proc, report = self.run_update()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(report["patches"][0]["state"], "absorbed")
        self.assertEqual(report["alerts"], [])
        self.assertEqual(report["notices"], ["unit 101-greet absorbed upstream: retired from the queue"])
        self.assertEqual(self.queue_units()[0]["status"], "retired")
        self.assertEqual(self.status(), [])

    def test_upstream_rewrites_the_lines_the_unit_is_set_aside_alone(self):
        self.edit_upstream("return PREFIX + name", 'return f"{PREFIX}{name.title()}"', "upstream: rewrite")
        self.publish()
        proc, report = self.run_update()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(report["patches"][0]["state"], "conflict")
        self.assertEqual(report["alerts"], ["unit 101-greet set aside: conflict"])
        self.assertIn("ALERT: unit 101-greet set aside: conflict", proc.stdout)
        self.assertEqual(self.status(), [])  # nothing half-applied
        self.assertEqual(self.queue_units()[0]["status"], "active")  # still owed, not dropped

    def test_version_ported_ahead_takes_over_on_the_release_that_needs_it(self):
        self.edit_upstream("return PREFIX + name", 'return f"{PREFIX}{name.title()}"', "upstream: rewrite")
        self.write_patch("patches/101-greet-ahead.patch", 'return f"{PREFIX}{name.title()}"',
                         'return f"{PREFIX}{name.title()}!"')
        self.unit["alternatives"] = ["patches/101-greet-ahead.patch"]
        self.save_queue([self.unit])
        self.publish()
        proc, report = self.run_update()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        result = report["patches"][0]
        self.assertEqual((result["state"], result["file"]), ("applied", "patches/101-greet-ahead.patch"))
        self.assertEqual([(v["file"], v["state"]) for v in result["versions"]],
                         [("patches/101-greet.patch", "conflict"), ("patches/101-greet-ahead.patch", "applied")])
        unit = self.queue_units()[0]
        self.assertEqual((unit["file"], unit["alternatives"]),
                         ("patches/101-greet-ahead.patch", ["patches/101-greet.patch"]))
        self.assertIn('return f"{PREFIX}{name.title()}!"', self.live_app())
        # The next run takes the adopted version off and puts it back, with nothing to report.
        proc, report = self.run_update()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual((report["patches"][0]["state"], report["alerts"]), ("applied", []))

    def test_unit_that_still_applies_but_fails_its_tests_comes_off(self):
        self.edit_upstream('PREFIX = "Hello, "', 'PREFIX = "Hey, "', "upstream: new greeting")
        self.publish()
        proc, report = self.run_update()
        self.assertEqual(proc.returncode, 1)
        result = report["patches"][0]
        self.assertEqual((result["state"], result["tests"]), ("rejected_tests", "fail"))
        self.assertIn("test_greet_exclaims", result["tests_tail"])
        self.assertEqual(report["alerts"], ["unit 101-greet set aside: rejected_tests"])
        self.assertEqual(self.status(), [])
        log = result["tests_tail"].rsplit("full output: ", 1)[1].strip()
        self.assertTrue(Path(log).is_file())

    def test_work_outside_the_queue_is_reported_when_the_update_stashes_it(self):
        (self.live / "notes.txt").write_text("a local note\n")
        self.edit_upstream('"Bye, "', '"Goodbye, "', "upstream: longer farewell")
        self.publish()
        proc, report = self.run_update()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(report["wip_outside_queue"], ["?? notes.txt"])
        self.assertEqual(len(report["alerts"]), 1)
        self.assertIn("1 change(s) outside the queue stashed by the update", report["alerts"][0])
        self.assertIn("fixture keep-stash", self.git(self.live, "stash", "list"))
        self.assertEqual(report["patches"][0]["state"], "applied")  # the queue itself is unaffected

    def test_second_run_while_the_first_holds_the_lock_is_skipped(self):
        import fcntl
        with open(self.queue / ".runner.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proc, report = self.run_update()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual((report["state"], report["alerts"]), ("skipped", ["another run holds the lock"]))
        self.assertEqual(self.git(self.live, "rev-parse", "HEAD"), self.git(self.bare, "rev-parse", "main"))


class CommandLineTests(unittest.TestCase):
    def test_help_and_bad_options_never_start_a_run(self):
        for argument, code in (("--help", 0), ("--not-an-option", 2)):
            with self.subTest(argument=argument), tempfile.TemporaryDirectory() as folder:
                home = Path(folder) / "home"
                home.mkdir()
                env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
                proc = subprocess.run([sys.executable, "-I", str(BIN / "patch-queue-update"), argument],
                                      env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertIn("usage:", proc.stdout + proc.stderr)
                self.assertEqual(list(home.iterdir()), [])

    def test_bad_command_override_is_refused_before_anything_runs(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "PATCH_QUEUE_UPDATE_CMD": '"hermes update"'}
            proc = subprocess.run([sys.executable, "-I", str(BIN / "patch-queue-update")],
                                  env=env, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("PATCH_QUEUE_UPDATE_CMD must be a non-empty JSON list", proc.stderr)
            self.assertEqual(list(home.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
