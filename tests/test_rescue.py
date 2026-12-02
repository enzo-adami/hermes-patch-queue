"""Restoration after a failure or a stop, and how test runs are judged. All processes are fakes;
no signal is sent to any process: the handlers are called directly."""
import contextlib
import io
import signal
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from support import RunnerSandbox, runner

IDENTITY = {"pid": 4242, "start_time": 1000}
SUMMARY_PASS = "=== Summary: 1 files, 1 tests passed, 0 failed (100% complete) in 1s ===\n"


class RescueTests(RunnerSandbox):
    def setUp(self):
        super().setUp()
        self.entries = [{"id": name, "file": f"patches/{name}.patch", "status": "active",
                         "effect": "gateway", "tests": [f"t_{name}.py"]} for name in ("a", "b", "c")]
        self.in_tree = {"a.patch", "b.patch", "c.patch"}  # applied before the run
        self.git_failure = None
        self.tests_hook = None

    def apply_ok(self, patch_path, *flags):
        name = Path(patch_path).name
        if "--cached" in flags:
            if self.git_failure == name and "update" in self.events:
                raise subprocess.TimeoutExpired("git", 300)
            return False
        return (name in self.in_tree) if "-R" in flags else (name not in self.in_tree)

    def apply(self, patch_path, *flags):
        name = Path(patch_path).name
        (self.in_tree.discard if "-R" in flags else self.in_tree.add)(name)
        return True

    def run_tests(self, tests):
        if self.tests_hook:
            self.tests_hook(tests)
        return "pass", "=== Summary: fixture ==="

    def run_main(self):
        def fake_git(*args, **kwargs):
            value = "main\n" if "--abbrev-ref" in args else "before\n"
            return subprocess.CompletedProcess(args, 0, value, "")
        with patch.object(runner, "git", side_effect=fake_git), \
                patch.object(runner, "gateway_identity", return_value=dict(IDENTITY)), \
                patch.object(runner, "load_queue", return_value={"patches": self.entries}), \
                patch.object(runner, "stash_shas", return_value=[]), \
                patch.object(runner, "porcelain", return_value=[]), \
                patch.object(runner, "new_receipts", return_value=[]), \
                patch.object(runner, "desktop_snapshot", return_value=None), \
                patch.object(runner, "apply_ok", side_effect=self.apply_ok), \
                patch.object(runner, "apply", side_effect=self.apply), \
                patch.object(runner, "run_tests", side_effect=self.run_tests), \
                patch.object(runner, "save_queue"), \
                contextlib.redirect_stdout(io.StringIO()):
            return runner.main()

    def states(self):
        return {p["id"]: p["state"] for p in self.latest()["patches"]}

    def test_failure_during_reapply_sets_aside_only_the_failing_unit(self):
        self.git_failure = "b.patch"
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.states(), {"a": "applied", "b": "rescue_failed", "c": "applied"})
        self.assertEqual(self.in_tree, {"a.patch", "c.patch"})
        self.assertIn("unit b set aside: rescue_failed", self.latest()["alerts"])

    def test_stop_during_reapply_restores_the_rest_without_restart(self):
        seen = []

        def stop_once(tests):
            if tests == ["t_b.py"] and not seen:
                seen.append(tests)
                raise KeyboardInterrupt("signal SIGTERM")
        self.tests_hook = stop_once
        with self.assertRaises(KeyboardInterrupt):
            self.run_main()
        self.assertEqual(self.states(), {"a": "applied", "b": "already_applied", "c": "applied"})
        self.assertEqual(self.in_tree, {"a.patch", "b.patch", "c.patch"})
        self.assertTrue(self.latest()["interrupted"])
        self.assertNotIn("restart", self.events)
        self.assertNotIn("restart_rc", self.latest())

    def signal_table(self, start):
        handlers = dict(start)

        def install(sig, handler):
            previous, handlers[sig] = handlers[sig], handler
            return previous
        return handlers, install

    def test_sigterm_during_the_update_restores_units_and_handlers_then_propagates(self):
        old_int, old_term = object(), object()
        handlers, install = self.signal_table({signal.SIGINT: old_int, signal.SIGTERM: old_term})

        def update(argv, **kwargs):
            if argv == runner.UPDATE_CMD:
                self.events.append("update")
                self.assertIsNot(handlers[signal.SIGTERM], old_term)
                handlers[signal.SIGTERM](signal.SIGTERM, None)
                raise AssertionError("the handler must propagate")
            return self.fake_subprocess(argv, **kwargs)
        self.spawn.side_effect = update
        with patch.object(runner.signal, "getsignal", side_effect=lambda sig: handlers[sig]), \
                patch.object(runner.signal, "signal", side_effect=install):
            with self.assertRaises(KeyboardInterrupt):
                self.run_main()
        self.assertEqual(self.events, ["update"])
        self.assertEqual(self.states(), {"a": "applied", "b": "applied", "c": "applied"})
        self.assertEqual(handlers, {signal.SIGINT: old_int, signal.SIGTERM: old_term})
        self.assertTrue(self.latest()["interrupted"])
        self.assertNotIn("restart_rc", self.latest())

    def test_repeated_stop_request_does_not_cut_the_restoration(self):
        handlers, install = self.signal_table({signal.SIGINT: signal.SIG_DFL, signal.SIGTERM: signal.SIG_DFL})

        def update(argv, **kwargs):
            if argv == runner.UPDATE_CMD:
                self.events.append("update")
                handlers[signal.SIGTERM](signal.SIGTERM, None)
                raise AssertionError("the first stop request must propagate")
            return self.fake_subprocess(argv, **kwargs)
        self.spawn.side_effect = update
        repeats = []
        self.tests_hook = lambda tests: repeats.append(handlers[signal.SIGTERM](signal.SIGTERM, None))
        with patch.object(runner.signal, "getsignal", side_effect=lambda sig: handlers[sig]), \
                patch.object(runner.signal, "signal", side_effect=install):
            with self.assertRaises(KeyboardInterrupt):
                self.run_main()
        self.assertEqual(repeats, [None, None, None])
        self.assertEqual(self.states(), {"a": "applied", "b": "applied", "c": "applied"})
        self.assertEqual(handlers, {signal.SIGINT: signal.SIG_DFL, signal.SIGTERM: signal.SIG_DFL})


