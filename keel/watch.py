"""Watch the workflows of the default branch: start those that run every few merges, run a
failed one once more, and file an issue for what stays broken or passes only at times.
Autopilot then works on it as on any other."""

from __future__ import annotations

import re
import sys
from typing import Any

from .config import app_login
from .github import GitHub, GitHubError
from .redact import Redactor
from .state import find_state, inert_markers
from .sweep import parse_iso
from .textutil import LIMIT_COMMENT, clip, clip_start, single_line

FAILED = ("failure", "timed_out", "startup_failure")
JOBS_LIMIT = 5
LOG_LIMIT = 6_000
TIMESTAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ", re.M)


def _marker(key: str) -> str:
    return f"<!-- keel:issue {key} -->"


def _filed(gh: GitHub, cfg: dict[str, Any], label: str, key: str) -> list[dict[str, Any]]:
    """The issues, open or closed, that Keel filed for `key`."""
    login = app_login(cfg)
    return [
        issue
        for issue in gh.labeled_issues(label)
        if (issue.get("user") or {}).get("login") == login
        and _marker(key) in (issue.get("body") or "")
    ]


def _file(
    gh: GitHub,
    cfg: dict[str, Any],
    milestone: int | None,
    label: str,
    key: str,
    run: dict[str, Any],
    title: str,
    body: str,
) -> None:
    """File an issue about `run`, unless one for `key` is open, or was closed after the run had
    started."""
    # Not `run_started_at`, which moves with every attempt: old code that runs again stays old.
    started = parse_iso(run["created_at"])
    for issue in _filed(gh, cfg, label, key):
        if issue["state"] == "open" or started < parse_iso(issue["closed_at"]):
            return
    text = clip(inert_markers(Redactor()(body)), LIMIT_COMMENT - 1000)
    gh.create_issue(
        single_line(title, 250),
        f"{text}\n\nSource: {run['html_url']}\n\n{_marker(key)}",
        milestone=milestone,
        labels=[label, "bug"],
    )


def _failures(gh: GitHub, run: dict[str, Any], attempt: int) -> str:
    """The failed jobs of an attempt with the ends of their logs, which the agent that works
    on the issue cannot fetch by itself."""
    jobs = [j for j in gh.attempt_jobs(run["id"], attempt) if j.get("conclusion") in FAILED]
    parts = []
    for job in jobs[:JOBS_LIMIT]:
        steps = [s["name"] for s in job.get("steps") or [] if s.get("conclusion") in FAILED]
        try:
            log = TIMESTAMP.sub("", gh.job_log(job["id"]))
        except GitHubError as exc:
            log = f"(no log: {exc})"
        log = clip_start(log.replace("```", "'''").rstrip(), LOG_LIMIT)
        where = f", step {', '.join(steps)}" if steps else ""
        parts.append(f"### Job {job['name']}{where}\n\n```text\n{log}\n```")
    if len(jobs) > JOBS_LIMIT:
        parts.append(f"{len(jobs) - JOBS_LIMIT} more jobs failed.")
    return "\n\n".join(parts) or "No job says why it failed."


def _passes_again(gh: GitHub, cfg: dict[str, Any], workflow: str, run: dict[str, Any]) -> None:
    """Close the issue of a workflow that passes by itself, unless work on it began."""
    for issue in _filed(gh, cfg, "keel:ci", workflow):
        if issue["state"] != "open":
            continue
        rec = find_state(gh.comments(issue["number"]), app_login(cfg))
        if not rec or rec.doc["state"] == "new":
            gh.comment(issue["number"], f"`{workflow}` passes again: {run['html_url']}")
            gh.close_issue(issue["number"])


def _watch_workflow(
    gh: GitHub, cfg: dict[str, Any], workflow: str, every: int, branch: str, milestone: int | None
) -> None:
    runs = gh.workflow_runs(workflow, branch)
    if every and (not runs or gh.commits_since(runs[0]["head_sha"], branch) >= every):
        gh.dispatch(workflow, branch, {})
    done = next((run for run in runs if run["status"] == "completed"), None)
    if not done:
        return
    attempt = done.get("run_attempt", 1)
    commit = f"on `{branch}` at {done['head_sha']}"
    if done["conclusion"] in FAILED:
        if attempt == 1:
            if done is runs[0]:  # never run old code again over a newer run
                gh.rerun_failed_jobs(done["id"])
            return
        body = f"`{workflow}` failed twice {commit}.\n\n{_failures(gh, done, attempt)}"
        title = f"{workflow} fails on {branch}"
        _file(gh, cfg, milestone, "keel:ci", workflow, done, title, body)
    elif done["conclusion"] == "success":
        _passes_again(gh, cfg, workflow, done)
        if attempt > 1:
            failures = _failures(gh, done, attempt - 1)
            body = f"`{workflow}` failed and then passed when run again {commit}.\n\n{failures}"
            title = f"{workflow} fails at times on {branch}"
            _file(gh, cfg, milestone, "keel:flaky", workflow, done, title, body)


def watch(gh: GitHub, cfg: dict[str, Any], branch: str, milestone: int | None = None) -> None:
    """Look at every workflow once. What GitHub refuses for one workflow does not stop the rest."""
    every = {entry["workflow"]: entry["every"] for entry in cfg["accept"]["after_workflows"]}
    every = {**dict.fromkeys(cfg["autopilot"]["watch_workflows"], 0), **every}
    for name, commits in every.items():
        try:
            _watch_workflow(gh, cfg, name, commits, branch, milestone)
        except GitHubError as exc:
            print(f"warning: could not watch {name}: {exc}", file=sys.stderr)
