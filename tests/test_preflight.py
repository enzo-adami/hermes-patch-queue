"""The preflight on fake repositories: an upstream, a live tree, a queue. No network."""
import fcntl
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from support import BIN

PREFLIGHT = BIN / "patch-queue-preflight"
GIT = shutil.which("git")


@unittest.skipUnless(GIT, "needs git")
class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test-preflight-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.upstream = self.tmp / "upstream"
        self.live = self.tmp / "live"
        self.queue = self.tmp / "patch-queue"
        self.cache = self.tmp / "cache"
        self.clock = 1_790_000_000
        self.upstream.mkdir()
        (self.queue / "patches").mkdir(parents=True)
        self.git(self.upstream, "init", "-q", "-b", "main")
        self.write("a.py", "def a():\n    x = 1\n    y = 2\n    return x + y\n")
        self.write("b.py", "def b():\n    return 'b'\n")
        self.write("c.py", "C = 0\n")
        self.c0 = self.commit("c0: start")
        # The installed version: the live tree is a clone stopped here.
        self.git(self.tmp, "clone", "-q", str(self.upstream), str(self.live))
        self.git(self.live, "checkout", "-q", "--detach", self.c0)
        # Two units: one edits a.py, the other b.py.
        self.make_patch("u-a.patch", "a.py", "    y = 2\n", "    y = 20\n")
        self.make_patch("u-b.patch", "b.py", "    return 'b'\n", "    return 'B'\n")
        self.write_queue([("u-a", "patches/u-a.patch", "active"), ("u-b", "patches/u-b.patch", "active"),
                          ("u-old", "patches/absent.patch", "retired")])

    # --- helpers

    def git(self, repo, *args, check=True):
        self.clock += 60
        date = "%d +0000" % self.clock
        env = {"HOME": str(self.tmp), "PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t.invalid",
               "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        r = subprocess.run([GIT, "-C", str(repo), *args], env=env, capture_output=True, text=True)
        if check and r.returncode:
            raise AssertionError("git %s: %s" % (" ".join(args), r.stderr))
        return r

    def write(self, name, text):
        (self.upstream / name).write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git(self.upstream, "add", "-A")
        self.git(self.upstream, "commit", "-q", "-m", message)
        return self.git(self.upstream, "rev-parse", "HEAD").stdout.strip()

    def make_patch(self, name, path, before, after, base=None):
        """A patch made in a throwaway clone of upstream, stopped at `base` (HEAD by default)."""
        workshop = Path(tempfile.mkdtemp(prefix="workshop-", dir=str(self.tmp)))
        self.git(self.tmp, "clone", "-q", str(self.upstream), str(workshop))
        if base:
            self.git(workshop, "checkout", "-q", "--detach", base)
        target = workshop / path
        text = target.read_text(encoding="utf-8")
        self.assertIn(before, text)
        target.write_text(text.replace(before, after), encoding="utf-8")
        (self.queue / "patches" / name).write_text(self.git(workshop, "diff").stdout, encoding="utf-8")
        shutil.rmtree(str(workshop))

    def write_queue(self, units, alternatives=None):
        patches = []
        for uid, path, status in units:
            u = {"id": uid, "file": path, "status": status}
            if alternatives and uid in alternatives:
                u["alternatives"] = alternatives[uid]
            patches.append(u)
        (self.queue / "queue.json").write_text(json.dumps({"schema": 1, "patches": patches}) + "\n",
                                               encoding="utf-8")

    def preflight(self, *args, url=None):
        r = subprocess.run([sys.executable, "-I", str(PREFLIGHT), "--queue", str(self.queue / "queue.json"),
                            "--live", str(self.live), "--cache", str(self.cache),
                            "--url", url or str(self.upstream), *args],
                           env={"HOME": str(self.tmp), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
        lines = [x for x in r.stdout.splitlines() if x.strip()]
        return r.returncode, (lines[-1] if lines else ""), r.stdout + r.stderr

    def break_a(self):
        """Upstream rewrites the lines u-a edits."""
        self.write("c.py", "C = 1\n")
        self.commit("c1: unrelated")
        self.write("a.py", "def a():\n    values = [1, 2]\n    return sum(values)\n")
        culprit = self.commit("c2: a() rewritten")
        self.write("c.py", "C = 2\n")
        self.commit("c3: unrelated")
        return culprit

    # --- tests

    def test_green_when_everything_applies(self):
        self.write("c.py", "C = 1\n")
        self.commit("c1: unrelated")
        rc, last, everything = self.preflight()
        self.assertEqual(rc, 0, everything)
        self.assertIn("all 2 active units apply", last)

    def test_red_with_the_first_upstream_change_to_blame(self):
        culprit = self.break_a()
        rc, last, everything = self.preflight("--report")
        self.assertEqual(rc, 1, everything)
        self.assertIn("1 of 2 units will no longer apply", last)
        self.assertIn("u-a (since %s" % culprit[:8], last)
        self.assertNotIn("u-b (", last)
        self.assertIn("c2: a() rewritten", everything)
        self.assertIn("- u-b: applies", everything)

    def test_the_live_tree_is_never_written(self):
        def snapshot():
            refs = self.git(self.live, "for-each-ref").stdout
            status = self.git(self.live, "status", "--porcelain").stdout
            files = sorted(str(p.relative_to(self.live)) for p in self.live.rglob("*") if p.is_file())
            return refs, status, files
        before = snapshot()
        self.break_a()
        self.preflight("--report")
        self.preflight("--force")
        self.assertEqual(before, snapshot())

    def test_version_ported_ahead_turns_it_green(self):
        self.break_a()
        self.assertEqual(self.preflight()[0], 1)
        self.make_patch("u-a-ported.patch", "a.py", "    values = [1, 2]\n", "    values = [1, 20]\n")
        self.write_queue([("u-a", "patches/u-a.patch", "active"), ("u-b", "patches/u-b.patch", "active")],
                         alternatives={"u-a": ["patches/u-a-ported.patch"]})
        rc, last, everything = self.preflight("--offline", "--report")
        self.assertEqual(rc, 0, everything)
        self.assertIn("- u-a: applies (patches/u-a-ported.patch)", everything)

    def test_versions_read_like_the_runner(self):
        """Names, each once, in order: a badly written entry does not change the verdict."""
        self.break_a()
        self.assertEqual(self.preflight()[0], 1)
        self.make_patch("u-a-ported.patch", "a.py", "    values = [1, 2]\n", "    values = [1, 20]\n")
        self.write_queue([("u-a", "patches/u-a.patch", "active"), ("u-b", "patches/u-b.patch", "active")],
                         alternatives={"u-a": ["", 3, None, "patches/u-a.patch", "patches/u-a-ported.patch",
                                               "patches/u-a-ported.patch"]})
        rc, last, everything = self.preflight("--offline", "--report")
        self.assertEqual(rc, 0, everything)
        self.assertIn("- u-a: applies (patches/u-a-ported.patch)", everything)

    def test_alternatives_without_a_list(self):
        """One name alone is one version, as for the runner; an unreadable value does not stop the check."""
        self.break_a()
        self.assertEqual(self.preflight()[0], 1)
        self.make_patch("u-a-ported.patch", "a.py", "    values = [1, 2]\n", "    values = [1, 20]\n")
        units = [("u-a", "patches/u-a.patch", "active"), ("u-b", "patches/u-b.patch", "active")]
        self.write_queue(units, alternatives={"u-a": "patches/u-a-ported.patch"})
        rc, last, everything = self.preflight("--offline", "--report")
        self.assertEqual(rc, 0, everything)
        self.assertIn("- u-a: applies (patches/u-a-ported.patch)", everything)
        for unreadable in (7, {"patches/u-a-ported.patch": 1}, True):
            self.write_queue(units, alternatives={"u-a": unreadable})
            rc, last, everything = self.preflight("--offline", "--report")
            self.assertEqual(rc, 1, everything)  # a verdict, no crash: the unit's own patch fails
            self.assertIn("u-a", last)
            self.assertNotIn("Traceback", everything)

    def test_upstream_never_read_is_red(self):
        rc, last, everything = self.preflight(url=str(self.tmp / "nowhere"))
        self.assertEqual(rc, 1, everything)
        self.assertIn("upstream never read", last)

    def test_unreachable_upstream_keeps_the_verdict_then_ages(self):
        self.assertEqual(self.preflight()[0], 0)
        rc, last, everything = self.preflight("--force", url=str(self.tmp / "nowhere"))
        self.assertEqual(rc, 0, everything)
        self.assertIn("last fetch failed", last)
        rc, last, everything = self.preflight("--force", "--max-age-hours", "0", url=str(self.tmp / "nowhere"))
        self.assertEqual(rc, 1, everything)
        self.assertIn("upstream not read for", last)

    def test_no_fetch_before_the_interval(self):
        self.assertEqual(self.preflight()[0], 0)
        self.break_a()
        rc, last, everything = self.preflight()  # read less than 6 h ago: upstream is not read again
        self.assertEqual(rc, 0, everything)
        rc, last, everything = self.preflight("--force")
        self.assertEqual(rc, 1, everything)

    def test_changed_queue_is_judged_again_without_network(self):
        self.break_a()
        self.assertEqual(self.preflight()[0], 1)
        self.write_queue([("u-a", "patches/u-a.patch", "retired"), ("u-b", "patches/u-b.patch", "active")])
        rc, last, everything = self.preflight("--offline")
        self.assertEqual(rc, 0, everything)
        self.assertIn("all 1 active units apply", last)

    def test_unreadable_queue_keeps_the_verdict_and_says_so(self):
        self.assertEqual(self.preflight()[0], 0)
        (self.queue / "queue.json").write_text("{ not json", encoding="utf-8")
        rc, last, everything = self.preflight()
        self.assertEqual(rc, 0, everything)
        self.assertIn("preflight hindered: queue unreadable", last)
        rc, last, everything = self.preflight("--max-age-hours", "0")
        self.assertEqual(rc, 1, everything)

    def test_change_already_upstream(self):
        self.write("b.py", "def b():\n    return 'B'\n")
        self.commit("c1: upstream does what u-b does")
        rc, last, everything = self.preflight("--report")
        self.assertEqual(rc, 0, everything)
        self.assertIn("- u-b: already upstream", everything)

    def test_unit_already_failing_on_the_installed_version(self):
        culprit = self.break_a()
        self.git(self.live, "fetch", "-q", "origin")
        self.git(self.live, "checkout", "-q", "--detach", culprit)
        rc, last, everything = self.preflight("--report")
        self.assertEqual(rc, 1, everything)
        self.assertIn("u-a (already fails on the installed version)", last)

    def test_upstream_older_than_the_installed_version_is_red(self):
        old = self.tmp / "old-upstream"
        self.git(self.tmp, "clone", "-q", str(self.upstream), str(old))  # frozen before what follows
        later = self.break_a()
        self.git(self.live, "fetch", "-q", "origin")
        self.git(self.live, "checkout", "-q", "--detach", later + "^")  # the installed version moved on
        rc, last, everything = self.preflight(url=str(old))
        self.assertEqual(rc, 1, everything)
        self.assertIn("older than the installed version", last)

    def test_search_cut_by_its_budget_resumes_on_the_next_pass(self):
        culprit = self.break_a()
        rc, last, everything = self.preflight("--search-budget", "0")
        self.assertEqual(rc, 1, everything)
        self.assertIn("u-a", last)
        self.assertNotIn("since", last)  # broken, but the change to blame is not found yet
        rc, last, everything = self.preflight()  # same upstream, same queue: the pass resumes the search
        self.assertEqual(rc, 1, everything)
        self.assertIn("u-a (since %s" % culprit[:8], last)

    def test_trial_on_a_given_commit_records_nothing(self):
        culprit = self.break_a()
        self.assertEqual(self.preflight()[0], 1)
        state = (self.cache / "state.json").read_text(encoding="utf-8")
        rc, last, everything = self.preflight("--base", culprit + "^")
        self.assertEqual(rc, 0, everything)
        rc, last, everything = self.preflight("--base", culprit)
        self.assertEqual(rc, 1, everything)
        self.assertEqual(state, (self.cache / "state.json").read_text(encoding="utf-8"))

    def test_two_passes_at_once(self):
        self.assertEqual(self.preflight()[0], 0)
        self.break_a()
        with open(self.cache / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            rc, last, everything = self.preflight("--force")  # the other pass holds the lock: recorded state
        self.assertEqual(rc, 0, everything)
        self.assertEqual(self.preflight("--force")[0], 1)

    def test_defaults_follow_hermes_home(self):
        home = self.tmp / "home"
        hermes_home = home / "custom-hermes"
        r = subprocess.run([sys.executable, "-I", str(PREFLIGHT), "--help"],
                           env={"HOME": str(home), "PATH": "/usr/bin:/bin", "HERMES_HOME": str(hermes_home),
                                "COLUMNS": "4000"},
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(str(hermes_home / "patch-queue" / "queue.json"), " ".join(r.stdout.split()))
        self.assertIn(str(hermes_home / "hermes-agent"), " ".join(r.stdout.split()))
        self.assertFalse(home.exists())


if __name__ == "__main__":
    unittest.main()
