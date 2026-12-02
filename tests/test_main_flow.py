"""The run's order, its lock, its report and its alerts; every process is a fake."""
import contextlib
import fcntl
import io
import json
import subprocess
import unittest
from unittest.mock import patch

from support import RunnerSandbox, runner

OLD = {"pid": 10, "start_time": 100}
NEW = {"pid": 11, "start_time": 200}
APP = {"pid": 7, "bundle": "/fixture/Hermes.app"}


class MainFlowTests(RunnerSandbox):
    def exercise(self, interrupted=False, inventory=(None, None), wip=(), new_stash=None,
                 expected_rc=0, branch="main", tags=""):
        """inventory: what the app inventory gives before the run, then when reopening."""
        entry = {"id": "u", "file": "patches/u.patch", "effect": "gateway", "status": "active"}

        def fake_git(*args, **kwargs):
            if args[0] == "tag":
                return subprocess.CompletedProcess(args, 0, tags, "")
            text = f"{branch}\n" if "--abbrev-ref" in args else "old\n"
            return subprocess.CompletedProcess(args, 0, text, "")

        def fake_apply(*args):
            self.events.append("unapply")
            return True

        def fake_run(argv, **kwargs):
            if argv == runner.UPDATE_CMD:
                self.events.append("update")
                if interrupted:
                    raise KeyboardInterrupt()
            elif argv == runner.RESTART_CMD:
                self.events.append("restart")
            elif argv == ["/usr/bin/open", APP["bundle"]]:
                self.events.append("reopen")
            else:
                raise AssertionError(f"unplanned process command: {argv!r}")
            return subprocess.CompletedProcess(argv, 0, "", "")

        def fake_reapply(active, result, data):
            self.events.append("reapply")
            result["patches"].append({"id": "u", "effect": "gateway", "state": "applied"})

        def inventory_step(value):
            if isinstance(value, Exception):
                raise value
            return value

        steps = iter(inventory)
        self.spawn.side_effect = fake_run
        with contextlib.ExitStack() as stack:
            for name, kwargs in {
                "git": {"side_effect": fake_git},
                "load_queue": {"return_value": {"patches": [entry]}},
                "stash_shas": {"side_effect": [[], [new_stash] if new_stash else []]},
                "porcelain": {"return_value": list(wip)},
                "new_receipts": {"return_value": []},
                "apply_ok": {"side_effect": lambda p, *f: "--cached" not in f},
                "apply": {"side_effect": fake_apply},
                "reapply": {"side_effect": fake_reapply},
                "gateway_identity": {"side_effect": [OLD, NEW]},
                "desktop_snapshot": {"side_effect": lambda: inventory_step(next(steps))},
            }.items():
                stack.enter_context(patch.object(runner, name, **kwargs))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            if interrupted:
                with self.assertRaises(KeyboardInterrupt):
                    runner.main()
            else:
                self.assertEqual(runner.main(), expected_rc)
        return self.latest()

    def test_run_observes_both_processes_then_restarts_after_reapply(self):
        observed = self.exercise()
        self.assertEqual(self.events, ["unapply", "update", "reapply", "restart"])
        self.assertEqual(observed["gateway_identity_before"], OLD)
        self.assertEqual(observed["gateway_identity_after"], NEW)
        self.assertEqual((observed["alerts"], observed["notices"]), ([], []))
        self.assertEqual(observed["restart_rc"], 0)

    def test_open_desktop_app_is_reopened_after_the_restart(self):
        observed = self.exercise(inventory=(APP, None))
        self.assertEqual(self.events, ["unapply", "update", "reapply", "restart", "reopen"])
        self.assertEqual(observed["desktop_reopen"], "reopened")

    def test_app_still_running_after_the_update_is_left_alone(self):
        observed = self.exercise(inventory=(APP, APP))
        self.assertEqual(self.events, ["unapply", "update", "reapply", "restart"])
        self.assertEqual(observed["desktop_reopen"], "still_running")

    def test_unreadable_inventory_never_skips_the_run(self):
        """The environment the inventory needs may be what this very update repairs."""
        observed = self.exercise(inventory=(runner.DesktopInventoryUnknown("env broken"),), expected_rc=1)
        self.assertEqual(self.events, ["unapply", "update", "reapply", "restart"])
        self.assertIn("env broken", observed["desktop_inventory"])
        self.assertEqual(len(observed["alerts"]), 1)
        self.assertIn("env broken", observed["alerts"][0])

    def test_any_inventory_exception_counts_as_unknown(self):
        observed = self.exercise(inventory=(KeyError("psutil"),), expected_rc=1)
        self.assertIn("update", self.events)
        self.assertIn("KeyError", observed["desktop_inventory"])

    def test_inventory_failure_after_the_update_is_not_a_stopped_app(self):
        observed = self.exercise(inventory=(APP, RuntimeError("env rebuilding")))
        self.assertEqual(self.events, ["unapply", "update", "reapply", "restart", "reopen"])
        self.assertEqual(observed["desktop_reopen"], "opened_inventory_unknown")
        self.assertEqual(observed["alerts"], [])

    def test_work_outside_the_queue_is_only_called_stashed_when_a_stash_exists(self):
        observed = self.exercise(wip=["?? notes.txt"])
        self.assertEqual(observed["wip_outside_queue"], ["?? notes.txt"])
        self.assertEqual(observed["alerts"], [])

    def test_a_real_stash_of_work_outside_the_queue_alerts(self):
        observed = self.exercise(wip=["?? notes.txt"], new_stash="abc123 On main: kept", expected_rc=1)
        self.assertEqual(len(observed["alerts"]), 1)
        self.assertIn("1 change(s) outside the queue stashed by the update", observed["alerts"][0])
        self.assertIn("abc123", observed["alerts"][0])

    def test_interrupt_restores_before_propagating_and_never_restarts(self):
        observed = self.exercise(interrupted=True)
        self.assertEqual(self.events, ["unapply", "update", "reapply"])
        self.assertTrue(observed["interrupted"])
        self.assertEqual(observed["patches"][0]["state"], "applied")
        self.assertNotIn("restart_rc", observed)

    def test_stable_release_detached_on_its_tag_is_not_an_alert(self):
        observed = self.exercise(branch="HEAD", tags="v0.23.0\n")
        self.assertEqual(observed["release_tag"], "v0.23.0")
        self.assertEqual(observed["alerts"], [])

    def test_other_branches_and_detached_heads_off_a_release_alert(self):
        for branch, tags in (("HEAD", ""), ("HEAD", "v0.23.0-rc1\nv2026.7.20\n"), ("feature", "v0.23.0\n")):
            with self.subTest(branch=branch, tags=tags):
                self.events.clear()
                observed = self.exercise(branch=branch, tags=tags, expected_rc=1)
                self.assertEqual(observed["alerts"],
                                 [f"live tree on branch {branch}, not main or a stable release"])


