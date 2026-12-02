"""The rehearsal on a small Hermes-like repository: real git, real runner, a private HOME."""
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
HAS_PYTEST = importlib.util.find_spec("pytest") is not None
IDENTITY_ENV = {"GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
APP = '''PREFIX = "Hello, "


def helper():
    return 1


def other():
    return 2


def greet(name):
    return PREFIX + name
'''
RUN_TESTS = '''#!/bin/bash
# Stand-in for Hermes' scripts/run_tests.sh: pytest under HERMES_PYTHON, then a summary line.
"$HERMES_PYTHON" -m pytest "$@"
rc=$?
echo "=== Summary: fixture run, rc=$rc ==="
exit $rc
'''
GREET_TEST = 'import app\n\n\ndef test_greet_exclaims():\n    assert app.greet("Ada") == "Hello, Ada!"\n'
BROKEN_TEST = "def test_broken():\n    assert 1 == 2\n"


@unittest.skipUnless(GIT and HAS_PYTEST and shutil.which("bash"), "needs git, bash and pytest")
class RehearseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.upstream = self.root / "upstream"
        self.home = self.root / "home"
        self.hermes_home = self.home / ".hermes"
        self.live = self.hermes_home / "hermes-agent"
        self.queue = self.hermes_home / "patch-queue"
        (self.queue / "patches").mkdir(parents=True)
        (self.root / "tmp").mkdir()
        self.env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "TMPDIR": str(self.root / "tmp"),
                    "HERMES_HOME": str(self.hermes_home), "PATCH_QUEUE_TEST_PYTHON": sys.executable,
                    "LANG": "C.UTF-8", **IDENTITY_ENV}
        self.upstream.mkdir()
        self.git(self.upstream, "init", "-q", "-b", "main")
        (self.upstream / "app.py").write_text(APP)
        (self.upstream / ".gitignore").write_text("__pycache__/\n")
        (self.upstream / "tests").mkdir()
        (self.upstream / "tests/test_base.py").write_text("def test_base():\n    assert True\n")
        (self.upstream / "scripts").mkdir()
        (self.upstream / "scripts/run_tests.sh").write_text(RUN_TESTS)
        (self.upstream / "scripts/run-in-hermes-env").write_text('#!/bin/bash\nexec "$@"\n')
        os.chmod(self.upstream / "scripts/run_tests.sh", 0o755)
        os.chmod(self.upstream / "scripts/run-in-hermes-env", 0o755)
        self.commit("initial")
        self.git(self.upstream, "tag", "v0.1.0")
        self.git(self.root, "clone", "-q", str(self.upstream), str(self.live))
        self.git(self.live, "checkout", "-q", "--detach", "v0.1.0")  # the stable channel's layout
        self.make_patch("patches/101-greet.patch", "return PREFIX + name", 'return PREFIX + name + "!"',
                        "tests/test_greet.py", GREET_TEST)
        self.git(self.live, "apply", str(self.queue / "patches/101-greet.patch"))
        self.make_patch("patches/102-broken.patch", "def other():", "def other():  # touched",
                        "tests/test_broken.py", BROKEN_TEST)
        self.units = [{"id": "101-greet", "file": "patches/101-greet.patch", "status": "active",
                       "effect": "tests", "tests": ["tests/test_greet.py"]},
                      {"id": "102-broken", "file": "patches/102-broken.patch", "status": "disabled",
                       "effect": "tests", "tests": ["tests/test_broken.py"]}]
        self.save_queue()

    def git(self, where, *args):
        return subprocess.run([GIT, "-C", str(where), *args], check=True, capture_output=True,
                              text=True, env=self.env).stdout

    def commit(self, message):
        self.git(self.upstream, "add", "-A")
        self.git(self.upstream, "commit", "-q", "-m", message)

    def make_patch(self, name, old, new, test_path, test_text):
        path = self.upstream / "app.py"
        original = path.read_text()
        assert old in original, old
        path.write_text(original.replace(old, new, 1))
        (self.upstream / test_path).write_text(test_text)
        self.git(self.upstream, "add", "-N", test_path)
        (self.queue / name).write_text(self.git(self.upstream, "diff"))
        self.git(self.upstream, "reset", "-q")
        (self.upstream / test_path).unlink()
        path.write_text(original)

    def save_queue(self):
        (self.queue / "queue.json").write_text(json.dumps({"schema": 1, "patches": self.units}, indent=2) + "\n")

    def rehearse(self, *args, **env):
        proc = subprocess.run(["/bin/bash", str(BIN / "patch-queue-rehearse"), *args],
                              env={**self.env, **env}, capture_output=True, text=True, timeout=300)
        return proc.returncode, proc.stdout + proc.stderr

    def worktrees(self, clone):
        return [line for line in self.git(clone, "worktree", "list", "--porcelain").splitlines()
                if line.startswith("worktree ")]

    def rehearsal_dirs(self):
        return list((self.root / "tmp").glob("patch-queue-rehearsal.*"))

    def default_clone(self):
        if sys.platform == "darwin":
            return self.home / "Library/Caches/hermes-patch-queue/rehearsal.git"
        return self.home / ".cache/hermes-patch-queue/rehearsal.git"

    def test_ordinary_rehearsal_passes_and_leaves_nothing_behind(self):
        live_before = self.git(self.live, "status", "--porcelain")
        rc, out = self.rehearse()
        self.assertEqual(rc, 0, out)
        self.assertIn("live tree = base + units: identical", out)
        self.assertIn("101-greet = applied | tests pass", out)
        self.assertIn("branch HEAD | tag v0.1.0", out)
        self.assertIn("test summaries seen: 1", out)
        self.assertIn("runner rc=0", out)
        self.assertEqual(len(self.worktrees(self.default_clone())), 1)  # the copy's worktree is gone
        [base] = self.rehearsal_dirs()
        self.assertFalse((base / "home").exists())
        self.assertTrue((base / "output/summary.txt").is_file())
        self.assertEqual(live_before, self.git(self.live, "status", "--porcelain"))
        self.assertFalse((self.hermes_home / "logs").exists())  # nothing written under HERMES_HOME

    def test_unit_activated_in_the_copy_only_and_failing_keeps_the_fake_home(self):
        rc, out = self.rehearse("102-broken")
        self.assertEqual(rc, 1, out)
        self.assertIn("activated in the copy only: 102-broken", out)
        self.assertIn("102-broken = rejected_tests | tests fail", out)
        self.assertIn("ALERT unit 102-broken set aside: rejected_tests", out)
        self.assertIn("fake home kept for diagnosis", out)
        [base] = self.rehearsal_dirs()
        self.assertTrue((base / "home/.hermes/hermes-agent").is_dir())
        self.assertEqual(json.loads((self.queue / "queue.json").read_text())["patches"][1]["status"], "disabled")
        self.git(self.default_clone(), "worktree", "remove", "--force", str(base / "home/.hermes/hermes-agent"))

    def test_unknown_unit_is_refused(self):
        rc, out = self.rehearse("999-nope")
        self.assertEqual(rc, 5, out)
        self.assertIn("unknown unit: 999-nope", out)
        self.assertEqual(len(self.worktrees(self.default_clone())), 1)

    def test_live_tree_on_main_is_rehearsed_detached_and_the_branch_alert_not_counted(self):
        (self.upstream / "notes.md").write_text("untagged work on main\n")
        self.commit("upstream: notes")
        self.git(self.live, "stash", "-q", "-u")
        self.git(self.live, "fetch", "-q", "origin")
        self.git(self.live, "checkout", "-q", "main")
        self.git(self.live, "merge", "-q", "--ff-only", "origin/main")
        self.git(self.live, "stash", "pop", "-q")
        rc, out = self.rehearse()
        self.assertEqual(rc, 0, out)
        self.assertIn("explained by the detached copy, not counted: live tree on branch HEAD", out)
        self.assertIn("verdict: 0, the only alert comes from the detached copy", out)

    def test_upstream_base_judges_a_version_ported_ahead(self):
        path = self.upstream / "app.py"
        path.write_text(path.read_text().replace("return PREFIX + name", 'return f"{PREFIX}{name.title()}"'))
        self.commit("upstream: rewrite greet")
        self.make_patch("patches/101-greet-ahead.patch", 'return f"{PREFIX}{name.title()}"',
                        'return f"{PREFIX}{name.title()}!"', "tests/test_greet.py", GREET_TEST)
        preflight = subprocess.run([sys.executable, "-I", str(BIN / "patch-queue-preflight"), "--url", str(self.upstream)],
                                   env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(preflight.returncode, 1, preflight.stdout)  # the unit no longer applies upstream
        rc, out = self.rehearse(PATCH_QUEUE_REHEARSE_BASE="upstream")
        self.assertEqual(rc, 1, out)
        self.assertIn("do not apply on this base: 101-greet", out)
        self.assertIn("ALERT unit 101-greet set aside: conflict", out)
        self.units[0]["alternatives"] = ["patches/101-greet-ahead.patch"]
        self.save_queue()
        rc, out = self.rehearse(PATCH_QUEUE_REHEARSE_BASE="upstream")
        self.assertEqual(rc, 0, out)
        self.assertIn("101-greet = applied | tests pass", out)
        self.assertEqual(json.loads((self.queue / "queue.json").read_text())["patches"][0]["file"],
                         "patches/101-greet.patch")  # the real queue is never touched


if __name__ == "__main__":
    unittest.main()
