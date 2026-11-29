#!/usr/bin/env python3
"""Open or update the issue that reports a failed source-monitor unit.

The body is limited to the unit name, the run time, the state/error/report
directory from ``latest.json`` and ``health.md``. It never includes ``run.log``,
the system journal, or environment variables.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone

DEFAULT_REPORTS = Path.home() / "riftref-source-reports"
DEFAULT_LABEL = "source-monitor-failure"
DEFAULT_UNIT = "official-source-monitor.service"
ISSUE_TITLE = "Official source monitor failed"


def log(message: str) -> None:
    print(message, flush=True)


def run(command: list[str], *, dry_run: bool = False, check: bool = True) -> subprocess.CompletedProcess:
    log(("DRY-RUN would run: " if dry_run else "run: ") + " ".join(command))
    if dry_run:
        return subprocess.CompletedProcess(command, 0, "", "")
    completed = subprocess.run(command, text=True, capture_output=True)
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        raise RuntimeError(f"{' '.join(command)} failed: {detail[-1] if detail else completed.returncode}")
    return completed


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def issue_body(unit: str, latest: dict, health: str) -> str:
    directory = str(latest.get("reportDirectory", ""))
    lines = [
        "The official source monitor unit failed.",
        "",
        f"- Unit: `{unit}`",
        f"- Checked at: {latest.get('checkedAt', 'unknown')}",
        f"- State: {latest.get('state', 'unknown')}",
        f"- Error: {latest.get('error', '') or 'unknown'}",
        f"- Run: {latest.get('runId', 'unknown')} ({latest.get('runUrl', '')})",
        f"- Report directory: `{directory}`",
        "",
        "Published site data was not changed by this run.",
    ]
    if health.strip():
        lines += ["", "## health.md", "", "```", health.strip(), "```"]
    lines += ["", "Diagnose the failed source, then rerun the timer. Do not paste credentials or logs into this issue."]
    return "\n".join(lines) + "\n"


def open_issues(repo: str, label: str, dry_run: bool) -> list[dict]:
    if dry_run:
        run(["gh", "issue", "list", "--state", "open", "--label", label,
             "--json", "number,url", "--repo", repo], dry_run=True)
        return []
    result = run(["gh", "issue", "list", "--state", "open", "--label", label,
                  "--json", "number,url", "--repo", repo])
    return json.loads(result.stdout or "[]")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path, default=Path(os.environ.get("RIFTREF_REPORTS", DEFAULT_REPORTS)))
    parser.add_argument("--repo", required=True, help="owner/repository for gh")
    parser.add_argument("--unit", default=DEFAULT_UNIT)
    parser.add_argument("--label", default=DEFAULT_LABEL)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    latest = read_json(args.reports / "latest.json", default={}) or {}
    if not latest:
        log("no latest.json; nothing to report")
        return 1
    directory = Path(latest.get("reportDirectory", ""))
    health_path = directory / "health.md"
    health = health_path.read_text(encoding="utf-8") if health_path.is_file() else ""
    body = issue_body(args.unit, latest, health)
    body_path = args.reports / "failure-issue.md"
    if not args.dry_run:
        body_path.write_text(body, encoding="utf-8", newline="\n")
    existing = open_issues(args.repo, args.label, args.dry_run)
    if existing:
        issue = existing[0]
        run(["gh", "issue", "comment", str(issue["number"]), "--body-file", str(body_path),
             "--repo", args.repo], dry_run=args.dry_run)
        log(f"commented on existing issue {issue.get('url', '')}")
        return 0
    result = run(["gh", "issue", "create", "--title", ISSUE_TITLE, "--label", args.label,
                  "--body-file", str(body_path), "--repo", args.repo], dry_run=args.dry_run)
    log(f"opened issue: {result.stdout.strip()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