class LockAndStartTests(RunnerSandbox):
    def quiet_main(self, **patches):
        def fake_git(*args, **kwargs):
            if args[0] == "tag":
                return subprocess.CompletedProcess(args, 0, "", "")
            return subprocess.CompletedProcess(args, 0, "main\n" if "--abbrev-ref" in args else "old\n", "")

        def reapply(active, report, queue):
            self.events.append("reapply")
            report["patches"].append({"id": "u", "state": "applied", "effect": "gateway"})

        defaults = {"git": fake_git, "gateway_identity": lambda: None,
                    "load_queue": lambda: {"patches": []}, "stash_shas": lambda: [],
                    "porcelain": lambda: [], "new_receipts": lambda since: [], "reapply": reapply,
                    "desktop_snapshot": lambda: None}
        defaults.update(patches)
        with contextlib.ExitStack() as stack:
            for name, value in defaults.items():
                stack.enter_context(patch.object(runner, name, side_effect=value))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            return runner.main()

    def test_the_lock_spans_the_update_and_the_restart(self):
        held = []

        def check_lock(argv, **kwargs):
            with (self.queue / runner.LOCK_NAME).open("a") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
            return self.fake_subprocess(argv, **kwargs)

        self.spawn.side_effect = check_lock
        self.assertEqual(self.quiet_main(), 0)
        self.assertEqual(self.events, ["update", "reapply", "restart"])
        self.assertEqual(held, [True, True])

    def test_no_gateway_delta_means_no_restart(self):
        with patch.object(runner, "gateway_restart_needed", return_value=False):
            self.assertEqual(self.quiet_main(), 0)
        self.assertEqual(self.events, ["update", "reapply"])

    def test_busy_lock_leaves_a_skipped_report_without_update(self):
        with open(self.queue / runner.LOCK_NAME, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.quiet_main(), 1)
        self.assertEqual(self.latest()["state"], "skipped")
        self.assertEqual(self.latest()["alerts"], ["another run holds the lock"])
        self.spawn.assert_not_called()

    def test_early_report_does_not_reuse_another_writer_temp_file(self):
        pending = self.reports / "latest.json.tmp"
        pending.write_text("other writer bytes")
        with open(self.queue / runner.LOCK_NAME, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.quiet_main()
        self.assertEqual(pending.read_text(), "other writer bytes")
        self.assertEqual(self.latest()["state"], "skipped")
        self.assertEqual([p.name for p in self.reports.glob(".latest-*")], [])

    def test_unreadable_queue_skips_the_update_and_says_why(self):
        def broken():
            raise ValueError("queue.json must hold an object with a 'patches' list")
        self.assertEqual(self.quiet_main(load_queue=broken), 1)
        self.assertEqual(self.latest()["state"], "skipped")
        self.assertIn("queue unreadable", self.latest()["alerts"][0])
        self.spawn.assert_not_called()

    def test_real_queue_file_outside_patches_is_refused_before_any_change(self):
        (self.queue / "queue.json").write_text(json.dumps(
            {"schema": 1, "patches": [{"id": "u", "file": "../elsewhere.patch", "status": "active"}]}))
        with patch.object(runner, "git", side_effect=AssertionError("git must not run")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(runner.main(), 1)
        self.assertIn("file outside patches/", self.latest()["alerts"][0])
        self.spawn.assert_not_called()

    def test_missing_queue_directory_leaves_a_skipped_report(self):
        with patch.object(runner, "QUEUE_DIR", self.home / "absent"):
            self.assertEqual(self.quiet_main(), 1)
        self.assertEqual(self.latest()["state"], "skipped")
        self.assertIn("queue directory unusable", self.latest()["alerts"][0])
        self.spawn.assert_not_called()

    def test_restart_command_that_cannot_start_is_an_alert_not_a_crash(self):
        def run(argv, **kwargs):
            if argv == runner.RESTART_CMD:
                raise FileNotFoundError(2, "No such file or directory", argv[0])
            return self.fake_subprocess(argv, **kwargs)
        self.spawn.side_effect = run
        self.assertEqual(self.quiet_main(), 1)
        alerts = self.latest()["alerts"]
        self.assertEqual(len(alerts), 1)
        self.assertTrue(alerts[0].startswith("gateway restart failed: FileNotFoundError"), alerts)

    def test_failed_restart_is_an_alert(self):
        def run(argv, **kwargs):
            if argv == runner.RESTART_CMD:
                return subprocess.CompletedProcess(argv, 3, "", "gateway not installed")
            return self.fake_subprocess(argv, **kwargs)
        self.spawn.side_effect = run
        self.assertEqual(self.quiet_main(), 1)
        self.assertEqual(self.latest()["alerts"], ["gateway restart failed (rc=3)"])
        self.assertIn("gateway not installed", self.latest()["restart_tail"])

    def test_failed_native_update_and_receipt_are_alerts(self):
        def run(argv, **kwargs):
            if argv == runner.UPDATE_CMD:
                self.events.append("update")
                return subprocess.CompletedProcess(argv, 1, "", "")
            return self.fake_subprocess(argv, **kwargs)
        self.spawn.side_effect = run
        receipts = lambda since: [{"file": "update_1.json", "outcome": "failed",
                                   "stop_reason": "network", "user_action": None}]
        self.assertEqual(self.quiet_main(new_receipts=receipts), 1)
        self.assertEqual(self.latest()["alerts"],
                         ["native update rc=1", "receipt update_1.json: failed (network)"])
        self.assertIn("reapply", self.events)  # the units still come back


class JudgeTests(unittest.TestCase):
    def judged(self, **patch_fields):
        report = {"branch": "main", "release_tag": "", "alerts": [], "notices": [],
                  "patches": [{"id": "u", "effect": "gateway", **patch_fields}]}
        runner.judge(report)
        return report["alerts"], report["notices"]

    def test_absorbed_unit_is_a_notice_not_an_alert(self):
        self.assertEqual(self.judged(state="absorbed"),
                         ([], ["unit u absorbed upstream: retired from the queue"]))

    def test_unit_left_in_the_tree_says_so(self):
        alerts, _ = self.judged(state="rejected_tests", left_in_tree=True)
        self.assertEqual(alerts, ["unit u set aside: rejected_tests (still in the tree: taking it off failed)"])

    def test_untested_unit_alerts_unless_it_declares_no_tests(self):
        self.assertEqual(self.judged(state="applied", tests="untested", tests_tail=runner.NO_TESTS), ([], []))
        alerts, _ = self.judged(state="applied", tests="untested", tests_tail="test runner unavailable: x")
        self.assertEqual(alerts, ["unit u applied without tests (test runner unavailable: x)"])


if __name__ == "__main__":
    unittest.main()