class TestRunJudgementTests(RunnerSandbox):
    def verdict(self, *outputs, test_python=""):
        results = [subprocess.CompletedProcess([], rc, text, "") for rc, text in outputs]
        self.spawn.side_effect = results if len(results) > 1 else None
        self.spawn.return_value = results[0]
        with patch.object(runner, "TEST_PYTHON", test_python):
            return runner.run_tests(["fixture.py"])

    def kept_logs(self):
        return sorted(self.reports.glob("tests_*.log"))

    def test_no_declared_tests_is_untested_without_running_anything(self):
        self.assertEqual(runner.run_tests([]), ("untested", runner.NO_TESTS))
        self.spawn.assert_not_called()

    def test_missing_summary_gets_one_more_try_and_keeps_the_second_verdict(self):
        verdict, _ = self.verdict((1, "cause: HTTP 504\n"), (0, SUMMARY_PASS))
        self.assertEqual(verdict, "pass")
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(self.kept_logs(), [])

    def test_a_real_verdict_is_never_retried(self):
        verdict, _ = self.verdict((1, "=== Summary: 0 passed, 1 failed ===\nFAILED fixture.py::case\n"))
        self.assertEqual(verdict, "fail")
        self.assertEqual(self.spawn.call_count, 1)

    def test_two_runs_without_summary_stay_untested_with_one_log(self):
        verdict, details = self.verdict((2, "launcher interrupted\n"))
        self.assertEqual(verdict, "untested")
        self.assertTrue(details.startswith("runner printed no summary:"))
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(len(self.kept_logs()), 1)

    def test_plain_pytest_interpreter_is_not_retried(self):
        verdict, _ = self.verdict((3, "internal error\n"), test_python="/fixture/python")
        self.assertEqual(verdict, "untested")
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(self.spawn.call_args.args[0][:3], ["/fixture/python", "-m", "pytest"])

    def test_plain_pytest_exit_codes(self):
        for rc, expected in ((0, "pass"), (1, "fail"), (5, "untested")):
            with self.subTest(rc=rc):
                self.assertEqual(self.verdict((rc, "output\n"), test_python="/fixture/python")[0], expected)

    def test_launcher_that_cannot_start_is_untested(self):
        self.spawn.side_effect = FileNotFoundError(2, "No such file or directory")
        with patch.object(runner, "TEST_PYTHON", ""):
            verdict, details = runner.run_tests(["fixture.py"])
        self.assertEqual(verdict, "untested")
        self.assertTrue(details.startswith("test runner unavailable:"))

    def test_timeout_is_a_failure(self):
        self.spawn.side_effect = subprocess.TimeoutExpired("tests", runner.TEST_TIMEOUT)
        self.assertEqual(runner.run_tests(["fixture.py"]), ("fail", f"timeout {runner.TEST_TIMEOUT}s"))

    def test_failure_ids_are_kept_next_to_the_summary(self):
        verdict, details = self.verdict(
            (1, "FAILED fixture.py::bad\nERROR fixture.py::setup\n=== Summary: 0 passed, 1 failed, 1 error ===\n"))
        self.assertEqual(verdict, "fail")
        for line in ("FAILED fixture.py::bad", "ERROR fixture.py::setup", "=== Summary"):
            self.assertIn(line, details)

    def test_no_summary_keeps_every_failure_id_and_invents_no_verdict(self):
        ids = ["FAILED fixture.py::case" + str(i) for i in range(12)]
        verdict, details = self.verdict((2, "\n".join(ids + ["launcher interrupted", "no result"])))
        self.assertEqual(verdict, "untested")
        for case in ids:
            self.assertIn(case, details)

    def test_plain_pytest_keeps_every_failure_id_too(self):
        ids = ["FAILED fixture.py::case" + str(i) for i in range(12)]
        verdict, details = self.verdict((1, "\n".join(ids + ["1 failed", "footer", "end"])),
                                        test_python="fixture-python")
        self.assertEqual(verdict, "fail")
        for case in ids:
            self.assertIn(case, details)

    def test_failed_run_keeps_its_whole_output_next_to_the_reports(self):
        verdict, details = self.verdict((1, "Traceback (most recent call last):\nRuntimeError: fixture cause\n"
                                            "FAILED fixture.py::bad\n=== Summary: 0 passed, 1 failed ===\n"))
        self.assertEqual(verdict, "fail")
        kept = self.kept_logs()
        self.assertEqual(len(kept), 1)
        self.assertIn("RuntimeError: fixture cause", kept[0].read_text())
        self.assertIn(f"full output: {kept[0]}", details)

    def test_a_pass_keeps_no_output_and_an_unjudged_run_keeps_it(self):
        verdict, details = self.verdict((0, "=== Summary: 1 passed ===\n"))
        self.assertEqual(verdict, "pass")
        self.assertEqual(self.kept_logs(), [])
        self.assertNotIn("full output", details)
        verdict, details = self.verdict((2, "launcher interrupted\n"))
        self.assertEqual(verdict, "untested")
        kept = self.kept_logs()
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_text(), "launcher interrupted\n")
        self.assertIn("full output:", details)

    def test_test_environment_is_pinned(self):
        self.verdict((0, SUMMARY_PASS))
        env = self.spawn.call_args.kwargs["env"]
        self.assertEqual((env["TZ"], env["LANG"], env["PYTHONHASHSEED"]), ("UTC", "C.UTF-8", "0"))
        self.assertNotIn("HERMES_PYTHON", env)
        self.assertEqual(self.spawn.call_args.kwargs["cwd"], str(self.live))


if __name__ == "__main__":
    unittest.main()
