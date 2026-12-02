"""Versions ported ahead ("alternatives"): the run takes the first version that applies and passes.

Why: when upstream rewrites the lines a patch touches, the rebased fix cannot wait in the queue,
because it does not apply to the version still installed. With a version ported ahead, the run
that receives the new upstream takes it by itself.

Every git operation, test run and lifecycle step is a fake; no real process runs.
"""
import contextlib
import hashlib
import io
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from support import RunnerSandbox, runner

IDENTITY = {"pid": 4242, "start_time": 1000}
OLD, NEW = "patches/u-old.patch", "patches/u-new.patch"
OLD_BYTES, NEW_BYTES = b"the unit patch\n", b"version ported ahead\n"


def digest(data):
    return hashlib.sha256(data).hexdigest()


class VersionsTests(RunnerSandbox):
    def setUp(self):
        super().setUp()
        (self.queue / "patches").mkdir()
        (self.queue / OLD).write_bytes(OLD_BYTES)
        (self.queue / NEW).write_bytes(NEW_BYTES)
        self.unit = {"id": "u", "file": OLD, "alternatives": [NEW], "status": "active",
                     "effect": "gateway", "tests": ["t_u.py"],
                     "patch_sha256": digest(OLD_BYTES), "source_sha256": "registered-from-another-source"}
        self.other = {"id": "v", "file": "patches/v.patch", "status": "active",
                      "effect": "gateway", "tests": ["t_v.py"]}
        self.in_tree = {"u-old.patch", "v.patch"}   # placed by the previous run
        self.fits = {"u-old.patch", "v.patch"}      # what the updated tree accepts
        self.red = set()                            # versions whose tests fail once placed
        self.stuck = set()                          # versions git cannot take back off the tree
        self.twins = set()                          # versions giving the same lines
        self.fits_head_before = set()               # versions whose starting lines are HEAD's, before the update
        self.fits_head_after = set()                # ... and after it
        self.in_head_after = set()                  # versions the updated HEAD already contains
        self.interrupt = []                         # what the unit's test run raises, once each
        self.removed = []                           # what the run took off the tree, in order

    def updated(self):
        return "update" in self.events

    def sitting(self, name):
        return name in self.in_tree or (name in self.twins and bool(self.twins & self.in_tree))

    def apply_ok(self, patch_path, *flags):
        name = Path(patch_path).name
        if "--cached" in flags and "-R" in flags:
            return self.updated() and name in self.in_head_after
        if "--cached" in flags:
            return name in (self.fits_head_after if self.updated() else self.fits_head_before)
        if "-R" in flags:
            return self.sitting(name)
        return name in self.fits and not self.sitting(name)

    def apply(self, patch_path, *flags):
        name = Path(patch_path).name
        if "-R" not in flags:
            self.in_tree.add(name)
        elif name in self.stuck:
            return False
        else:
            self.removed.append(name)
            self.in_tree -= self.twins if name in self.twins else {name}
        return True

    def run_tests(self, tests):
        if tests == ["t_u.py"] and self.interrupt:
            raise self.interrupt.pop()
        if tests == ["t_u.py"] and self.in_tree & self.red:
            return "fail", "1 failed"
        return "pass", "=== Summary: fixture ==="

    def night(self, queue=None):
        def fake_git(*args, **kwargs):
            value = "main\n" if "--abbrev-ref" in args else "before\n"
            return subprocess.CompletedProcess(args, 0, value, "")
        with contextlib.ExitStack() as stack:
            for name, value in (("git", fake_git), ("apply_ok", self.apply_ok), ("apply", self.apply),
                                ("run_tests", self.run_tests)):
                stack.enter_context(patch.object(runner, name, side_effect=value))
            for name, value in (("gateway_identity", dict(IDENTITY)), ("stash_shas", []), ("porcelain", []),
                                ("new_receipts", []), ("desktop_snapshot", None)):
                stack.enter_context(patch.object(runner, name, return_value=value))
            if queue is not None:
                stack.enter_context(patch.object(runner, "load_queue", return_value=queue))
                self.save_queue = stack.enter_context(patch.object(runner, "save_queue"))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            return runner.main()

    def run_main(self):
        return self.night({"patches": [self.unit, self.other]})

    def result(self, unit="u"):
        return next(p for p in self.latest()["patches"] if p["id"] == unit)

    def trail(self):
        return [(v["file"], v["state"]) for v in self.result()["versions"]]

    def test_ordinary_run_keeps_the_unit_own_patch(self):
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.latest()["alerts"], [])
        self.assertEqual(self.result()["state"], "applied")
        self.assertEqual(self.trail(), [(OLD, "applied")])
        self.assertNotIn("file", self.result())
        self.assertEqual((self.unit["file"], self.unit["alternatives"]), (OLD, [NEW]))
        self.assertNotIn("adopted_version", self.unit)
        self.assertEqual(self.unit["patch_sha256"], digest(OLD_BYTES))
        self.assertEqual(self.in_tree, {"u-old.patch", "v.patch"})
        self.assertNotIn("restart", self.events)  # same code as the running gateway loaded

    def test_release_run_takes_the_version_ported_ahead(self):
        self.fits = {"u-new.patch", "v.patch"}  # upstream rewrote the lines the old patch touched
        self.assertEqual(self.run_main(), 0)
        report = self.latest()
        self.assertEqual(report["alerts"], [])
        self.assertIn("u", report["unapplied"])
        self.assertEqual(self.result()["state"], "applied")
        self.assertEqual(self.result()["file"], NEW)
        self.assertEqual(self.trail(), [(OLD, "conflict"), (NEW, "applied")])
        self.assertEqual(self.in_tree, {"u-new.patch", "v.patch"})
        self.assertEqual((self.unit["file"], self.unit["alternatives"]), (NEW, [OLD]))
        self.assertEqual(self.unit["adopted_version"]["from"], OLD)
        self.assertEqual(self.unit["adopted_version"]["sha256"], digest(NEW_BYTES))
        self.assertEqual(self.unit["status"], "active")
        self.save_queue.assert_called()

    def test_adoption_moves_a_digest_that_followed_the_patch_and_leaves_any_other(self):
        self.unit["sha256"] = digest(OLD_BYTES)
        self.unit["review"] = {"patch_sha256": digest(OLD_BYTES)}  # record of a past review
        self.fits = {"u-new.patch", "v.patch"}
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.unit["patch_sha256"], digest(NEW_BYTES))
        self.assertEqual(self.unit["sha256"], digest(NEW_BYTES))
        self.assertEqual(self.unit["source_sha256"], "registered-from-another-source")
        self.assertEqual(self.unit["review"], {"patch_sha256": digest(OLD_BYTES)})

    def test_adopted_version_is_served_only_after_a_gateway_restart(self):
        self.fits = {"u-new.patch", "v.patch"}
        self.assertEqual(self.run_main(), 0)
        self.assertTrue(self.latest()["restart_needed"])  # same head, same process: only the adoption asks
        self.assertEqual(self.events, ["update", "restart"])

    def test_run_after_adoption_removes_and_places_the_adopted_version(self):
        self.unit.update(file=NEW, alternatives=[OLD])
        self.in_tree = {"u-new.patch", "v.patch"}
        self.fits = {"u-new.patch", "v.patch"}
        self.assertEqual(self.run_main(), 0)
        self.assertIn("u", self.latest()["unapplied"])
        self.assertEqual(self.latest()["absent_before"], [])
        self.assertEqual(self.result()["state"], "applied")
        self.assertNotIn("file", self.result())
        self.assertEqual((self.unit["file"], self.unit["alternatives"]), (NEW, [OLD]))
        self.assertEqual(self.in_tree, {"u-new.patch", "v.patch"})
        self.assertNotIn("restart", self.events)

    def test_version_found_in_the_tree_is_removed_whatever_the_queue_names(self):
        self.in_tree = {"u-new.patch", "v.patch"}  # e.g. queue.json restored from a backup
        self.fits = {"u-new.patch", "v.patch"}
        self.assertEqual(self.run_main(), 0)
        self.assertIn("u", self.latest()["unapplied"])
        self.assertEqual(self.latest()["absent_before"], [])
        self.assertEqual(self.unit["file"], NEW)
        self.assertEqual(self.in_tree, {"u-new.patch", "v.patch"})

    def test_of_two_versions_with_the_same_result_the_one_fitting_head_comes_off(self):
        # Same lines once placed, other lines replaced: taking the wrong one off leaves the tree dirty.
        self.twins = {"u-old.patch", "u-new.patch"}
        self.in_tree = {"u-new.patch", "v.patch"}  # the queue names the old one, the tree carries the new one
        self.fits_head_before = self.fits_head_after = {"u-new.patch"}
        self.fits = {"u-new.patch", "v.patch"}
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.removed, ["v.patch", "u-new.patch"])
        self.assertEqual(self.latest()["alerts"], [])
        self.assertEqual(self.unit["file"], NEW)

    def test_no_version_fits_reports_the_unit_own_conflict_and_keeps_the_rest(self):
        self.fits = {"v.patch"}
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.latest()["alerts"], ["unit u set aside: conflict"])
        self.assertEqual(self.trail(), [(OLD, "conflict"), (NEW, "conflict")])
        self.assertEqual(self.result("v")["state"], "applied")
        self.assertEqual((self.unit["file"], self.unit["alternatives"]), (OLD, [NEW]))
        self.assertEqual(self.unit["patch_sha256"], digest(OLD_BYTES))
        self.assertEqual(self.in_tree, {"v.patch"})

    def test_version_ahead_takes_over_when_the_unit_patch_fails_its_tests(self):
        self.fits = {"u-old.patch", "u-new.patch", "v.patch"}  # still applies, no longer behaves
        self.red = {"u-old.patch"}
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.latest()["alerts"], [])
        self.assertEqual(self.trail(), [(OLD, "rejected_tests"), (NEW, "applied")])
        self.assertEqual(self.result()["versions"][0]["tests_tail"], "1 failed")
        self.assertEqual(self.unit["file"], NEW)
        self.assertEqual(self.in_tree, {"u-new.patch", "v.patch"})
        self.assertIn("restart", self.events)

    def test_version_ahead_failing_its_tests_is_removed_and_not_adopted(self):
        self.fits = {"u-new.patch", "v.patch"}
        self.red = {"u-new.patch"}
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.latest()["alerts"], ["unit u set aside: conflict"])
        self.assertEqual(self.trail(), [(OLD, "conflict"), (NEW, "rejected_tests")])
        self.assertEqual(self.result()["versions"][1]["tests_tail"], "1 failed")  # why the version ahead fell
        self.assertEqual((self.unit["file"], self.unit["alternatives"]), (OLD, [NEW]))
        self.assertNotIn("adopted_version", self.unit)
        self.assertEqual(self.in_tree, {"v.patch"})

    def test_failing_version_left_in_the_tree_stops_the_other_versions(self):
        self.in_tree = {"v.patch"}
        self.fits = {"u-old.patch", "u-new.patch", "v.patch"}
        self.red = {"u-old.patch"}
        self.stuck = {"u-old.patch"}  # its tests fail and git cannot take it back off
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.latest()["alerts"],
                         ["unit u set aside: rejected_tests (still in the tree: taking it off failed)"])
        self.assertEqual(self.trail(), [(OLD, "rejected_tests")])  # nothing is tried on top of it
        self.assertTrue(self.result()["left_in_tree"])
        self.assertEqual(self.unit["file"], OLD)
        self.assertEqual(self.in_tree, {"u-old.patch", "v.patch"})

    def test_version_ahead_the_new_head_already_contains_retires_the_unit(self):
        self.fits = {"v.patch"}
        self.in_head_after = {"u-new.patch"}
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.latest()["alerts"], [])
        self.assertEqual(self.latest()["notices"], ["unit u absorbed upstream: retired from the queue"])
        self.assertEqual(self.trail(), [(OLD, "conflict"), (NEW, "absorbed")])
        self.assertEqual((self.unit["status"], self.unit["file"]), ("retired", OLD))
        self.assertNotIn("adopted_version", self.unit)

    def interrupted_run(self):
        self.fits = {"u-new.patch", "v.patch"}
        self.interrupt = [RuntimeError("test run cut")]  # while the version ahead is being tested
        self.assertEqual(self.run_main(), 1)
        alerts = self.latest()["alerts"]
        self.assertEqual(len(alerts), 1, alerts)
        self.assertTrue(alerts[0].startswith("run failed during reapply"), alerts)
        self.assertEqual(self.result("v")["state"], "applied")  # the rest of the queue is back
        self.assertEqual(self.result()["state"], "already_applied")
        self.assertEqual((self.unit["file"], self.unit["alternatives"]), (NEW, [OLD]))  # what the tree carries
        self.assertEqual(self.in_tree, {"u-new.patch", "v.patch"})
        self.save_queue.assert_called()

    def test_rescue_after_an_interrupted_run_names_the_version_the_tree_carries(self):
        self.interrupted_run()

    def test_rescue_tells_apart_two_versions_with_the_same_result(self):
        self.twins = {"u-old.patch", "u-new.patch"}
        self.fits_head_before, self.fits_head_after = {"u-old.patch"}, {"u-new.patch"}
        self.interrupted_run()
        self.assertEqual(self.removed, ["v.patch", "u-old.patch"])

    def test_unit_without_versions_ahead_behaves_as_before(self):
        del self.unit["alternatives"]
        self.fits = {"v.patch"}
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.latest()["alerts"], ["unit u set aside: conflict"])
        self.assertNotIn("versions", self.result())
        self.assertNotIn("versions", self.result("v"))
        self.assertEqual(self.unit["file"], OLD)
        self.assertNotIn("alternatives", self.unit)

    def test_badly_written_versions_never_stop_the_run(self):
        for written in (7, True, {"patches/u-new.patch": 1}):
            with self.subTest(alternatives=written):
                self.unit["alternatives"] = written
                self.in_tree = {"u-old.patch", "v.patch"}
                self.fits = {"u-new.patch", "v.patch"}
                self.events.clear()
                self.assertEqual(self.run_main(), 1)
                self.assertEqual(self.latest()["alerts"], ["unit u set aside: conflict"])  # no run failure
                self.assertIn("update", self.events)  # the native update still ran
                self.assertEqual(self.result("v")["state"], "applied")
                self.assertEqual(self.unit["alternatives"], written)

    def test_one_name_written_without_its_list_is_read_as_one_version(self):
        self.unit["alternatives"] = NEW
        self.fits = {"u-new.patch", "v.patch"}
        self.assertEqual(self.run_main(), 0)
        self.assertEqual((self.unit["file"], self.unit["alternatives"]), (NEW, [OLD]))

    def test_adoption_is_written_to_the_queue_file_and_read_back_next_run(self):
        path = self.queue / "queue.json"
        path.write_text(json.dumps({"schema": 1, "patches": [self.unit, self.other]}), encoding="utf-8")
        self.fits = {"u-new.patch", "v.patch"}
        self.assertEqual(self.night(), 0)  # the real queue file, read and written by the runner
        written = json.loads(path.read_text(encoding="utf-8"))["patches"][0]
        self.assertEqual((written["file"], written["alternatives"], written["status"]), (NEW, [OLD], "active"))
        self.assertEqual(written["adopted_version"]["from"], OLD)
        self.assertEqual(written["patch_sha256"], digest(NEW_BYTES))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["patches"][1], self.other)
        self.events.clear()
        self.assertEqual(self.night(), 0)  # the next run reads the file it wrote
        self.assertEqual(self.latest()["alerts"], [])
        self.assertNotIn("file", self.result())
        self.assertEqual(self.in_tree, {"u-new.patch", "v.patch"})
        self.assertNotIn("restart", self.events)

    def test_version_names_keeps_each_named_version_once_in_order(self):
        names = runner.version_names
        self.assertEqual(names({"file": "a.patch", "alternatives": ["b.patch", "a.patch", 3, None, "", "b.patch", "c.patch"]}),
                         ["a.patch", "b.patch", "c.patch"])
        self.assertEqual(names({"file": "a.patch", "alternatives": ("b.patch",)}), ["a.patch", "b.patch"])
        self.assertEqual(names({"file": "a.patch", "alternatives": "b.patch"}), ["a.patch", "b.patch"])
        for nothing in (None, [], "", 0, 7, True, {"b.patch": 1}):
            self.assertEqual(names({"file": "a.patch", "alternatives": nothing}), ["a.patch"])
        self.assertEqual(names({"file": "a.patch"}), ["a.patch"])


if __name__ == "__main__":
    unittest.main()
