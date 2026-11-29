import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import official_source_monitor as monitor


class OfficialSourceMonitorTest(unittest.TestCase):
    def test_changed_and_failure_are_distinct(self):
        for monitor_exit, state, exit_code in ((10, "changed", 0), (0, "unchanged", 0), (1, "failed", 1)):
            with self.subTest(monitor_exit=monitor_exit), tempfile.TemporaryDirectory() as directory:
                def fake_run(command, **kwargs):
                    if command[:2] == ["git", "status"]:
                        return SimpleNamespace(stdout="")
                    if command[:2] == ["git", "rev-parse"]:
                        return SimpleNamespace(stdout="revision\n")
                    return SimpleNamespace(returncode=monitor_exit if command[0] != "git" else 0)

                with patch.object(monitor, "REPORTS", Path(directory)), patch.object(monitor, "CHECKOUT", Path(directory)), \
                     patch.object(subprocess, "run", side_effect=fake_run):
                    self.assertEqual(exit_code, monitor.run())
                    status = json.loads((Path(directory) / "latest.json").read_text(encoding="utf-8"))
                self.assertEqual(state, status["state"])
                self.assertEqual("revision", status["revision"])

    def test_dirty_checkout_does_not_update_or_check(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(monitor, "REPORTS", Path(directory)), patch.object(monitor, "CHECKOUT", Path(directory)), \
                 patch.object(subprocess, "run", return_value=SimpleNamespace(stdout="modified")) as command:
                self.assertEqual(1, monitor.run())
                self.assertEqual(1, command.call_count)
                self.assertEqual("failed", json.loads((Path(directory) / "latest.json").read_text())["state"])


if __name__ == "__main__":
    unittest.main()
