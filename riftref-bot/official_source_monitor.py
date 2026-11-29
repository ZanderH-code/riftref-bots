#!/usr/bin/env python3
"""Run the official-source monitor on the deployment host.

This file is copied to the host that owns the snapshot checkout and the report
directory. It only touches those two directories, the deployment key path (as
an ``GIT_SSH_COMMAND`` argument, never its contents) and the ``gh`` CLI.

A changed run writes ``latest.json`` and opens a draft review pull request. If
pull-request creation is refused it opens (or comments on) an issue and exits
non-zero. It never merges, publishes, or edits site content.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

DEFAULT_CHECKOUT = Path.home() / "riftref-source-monitor"
DEFAULT_REPORTS = Path.home() / "riftref-source-reports"
PR_LABEL = "source-monitor"
FAILURE_LABEL = "source-monitor-failure"
PR_TITLE = "Review official source changes"
MAX_BODY_BYTES = 60000
RUN_PREFIX = "run-"
COMMENT_STATE = "pr-comments.json"


def log(message: str) -> None:
    print(message, flush=True)


def display(command: list[str]) -> str:
    return " ".join(command)


def run(command: list[str], *, cwd: Path | None = None, env: dict | None = None,
        dry_run: bool = False, check: bool = True) -> subprocess.CompletedProcess:
    """Run one command. Commands never carry tokens; git gets credentials from ``gh``."""
    log(("DRY-RUN would run: " if dry_run else "run: ") + display(command))
    if dry_run:
        return subprocess.CompletedProcess(command, 0, "", "")
    completed = subprocess.run(command, cwd=cwd, env=env, text=True, capture_output=True)
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        raise RuntimeError(f"{display(command)} failed: {detail[-1] if detail else completed.returncode}")
    return completed


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                         encoding="utf-8", newline="\n")
    temporary.replace(path)


def run_identifier() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{RUN_PREFIX}{stamp}-{secrets.token_hex(3)}"


def revision_of(checkout: Path, dry_run: bool = False) -> str:
    return run(["git", "-C", str(checkout), "rev-parse", "HEAD"], dry_run=dry_run).stdout.strip()


def repository_slug(checkout: Path, override: str = "", dry_run: bool = False) -> str:
    if override:
        return override
    if dry_run:
        run(["git", "-C", str(checkout), "remote", "get-url", "origin"], dry_run=True)
        return "OWNER/REPOSITORY"
    url = run(["git", "-C", str(checkout), "remote", "get-url", "origin"]).stdout.strip()
    match = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    if not match:
        raise RuntimeError(f"Checkout origin is not a GitHub repository: {url}")
    return f"{match.group(1)}/{match.group(2)}"


def https_remote(slug: str) -> str:
    return f"https://github.com/{slug}.git"


def open_pull_requests(repo: str, dry_run: bool = False) -> list[dict]:
    if dry_run:
        run(["gh", "pr", "list", "--state", "open", "--label", PR_LABEL,
             "--json", "number,url", "--repo", repo], dry_run=True)
        return []
    result = run(["gh", "pr", "list", "--state", "open", "--label", PR_LABEL,
                  "--json", "number,url", "--repo", repo])
    return json.loads(result.stdout or "[]")


def open_issues(repo: str, label: str, dry_run: bool = False) -> list[dict]:
    if dry_run:
        run(["gh", "issue", "list", "--state", "open", "--label", label,
             "--json", "number,url", "--repo", repo], dry_run=True)
        return []
    result = run(["gh", "issue", "list", "--state", "open", "--label", label,
                  "--json", "number,url", "--repo", repo])
    return json.loads(result.stdout or "[]")


def remote_branch_exists(checkout: Path, branch: str, dry_run: bool = False) -> bool:
    command = ["git", "-C", str(checkout), "ls-remote", "--heads", "origin", f"refs/heads/{branch}"]
    if dry_run:
        run(command, dry_run=True)
        return False
    return bool(run(command, check=False).stdout.strip())


def next_branch(checkout: Path, date: str, dry_run: bool = False) -> str:
    base = f"source-monitor-{date}"
    for suffix in range(0, 100):
        candidate = base if suffix == 0 else f"{base}-{suffix + 1}"
        if not remote_branch_exists(checkout, candidate, dry_run=dry_run):
            return candidate
    raise RuntimeError(f"No free branch name for {base}")


def body_file(report_directory: Path, branch: str, destination: Path) -> Path:
    """Use review.md as the PR body, truncated when GitHub would reject it."""
    source = report_directory / "review.md"
    text = source.read_text(encoding="utf-8")
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_BODY_BYTES:
        head = encoded[:MAX_BODY_BYTES].decode("utf-8", errors="ignore")
        text = (head + "\n\n[Body truncated; the full report is in "
                f"`data/source-monitor/review.md` on branch `{branch}`.]\n")
    destination.write_text(text, encoding="utf-8", newline="\n")
    return destination


def comment_once(report_directory: Path, candidate_sha: str, number: int, body: str,
                 repo: str, dry_run: bool = False) -> bool:
    """Comment at most once per candidate snapshot."""
    state_path = report_directory.parent / COMMENT_STATE
    state = read_json(state_path, default={}) or {}
    if candidate_sha and candidate_sha in state:
        log(f"skip comment: candidate {candidate_sha[:12]} was already announced")
        return False
    command = ["gh", "pr", "comment", str(number), "--body", body, "--repo", repo]
    run(command, dry_run=dry_run)
    if not dry_run and candidate_sha:
        state[candidate_sha] = {"number": number, "commentedAt": datetime.now(timezone.utc).isoformat()}
        write_json(state_path, state)
    return True


def open_draft_pr(checkout: Path, report_directory: Path, triage: dict, run_id: str,
                  repo: str, dry_run: bool = False) -> dict:
    """Return {"pullRequest": url, "issue": url, "commented": bool}."""
    existing = open_pull_requests(repo, dry_run=dry_run)
    counts = run_counts(triage)
    body = (f"Monitor run `{run_id}`: {counts['actionable']} actionable, "
            f"{counts['stillDeferred']} still deferred, {counts['informational']} informational "
            f"(candidate `{triage.get('candidateSha256', '')[:12]}`).")
    if existing:
        pr = existing[0]
        log(f"source review PR already open: {pr.get('url', '')}")
        comment_once(report_directory, triage.get("candidateSha256", ""), int(pr["number"]),
                     body, repo, dry_run=dry_run)
        return {"pullRequest": pr.get("url", ""), "issue": "", "commented": True}

    revision = revision_of(checkout, dry_run=dry_run)
    branch = next_branch(checkout, datetime.now(timezone.utc).date().isoformat(), dry_run=dry_run)
    parent = Path(tempfile.mkdtemp(prefix="riftref-source-monitor-"))
    worktree = parent / "worktree"
    pushed = False
    try:
        run(["git", "-C", str(checkout), "worktree", "add", "-b", branch, str(worktree), revision],
            dry_run=dry_run)
        target = worktree / "data" / "source-monitor"
        for name in ("candidate.json", "triage.json", "review.md"):
            source = report_directory / name
            if not source.is_file():
                raise RuntimeError(f"Missing monitor output: {source.name}")
            if dry_run:
                log(f"DRY-RUN would copy {source} to {target / name}")
            else:
                target.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target / name)
        run(["git", "-C", str(worktree), "-c", "user.name=RiftRef Source Monitor",
             "-c", "user.email=source-monitor@users.noreply.github.com",
             "add", "data/source-monitor/candidate.json", "data/source-monitor/triage.json",
             "data/source-monitor/review.md"], dry_run=dry_run)
        run(["git", "-C", str(worktree), "-c", "user.name=RiftRef Source Monitor",
             "-c", "user.email=source-monitor@users.noreply.github.com",
             "commit", "-m", PR_TITLE], dry_run=dry_run)
        push = ["git", "-C", str(worktree), "-c", "credential.helper=!gh auth git-credential",
                "push", https_remote(repo), branch]
        run(push, dry_run=dry_run, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        pushed = True
        body_path = body_file(report_directory, branch, parent / "body.md")
        create = ["gh", "pr", "create", "--draft", "--base", "main", "--head", branch,
                  "--title", PR_TITLE, "--label", PR_LABEL, "--body-file", str(body_path),
                  "--repo", repo]
        result = run(create, dry_run=dry_run, check=False)
        if result.returncode != 0:
            log("draft PR creation failed; falling back to an issue")
            issue = open_or_comment_issue(repo, report_directory, triage, run_id,
                                          body_path, dry_run=dry_run)
            return {"pullRequest": "", "issue": issue, "fallback": True}
        url = result.stdout.strip() or "(draft PR created)"
        log(f"draft review PR: {url}")
        return {"pullRequest": url, "issue": "", "fallback": False}
    finally:
        if not dry_run:
            if pushed or worktree.exists():
                run(["git", "-C", str(checkout), "worktree", "remove", "--force", str(worktree)],
                    check=False)
            run(["git", "-C", str(checkout), "worktree", "prune"], check=False)
        shutil.rmtree(parent, ignore_errors=True)


def open_or_comment_issue(repo: str, report_directory: Path, triage: dict, run_id: str,
                          body_path: Path, dry_run: bool = False) -> str:
    body = body_path.read_text(encoding="utf-8")
    existing = open_issues(repo, PR_LABEL, dry_run=dry_run)
    counts = run_counts(triage)
    note = (f"\n\nMonitor run `{run_id}`: {counts['actionable']} actionable, "
            f"{counts['stillDeferred']} still deferred. Candidate "
            f"`{triage.get('candidateSha256', '')[:12]}`.\n")
    if existing:
        issue = existing[0]
        run(["gh", "issue", "comment", str(issue["number"]), "--body", note.strip(),
             "--repo", repo], dry_run=dry_run)
        return issue.get("url", "")
    result = run(["gh", "issue", "create", "--title", "Official source changes need review",
                  "--label", PR_LABEL, "--body-file", str(body_path), "--repo", repo],
                 dry_run=dry_run, check=False)
    if result.returncode != 0:
        raise RuntimeError("both draft PR and issue creation failed")
    return result.stdout.strip() or "(issue created)"


def run_counts(triage: dict) -> dict:
    changes = triage.get("changes", [])
    return {"actionable": sum(1 for record in changes if record.get("actionable")),
            "informational": sum(1 for record in changes if not record.get("actionable")),
            "stillDeferred": int((triage.get("stillDeferred") or {}).get("count", 0))}


def prune_reports(reports: Path, days: int, keep: set[Path], dry_run: bool = False) -> list[str]:
    """Delete old run directories, never latest.json's directory or manual/."""
    latest = read_json(reports / "latest.json", default={}) or {}
    protected = {Path(latest.get("reportDirectory", ""))} if latest.get("reportDirectory") else set()
    protected |= {reports / "manual", *keep}
    cutoff = time.time() - days * 86400
    removed = []
    for path in sorted(reports.glob(RUN_PREFIX + "*")):
        if not path.is_dir() or path.resolve() in {item.resolve() for item in protected}:
            continue
        if path.stat().st_mtime >= cutoff:
            continue
        log(("DRY-RUN would remove: " if dry_run else "remove old report: ") + str(path))
        if not dry_run:
            shutil.rmtree(path)
        removed.append(str(path))
    return removed


