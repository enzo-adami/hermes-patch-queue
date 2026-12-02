"""Shared test support: load the extensionless scripts, sandbox the runner."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"


def load_script(name: str, module_name: str):
    loader = importlib.machinery.SourceFileLoader(module_name, str(BIN / name))
    spec = importlib.util.spec_from_loader(module_name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


runner = load_script("patch-queue-update", "patch_queue_update")


def completed(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout, "")


class RunnerSandbox(unittest.TestCase):
    """Private directories and fake processes: no real git, update, restart or desktop app."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.live = self.home / "live"
        self.live.mkdir()
        self.queue = self.home / "patch-queue"
        self.queue.mkdir()
        self.reports = self.home / "reports"
        self.reports.mkdir()
        self.events: list[str] = []
        self.addCleanup(patch.stopall)
        for name, value in (("LIVE", self.live), ("QUEUE_DIR", self.queue), ("REPORTS", self.reports),
                            ("RECEIPTS", self.home / "receipts"), ("HOME", self.home),
                            ("UPDATE_CMD", ["fixture-update"]), ("RESTART_CMD", ["fixture-restart"]),
                            ("UNTESTED_RETRY_SECONDS", 0)):
            patch.object(runner, name, value).start()
        self.spawn = patch.object(runner.subprocess, "run", side_effect=self.fake_subprocess).start()

    def fake_subprocess(self, argv, **kwargs):
        if argv == runner.RESTART_CMD:
            self.events.append("restart")
            return subprocess.CompletedProcess(argv, 0, "fixture restart", "")
        if argv == runner.UPDATE_CMD:
            self.events.append("update")
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unplanned process command: {argv!r}")

    def latest(self) -> dict:
        import json
        path = self.reports / "latest.json"
        self.assertTrue(path.is_file(), "no report written")
        return json.loads(path.read_text(encoding="utf-8"))
