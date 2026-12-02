"""queue.json: shape checks, write-time rules, atomic writes. Real files in a temp directory."""
import ast
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from support import BIN, RunnerSandbox, runner

store = runner.queue_store


class QueueStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.queue = Path(temp.name)
        (self.queue / "patches").mkdir()
        self.before = {"schema": 1, "patches": [{"id": "101-unit", "file": "patches/101-old.patch",
                                                 "status": "active", "tests": ["tests/test_unit.py"]}]}
        (self.queue / "queue.json").write_text(json.dumps(self.before, indent=2) + "\n", encoding="utf-8")

    def test_round_trip_keeps_every_field_and_leaves_no_temp_file(self):
        queue = copy.deepcopy(self.before)
        queue["patches"][0]["alternatives"] = ["patches/101-ahead.patch"]
        queue["patches"][0]["why"] = "keeps a local fix"
        store.save_queue(self.queue, queue)
        self.assertEqual(store.load_queue(self.queue), queue)
        self.assertEqual(sorted(p.name for p in self.queue.iterdir()), ["patches", "queue.json"])

    def test_duplicate_unit_refused(self):
        queue = copy.deepcopy(self.before)
        queue["patches"].append(copy.deepcopy(queue["patches"][0]))
        with self.assertRaisesRegex(ValueError, "duplicate id"):
            store.save_queue(self.queue, queue)
        self.assertEqual(store.load_queue(self.queue), self.before)

    def test_duplicate_number_refused(self):
        queue = copy.deepcopy(self.before)
        queue["patches"].append({"id": "101-other", "file": "patches/101-other.patch"})
        with self.assertRaisesRegex(ValueError, "already taken"):
            store.save_queue(self.queue, queue)

    def test_number_mismatch_refused(self):
        queue = copy.deepcopy(self.before)
        queue["patches"][0]["alternatives"] = ["patches/102-other.patch"]
        with self.assertRaisesRegex(ValueError, "inconsistent numbers"):
            store.save_queue(self.queue, queue)

    def test_unnumbered_names_are_allowed(self):
        queue = copy.deepcopy(self.before)
        queue["patches"].append({"id": "telegram-retry", "file": "patches/telegram-retry.patch"})
        store.save_queue(self.queue, queue)
        self.assertEqual(len(store.load_queue(self.queue)["patches"]), 2)

    def test_traversal_and_absolute_paths_refused(self):
        for name in ("../outside.patch", "patches/../../outside.patch", "/etc/hosts", "patches\\x.patch",
                     "patches//x.patch", "other/101-x.patch"):
            with self.subTest(name=name):
                queue = copy.deepcopy(self.before)
                queue["patches"][0]["alternatives"] = [name]
                with self.assertRaisesRegex(ValueError, "outside patches/"):
                    store.save_queue(self.queue, queue)

    def test_shape_errors_are_refused_on_read(self):
        for bad in ([], {"patches": {}}, {"patches": ["x"]}, {"patches": [{"id": 1, "file": "patches/a"}]},
                    {"patches": [{"id": "a"}]}, {"patches": [{"id": "a", "file": "a.patch"}]}):
            with self.subTest(queue=bad):
                (self.queue / "queue.json").write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(ValueError):
                    store.load_queue(self.queue)

    def test_existing_names_are_kept_as_written(self):
        """Write-time rules apply to newly added names only: a run never rejects what it read."""
        legacy = {"schema": 1, "patches": [{"id": "7-a", "file": "patches/8-a.patch", "status": "active"}]}
        (self.queue / "queue.json").write_text(json.dumps(legacy), encoding="utf-8")
        legacy["patches"][0]["status"] = "retired"
        store.save_queue(self.queue, legacy)
        self.assertEqual(store.load_queue(self.queue)["patches"][0]["status"], "retired")

    def test_data_module_runs_no_process_and_loads_no_code(self):
        tree = ast.parse((BIN / "queue_store.py").read_text())
        imports = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        imports |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        self.assertLessEqual(imports, {"__future__", "json", "os", "re", "pathlib"})
        os_calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
                    and n.func.value.id == "os"}
        self.assertEqual(os_calls, {"replace"})
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
                self.assertNotIn(n.func.id, {"eval", "exec", "__import__", "compile"})


class RunnerUsesTheStoreTests(RunnerSandbox):
    def test_runner_delegates_reads_and_writes_to_the_store(self):
        queue = {"schema": 1, "patches": [{"id": "a", "file": "patches/a.patch", "status": "active"}]}
        with patch.object(store, "save_queue", wraps=store.save_queue) as write:
            runner.save_queue(queue)
            write.assert_called_once_with(self.queue, queue)
        self.assertEqual(runner.load_queue(), queue)


if __name__ == "__main__":
    unittest.main()
