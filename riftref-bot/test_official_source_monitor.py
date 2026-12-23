import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import official_source_monitor as monitor


class OfficialSourceMonitorTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.reports = Path(directory.name) / "reports"
        self.checkout = Path(directory.name) / "checkout"
        self.checkout.mkdir()
        self.commands = []
        output = contextlib.redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def run_monitor(self, monitor_exit=0, changes=(), pull_exit=0, pr_exit=0):
        """Run main() with every external command faked."""
        def fake_run(command, **kwargs):
            self.commands.append(command)
            if "--triage" in command:
                report = self.reports / "run-test"
                for name in ("candidate.json", "review.md"):
                    (report / name).write_text("{}", encoding="utf-8")
                (report / "triage.json").write_text(
                    json.dumps({"candidateSha256": "abc", "changes": list(changes)}), encoding="utf-8")
                return SimpleNamespace(returncode=monitor_exit, stdout="", stderr="source unreachable\n")
            code, out = 0, ""
            if "pull" in command:
                code = pull_exit
            elif "rev-parse" in command:
                out = "revision\n"
            elif "get-url" in command:
                out = "https://github.com/owner/site.git\n"
            elif command[:3] == ["gh", "pr", "list"] or command[:3] == ["gh", "issue", "list"]:
                out = "[]"
            elif command[:3] == ["gh", "pr", "create"]:
                code, out = pr_exit, "https://github.com/owner/site/pull/1\n"
            elif command[:3] == ["gh", "issue", "create"]:
                out = "https://github.com/owner/site/issues/2\n"
            return SimpleNamespace(returncode=code, stdout=out, stderr="")

        with patch.object(subprocess, "run", side_effect=fake_run):
            code = monitor.main(["--checkout", str(self.checkout), "--reports", str(self.reports),
                                 "--run-id", "run-test", "--deploy-key", str(self.checkout / "no-key"), "--update"])
        return code, json.loads((self.reports / "latest.json").read_text(encoding="utf-8"))

    def ran(self, *prefix):
        return any(tuple(command[:len(prefix)]) == prefix for command in self.commands)

    def test_unchanged_changed_and_failed_runs_are_distinct(self):
        for monitor_exit, state, exit_code, error in ((0, "unchanged", 0, ""), (10, "changed", 10, ""),
                                                      (1, "failed", 1, "source unreachable")):
            with self.subTest(state=state):
                code, latest = self.run_monitor(monitor_exit)
                self.assertEqual((exit_code, state, error, "revision"),
                                 (code, latest["state"], latest["error"], latest["revision"]))
                self.assertFalse(self.ran("gh"))

    def test_actionable_change_opens_a_draft_review(self):
        code, latest = self.run_monitor(10, changes=[{"actionable": True}])
        self.assertEqual(10, code)
        self.assertEqual("https://github.com/owner/site/pull/1", latest["pullRequest"])
        create = next(command for command in self.commands if command[:3] == ["gh", "pr", "create"])
        self.assertIn("--draft", create)

    def test_refused_pull_request_falls_back_to_an_issue_and_alerts(self):
        code, latest = self.run_monitor(10, changes=[{"actionable": True}], pr_exit=1)
        self.assertEqual(1, code)
        self.assertEqual("https://github.com/owner/site/issues/2", latest["issue"])

    def test_failed_checkout_update_stops_before_checking_sources(self):
        with self.assertRaisesRegex(RuntimeError, "pull"):
            self.run_monitor(pull_exit=1)
        self.assertFalse(any("--triage" in command for command in self.commands))
        self.assertFalse((self.reports / "latest.json").exists())


if __name__ == "__main__":
    unittest.main()
