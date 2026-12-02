"""The daily check, run under a near-empty environment in a private HOME; nothing is updated."""
import datetime
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from support import BIN

CHECK = BIN / "patch-queue-check"
GIT = shutil.which("git")


def iso(hours_ago=0.0):
    moment = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours_ago)
    return moment.isoformat()


@unittest.skipUnless(GIT, "needs git")
class CheckTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.home = Path(self.folder.name).resolve()
        self.repo = self.home / ".hermes/hermes-agent"
        self.repo.mkdir(parents=True)
        self.queue = self.home / ".hermes/patch-queue"
        (self.queue / "patches").mkdir(parents=True)
        (self.queue / "queue.json").write_text('{"schema": 1, "patches": []}')
        self.env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "TZ": "UTC",
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Check fixture")
        self.git("config", "user.email", "check@example.invalid")
        (self.repo / "base.txt").write_text("base\n")
        (self.repo / "space é.txt").write_text("before\n")
        self.git("add", "--", "base.txt", "space é.txt")
        self.git("-c", "commit.gpgsign=false", "commit", "-m", "fixture")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.reports = self.home / ".hermes/logs/patch-queue"
        self.reports.mkdir(parents=True)
        self.write_report()
        self.receipts = self.home / ".hermes/logs/update_receipts"
        self.receipts.mkdir(parents=True)
        self.write_receipt("update_fixture.json", "success", iso())

    def git(self, *args):
        return subprocess.run([GIT, "--no-optional-locks", "-C", str(self.repo), *args],
                              env=self.env, check=True, text=True, capture_output=True).stdout

    def write_report(self, hours_ago=0.0, alerts=(), notices=(), state="completed"):
        report = {"schema": 1, "started_at": iso(hours_ago), "finished_at": iso(hours_ago), "state": state,
                  "alerts": list(alerts), "notices": list(notices), "patches": []}
        (self.reports / "latest.json").write_text(json.dumps(report))

    def write_receipt(self, name, outcome, finished_at):
        (self.receipts / name).write_text(json.dumps({"outcome": outcome, "finished_at": finished_at}))

    def check(self, *args, expected=None):
        result = subprocess.run([sys.executable, "-I", str(CHECK), *args], env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.stderr, "")
        if expected is not None:
            self.assertEqual(result.returncode, expected, result.stdout)
        return result.returncode, result.stdout

    def quiet(self):
        self.assertEqual(self.check(), (0, ""))

    def alerts(self):
        rc, out = self.check()
        self.assertEqual(rc, 1, out)
        return out

    def detached(self, tag=None):
        if tag:
            self.git("tag", tag)
        self.git("checkout", "--detach")

    def carry_changes(self):
        (self.queue / "patches/fixture.patch").write_text(self.git("diff", "--binary", "HEAD"))
        (self.queue / "queue.json").write_text(json.dumps({"patches": [
            {"id": "fixture", "status": "active", "file": "patches/fixture.patch"}]}))

    # --- the live tree

    def test_clean_main_is_quiet(self):
        self.quiet()

    def test_stable_detached_release_is_quiet(self):
        self.detached("v0.23.0")
        self.quiet()

    def test_arbitrary_detached_commit_alerts(self):
        self.detached()
        self.assertIn("live tree on HEAD: neither main nor a stable release", self.alerts())

    def test_calendar_tag_does_not_count_as_stable(self):
        self.detached("v2026.7.20")
        self.assertIn("neither main nor a stable release", self.alerts())

    def test_named_work_branch_alerts_even_at_a_stable_tag(self):
        self.git("tag", "v0.23.0")
        self.git("checkout", "-b", "feature/fixture")
        self.assertIn("live tree on feature/fixture", self.alerts())

    def test_carried_unicode_and_space_path_is_quiet(self):
        (self.repo / "space é.txt").write_text("after\n")
        self.carry_changes()
        self.quiet()

    def test_carried_deleted_file_is_quiet(self):
        (self.repo / "base.txt").unlink()
        self.carry_changes()
        self.quiet()

    def test_carried_rename_is_quiet(self):
        self.git("mv", "space é.txt", "renamed with space.txt")
        self.carry_changes()
        self.quiet()

    def test_version_ported_ahead_counts_as_carried(self):
        (self.repo / "space é.txt").write_text("after\n")
        (self.queue / "patches/ahead.patch").write_text(self.git("diff", "--binary", "HEAD"))
        self.git("checkout", "--", "space é.txt")
        (self.repo / "base.txt").write_text("changed\n")
        (self.queue / "patches/own.patch").write_text(self.git("diff", "--binary", "HEAD"))
        (self.repo / "space é.txt").write_text("after\n")
        (self.queue / "queue.json").write_text(json.dumps({"patches": [
            {"id": "u", "status": "active", "file": "patches/own.patch", "alternatives": ["patches/ahead.patch"]}]}))
        self.quiet()

    def test_untracked_path_is_reported_verbatim(self):
        (self.repo / "untracked é.txt").write_text("not carried\n")
        output = self.alerts()
        self.assertIn("1 change(s) outside the queue in the live tree (untracked é.txt)", output)

    def test_committed_path_carried_by_the_queue_is_quiet(self):
        (self.repo / "space é.txt").write_text("after\n")
        self.carry_changes()
        self.git("add", "--", "space é.txt")
        self.git("-c", "commit.gpgsign=false", "commit", "-m", "carried fixture")
        self.quiet()

    def test_local_commit_outside_the_queue_alerts(self):
        (self.repo / "space é.txt").write_text("after\n")
        self.git("add", "--", "space é.txt")
        self.git("-c", "commit.gpgsign=false", "commit", "-m", "unqueued fixture")
        output = self.alerts()
        self.assertIn("1 local commit(s) on main outside the queue (space é.txt)", output)

    def test_missing_git_metadata_is_unknown_not_success(self):
        (self.repo / ".git").rename(self.home / "held-git-metadata")
        self.assertIn("live tree state not verified", self.alerts())

    def test_missing_patch_file_is_not_silent(self):
        (self.queue / "queue.json").write_text(json.dumps({"patches": [
            {"id": "u", "status": "active", "file": "patches/missing.patch"}]}))
        self.assertIn("queue unreadable", self.alerts())

    # --- the last report and the receipts

    def test_run_alerts_stay_visible_on_a_stable_release(self):
        self.detached("v0.23.0")
        self.write_report(alerts=["unit u set aside: conflict", "unit v set aside: rejected_tests"])
        output = self.alerts()
        self.assertIn("unit u set aside: conflict", output)
        self.assertIn("unit v set aside: rejected_tests", output)
        self.assertNotIn("live tree on", output)
        self.assertEqual(output.count("no longer runs until it is ported"), 1, output)
        self.assertLess(output.index("unit v set aside"), output.index("no longer runs"))
        self.assertLess(output.index("no longer runs"), output.index("Reports:"))

    def test_other_alerts_do_not_add_the_port_hint(self):
        self.write_report(alerts=["gateway restart failed (rc=1)"])
        output = self.alerts()
        self.assertIn("gateway restart failed (rc=1)", output)
        self.assertNotIn("no longer runs", output)

    def test_notices_are_notes_not_problems(self):
        self.write_report(notices=["unit u absorbed upstream: retired from the queue"])
        rc, out = self.check()
        self.assertEqual(rc, 0, out)
        self.assertIn("note: last run", out)
        self.assertIn("absorbed upstream", out)

    def test_stale_report_alerts(self):
        self.write_report(hours_ago=40)
        self.assertIn("is 40 h old (limit 36 h)", self.alerts())
        self.assertEqual(self.check("--max-age-hours", "48")[0], 0)

    def test_skipped_run_shows_its_reason(self):
        self.write_report(alerts=["another run holds the lock"], state="skipped")
        self.assertIn("another run holds the lock", self.alerts())

    def test_missing_report_alerts_unless_the_queue_is_new(self):
        (self.reports / "latest.json").unlink()
        self.quiet()  # queue.json written moments ago: no run yet is expected
        old = datetime.datetime.now().timestamp() - 48 * 3600
        os.utime(self.queue / "queue.json", (old, old))
        self.assertIn("no update report", self.alerts())

    def test_unreadable_report_alerts(self):
        (self.reports / "latest.json").write_text("{ not json")
        self.assertIn("last update report unreadable", self.alerts())

    def test_no_successful_receipt_alerts(self):
        (self.receipts / "update_fixture.json").unlink()
        self.write_receipt("update_failed.json", "failed", iso())
        self.assertIn("no successful native update receipt", self.alerts())

    def test_old_successful_receipt_alerts(self):
        self.write_receipt("update_fixture.json", "success", iso(50))
        self.assertIn("last successful native update 50 h ago", self.alerts())

    # --- a run in progress

    def test_running_update_is_a_note_while_its_last_report_is_recent(self):
        (self.repo / "untracked.txt").write_text("mid-run state\n")  # not judged while the run works
        with open(self.queue / ".runner.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rc, out = self.check()
        self.assertEqual(rc, 0, out)
        self.assertIn("note: an update is running now", out)

    def test_running_update_with_a_stale_report_may_be_stuck(self):
        self.write_report(hours_ago=40)
        with open(self.queue / ".runner.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rc, out = self.check()
        self.assertEqual(rc, 1, out)
        self.assertIn("it may be stuck", out)

    def test_the_check_writes_nothing(self):
        def snapshot():
            return sorted((str(p), p.stat().st_mtime_ns) for p in self.home.rglob("*") if ".git" not in p.parts)
        (self.repo / "untracked.txt").write_text("x\n")  # an alert path too
        before = snapshot()
        self.check()
        self.assertEqual(before, snapshot())
        self.assertFalse((self.queue / ".runner.lock").exists())

    def test_an_unexpected_failure_exits_2_and_says_nothing_is_verified(self):
        (self.reports / "latest.json").write_text(json.dumps({"started_at": iso(), "alerts": 5}))
        rc, out = self.check()
        self.assertEqual(rc, 2, out)
        self.assertIn("patch-queue-check failed, nothing verified: TypeError", out)


if __name__ == "__main__":
    unittest.main()
