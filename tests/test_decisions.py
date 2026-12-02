"""Pure decisions: when to restart the gateway, when to retire a unit. No process runs."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from support import runner

OLD = {"pid": 10, "start_time": 100}
NEW = {"pid": 11, "start_time": 200}


def report(state="applied", before=OLD, after=OLD, retained=False, in_head=False, changed=False):
    return {"head_before": "old", "head_after": "new" if changed else "old", "update_rc": 0,
            "gateway_identity_before": before, "gateway_identity_after": after,
            "unapplied": ["u"] if retained else [], "in_head_before": ["u"] if in_head else [],
            "patches": [{"id": "u", "effect": "gateway", "state": state}]}


class RestartDecisionTests(unittest.TestCase):
    needed = staticmethod(runner.gateway_restart_needed)

    def test_same_process_new_unit_needs_a_restart(self):
        self.assertTrue(self.needed(report()))

    def test_same_process_unit_it_already_served_needs_none(self):
        for rc in (0, 1, "timeout"):
            r = report(retained=True)
            r["update_rc"] = rc
            self.assertFalse(self.needed(r))

    def test_unit_already_in_head_is_not_a_new_delta(self):
        self.assertFalse(self.needed(report("already_applied", in_head=True)))

    def test_process_replaced_by_the_update_then_unit_reapplied_needs_a_restart(self):
        self.assertTrue(self.needed(report(after=NEW, retained=True)))

    def test_process_replaced_and_unit_already_in_its_code_needs_none(self):
        self.assertFalse(self.needed(report("already_applied", after=NEW)))

    def test_absorbed_unit_is_not_a_local_delta(self):
        self.assertFalse(self.needed(report("absorbed", after=NEW, changed=True)))

    def test_reused_pid_with_a_new_start_time_is_a_new_process(self):
        self.assertTrue(self.needed(report(after={"pid": 10, "start_time": 200}, retained=True)))

    def test_new_head_served_by_the_same_process_needs_a_restart(self):
        r = report(changed=True)
        r["patches"] = []
        self.assertTrue(self.needed(r))

    def test_unknown_identity_never_proves_the_unit_is_served(self):
        self.assertTrue(self.needed(report(before=None, after=None)))
        for rc in (0, 1, "timeout"):
            r = report(before=None, after=None, retained=True)
            r["update_rc"] = rc
            self.assertTrue(self.needed(r))

    def test_units_without_gateway_effect_never_need_one(self):
        r = report()
        r["patches"][0]["effect"] = "tests"
        self.assertFalse(self.needed(r))
        r = report(before=None, after=None)
        r["patches"][0]["effect"] = "tests"
        self.assertFalse(self.needed(r))

    def test_unit_removed_from_what_the_process_serves_needs_a_restart(self):
        self.assertTrue(self.needed(report("conflict", retained=True)))

    def test_version_adopted_this_run_is_new_code_for_the_running_process(self):
        r = report(retained=True)
        r["patches"][0]["file"] = "patches/101-ahead.patch"
        self.assertTrue(self.needed(r))


class PendingAdoptionTests(unittest.TestCase):
    """A unit recorded as unserved by a given process: positive evidence, never a daily restart."""

    def report(self):
        identity = {"pid": 1300, "start_time": 179311930029}
        return {"gateway_identity_before": identity, "gateway_identity_after": dict(identity),
                "head_before": "same-head", "head_after": "same-head",
                "unapplied": ["fixture"], "in_head_before": [],
                "patches": [{"id": "fixture", "effect": "gateway", "state": "applied"}],
                "gateway_adoption_pending": {"fixture": dict(identity)}}

    def test_in_the_tree_before_the_update_does_not_mean_loaded_by_that_process(self):
        self.assertTrue(runner.gateway_restart_needed(self.report()))

    def test_another_process_does_not_restart_forever_for_an_old_marker(self):
        data = self.report()
        identity = {"pid": 2000, "start_time": 179320000000}
        data.update(gateway_identity_before=identity, gateway_identity_after=dict(identity))
        self.assertFalse(runner.gateway_restart_needed(data))

    def test_rejected_unit_does_not_restart_for_its_marker(self):
        data = self.report()
        data["patches"][0]["state"] = "rejected_tests"
        self.assertFalse(runner.gateway_restart_needed(data))

    def test_no_marker_manufactures_no_restart(self):
        data = self.report()
        data.pop("gateway_adoption_pending")
        self.assertFalse(runner.gateway_restart_needed(data))

    def test_markers_come_from_active_gateway_units_only(self):
        mark = {"pid": 1300, "start_time": 179311930029}
        entries = [
            {"id": "yes", "status": "active", "effect": "gateway", "known_unserved_identity": dict(mark)},
            {"id": "default-effect", "status": "active", "known_unserved_identity": dict(mark)},
            {"id": "tests", "status": "active", "effect": "tests", "known_unserved_identity": dict(mark)},
            {"id": "retired", "status": "retired", "effect": "gateway", "known_unserved_identity": dict(mark)},
            {"id": "incomplete", "status": "active", "effect": "gateway", "known_unserved_identity": {"pid": 1}},
            {"id": "unknown", "status": "active", "effect": "gateway"},
        ]
        self.assertEqual(runner.pending_gateway_adoption(entries), {"yes": mark, "default-effect": mark})


class RetirementTests(unittest.TestCase):
    """A unit leaves the queue only when its code is proven upstream."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.queue_dir = Path(temp.name)

    def reapply(self, entry, ancestry_code, apply_ok=True):
        report = {"head_after": "the-new-head", "patches": []}
        with patch.object(runner, "QUEUE_DIR", self.queue_dir), \
                patch.object(runner, "apply_ok", return_value=apply_ok), \
                patch.object(runner, "git", return_value=subprocess.CompletedProcess([], ancestry_code, "", "")) as git, \
                patch.object(runner, "save_queue") as save:
            queue = {"patches": [entry]}
            runner.reapply([entry], report, queue)
        save.assert_called_once_with(queue)
        return report, git

    def test_local_head_or_unknown_upstream_keeps_the_unit(self):
        for code in (1, 128):
            with self.subTest(ancestry_code=code):
                entry = {"id": "u", "file": "patches/u.patch", "status": "active"}
                report, _ = self.reapply(entry, code)
                self.assertEqual(entry["status"], "active")
                self.assertEqual(report["patches"][0]["state"], "already_applied")
                self.assertIs(report["patches"][0]["retained_local_head"], True)

    def test_head_proven_upstream_retires_the_unit(self):
        entry = {"id": "u", "file": "patches/u.patch", "status": "active"}
        report, git = self.reapply(entry, 0)
        self.assertEqual(entry["status"], "retired")
        self.assertEqual(entry["retired_head"], "the-new-head")
        self.assertEqual(report["patches"][0]["state"], "absorbed")
        git.assert_called_once_with("merge-base", "--is-ancestor", "the-new-head", "origin/main")

    def test_unit_missing_from_head_takes_the_apply_path(self):
        entry = {"id": "u", "file": "patches/u.patch", "status": "active", "tests": ["t.py"]}
        report = {"head_after": "the-new-head", "patches": []}
        with patch.object(runner, "QUEUE_DIR", self.queue_dir), \
                patch.object(runner, "apply_ok", side_effect=[False, True]), \
                patch.object(runner, "apply", return_value=True), \
                patch.object(runner, "run_tests", return_value=("pass", "=== Summary: fixture ===")), \
                patch.object(runner, "git") as git, patch.object(runner, "save_queue"):
            runner.reapply([entry], report, {"patches": [entry]})
        self.assertEqual(report["patches"][0]["state"], "applied")
        self.assertEqual(entry["status"], "active")
        git.assert_not_called()


if __name__ == "__main__":
    unittest.main()