def invoke_monitor(checkout: Path, report_directory: Path, python: str, run_id: str,
                   run_url: str, log_path: Path, dry_run: bool = False) -> int:
    command = [python, str(checkout / "tools" / "monitor_official_sources.py"),
               "--candidate", str(report_directory / "candidate.json"),
               "--triage", str(report_directory / "triage.json"),
               "--report", str(report_directory / "review.md"),
               "--health", str(report_directory / "health.json"),
               "--run-id", run_id, "--run-url", run_url]
    log(("DRY-RUN would run: " if dry_run else "run: ") + display(command))
    completed = subprocess.run(command, cwd=checkout, text=True, capture_output=True)
    log_path.write_text((completed.stdout or "") + (completed.stderr or ""),
                        encoding="utf-8", newline="\n")
    return completed.returncode


def latest_payload(state: str, report_directory: Path, revision: str, run_id: str, run_url: str,
                   triage: dict | None, pull_request: str = "", issue: str = "",
                   error: str = "") -> dict:
    counts = run_counts(triage or {})
    return {"schemaVersion": 1,
            "checkedAt": datetime.now(timezone.utc).isoformat(),
            "state": state, "error": error,
            "runId": run_id, "runUrl": run_url,
            "reportDirectory": str(report_directory),
            "revision": revision,
            "candidateSha256": (triage or {}).get("candidateSha256", ""),
            "actionable": counts["actionable"],
            "stillDeferred": counts["stillDeferred"],
            "informational": counts["informational"],
            "pullRequest": pull_request, "issue": issue}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, default=Path(os.environ.get("RIFTREF_CHECKOUT", DEFAULT_CHECKOUT)))
    parser.add_argument("--reports", type=Path, default=Path(os.environ.get("RIFTREF_REPORTS", DEFAULT_REPORTS)))
    parser.add_argument("--run-id")
    parser.add_argument("--revision")
    parser.add_argument("--repo", default="", help="owner/repository for gh (default: origin remote)")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--deploy-key", type=Path,
                        default=Path(os.environ.get("RIFTREF_DEPLOY_KEY", Path.home() / ".ssh" / "riftref_source_monitor")))
    parser.add_argument("--update", action="store_true", help="Fast-forward the snapshot checkout before running")
    parser.add_argument("--retention-days", type=int, default=30)
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    checkout, reports = args.checkout, args.reports
    run_id = args.run_id or run_identifier()
    report_directory = reports / run_id
    revision = args.revision or revision_of(checkout, dry_run=args.dry_run)
    run_url = f"local:{report_directory}@{revision}"
    report_directory.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    if args.deploy_key and Path(args.deploy_key).exists():
        # Only the path is used; the file is never read.
        env["GIT_SSH_COMMAND"] = f"ssh -i {args.deploy_key} -o IdentitiesOnly=yes"
    if args.update and not args.dry_run:
        run(["git", "-C", str(checkout), "pull", "--ff-only", "--quiet"], env=env)
        revision = revision_of(checkout)
        run_url = f"local:{report_directory}@{revision}"

    code = invoke_monitor(checkout, report_directory, args.python, run_id, run_url,
                          report_directory / "run.log", dry_run=args.dry_run)
    state = "unchanged" if code == 0 else "changed" if code == 10 else "failed"
    triage = read_json(report_directory / "triage.json", default={}) or {}
    pull_request = issue = error = ""
    exit_code = {"unchanged": 0, "changed": 10, "failed": 1}[state]
    if state == "failed":
        log_path = report_directory / "run.log"
        tail = log_path.read_text(encoding="utf-8").strip().splitlines()[-1:] if log_path.is_file() else []
        error = tail[0] if tail else f"monitor exited with status {code}"
    elif state == "changed":
        counts = run_counts(triage)
        if counts["actionable"] > 0:
            try:
                repo = repository_slug(checkout, args.repo, dry_run=args.dry_run)
                outcome = open_draft_pr(checkout, report_directory, triage, run_id, repo,
                                        dry_run=args.dry_run)
                pull_request = outcome.get("pullRequest", "")
                issue = outcome.get("issue", "")
                if outcome.get("fallback"):
                    exit_code = 1
            except Exception as exc:
                log(f"review publication failed: {exc}")
                error = str(exc)
                exit_code = 1
                try:
                    body_path = body_file(report_directory, "issue",
                                          report_directory / "issue-body.md")
                    repo = repository_slug(checkout, args.repo, dry_run=args.dry_run)
                    issue = open_or_comment_issue(repo, report_directory, triage, run_id,
                                                  body_path, dry_run=args.dry_run)
                except Exception as inner:
                    log(f"issue fallback failed: {inner}")
    if not args.dry_run:
        write_json(reports / "latest.json", latest_payload(
            state, report_directory, revision, run_id, run_url, triage,
            pull_request=pull_request, issue=issue, error=error))
    prune_reports(reports, args.retention_days, keep={report_directory}, dry_run=args.dry_run)
    log(f"state={state} actionable={run_counts(triage)['actionable']} "
        f"stillDeferred={run_counts(triage)['stillDeferred']} informational={run_counts(triage)['informational']}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
