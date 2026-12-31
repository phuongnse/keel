"""Fetch prompt context for `plan`, `implement`, `fix`, and `review` from GitHub API."""

from __future__ import annotations

import json
import re
from typing import Any

from .github import GitHub, GitHubError, app_login
from .program import DIFF_LIMIT, format_checks, format_findings
from .redact import Redactor
from .state import PLAN_HEADING, REVIEW_HEADING, bot_record, decode_state, find_state
from .textutil import clip

FILES_LIMIT = 300


def _format_discussion(comments: list[dict[str, Any]]) -> str:
    """Format human/bot discussion comments, skipping Keel's hidden state documents."""
    parts = []
    for comment in comments:
        body = (comment.get("body") or "").strip()
        if not body or decode_state(body) is not None:
            continue
        author = (comment.get("user") or {}).get("login") or "unknown"
        parts.append(f"**{author}:**\n{body}")
    return "\n\n---\n\n".join(parts) if parts else "(none)"


def _heard(gh: GitHub, comments: list[dict[str, Any]], app: str | None) -> list[dict[str, Any]]:
    """The comments that may steer an agent: those of Keel and of people who can write here.
    Anyone may comment on a public repository. Keel's plan and review stay out: every prompt has
    the latest plan and the last review's findings in a place of their own, and older ones would
    speak against them. What Keel asked a person is in its notifications, which stay."""
    found = []
    for comment in comments:
        user = comment.get("user") or {}
        if bot_record(comment, app):
            if not (comment.get("body") or "").startswith((PLAN_HEADING, REVIEW_HEADING)):
                found.append(comment)
        elif user.get("type") != "Bot" and user.get("login") and gh.can_write(user["login"]):
            found.append(comment)
    return found


def _pull_discussion(gh: GitHub, pull: dict[str, Any]) -> list[dict[str, Any]]:
    """What people said on the pull request: comments, reviews, comments on lines, and commits,
    so that no agent takes out what a person put in."""
    number = pull["number"]
    found = list(gh.comments(number))
    # Anyone can put another person's name on a commit, but only who may write here can push it
    # to a branch of this repository.
    if (pull["head"].get("repo") or {}).get("full_name") == gh.repository:
        for commit in gh.pull_commits(number):
            if (commit.get("author") or {}).get("type") != "User":
                continue  # what Keel itself pushed is what the review is about
            said = f"I pushed `{commit['sha'][:7]}`: {commit['commit']['message']}"
            when = commit["commit"]["committer"]["date"]
            found.append({"user": commit["author"], "body": said, "created_at": when})
    found += gh.reviews(number)
    for comment in gh.review_comments(number):
        where = f"`{comment.get('path', '')}:{comment.get('line') or '?'}`"
        found.append({**comment, "body": f"{where}: {comment.get('body') or ''}"})
    found.sort(key=lambda c: c.get("submitted_at") or c.get("created_at") or "")
    return found


def _diff_complete(files: list[dict[str, Any]], text: str) -> bool:
    """Whether the reviewer sees the whole diff: GitHub leaves out the patch of a large file,
    compares at most 300 files, and Keel cuts at DIFF_LIMIT."""
    if len(files) >= FILES_LIMIT or text.endswith("… (truncated)"):
        return False
    return all(f.get("patch") or not f.get("changes") for f in files)


def _format_diff(files: list[dict[str, Any]]) -> str:
    """Format a PR's unified diff from `GitHub.changed_files`."""
    chunks = []
    for f in files:
        name = f.get("filename", "")
        status = f.get("status", "modified")
        patch = f.get("patch") or ""
        chunks.append(
            f"diff -- {name} ({status})\n{patch}"
            if patch
            else f"diff -- {name} ({status}, binary/large)"
        )
    return clip("\n\n".join(chunks), DIFF_LIMIT)


def _own_edits(before: list[dict[str, Any]], now: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The files in which a change does something else `now` than `before`, each time against the
    base branch of then. Where a part stands in its file does not count. A file without a patch,
    such as an image, is another one when its content is."""

    def own(file: dict[str, Any]) -> tuple[str | None, str | None]:
        lines = re.sub(r"^@@ .*? @@.*$", "@@", file.get("patch") or "", flags=re.M)
        return file.get("status"), lines or file.get("sha")

    old = {file["filename"]: own(file) for file in before}
    edited = [file for file in now if old.pop(file["filename"], None) != own(file)]
    gone = "(the change no longer touches this file)"
    return edited + [{"filename": n, "status": "left alone", "patch": gone} for n in old]


def _edits(gh: GitHub, base: str, seen: str, version: str, now: list[dict[str, Any]]) -> str:
    """All that changed since the version that the last review saw, or "" when GitHub does not
    give all of it: a review that looked only at a part could miss the rest. `now` is what the
    change does to `base`. What a merge of `base` brought is not the change's own doing."""
    if seen == version:
        return "(nothing)"
    about = ""
    try:
        if gh.commits_since(version, seen):
            return ""  # the history was rewritten, and GitHub does not list what was taken out
        if gh.merge_base(base, seen) == gh.merge_base(base, version):
            files = gh.changed_files(seen, version)
        else:
            before = gh.changed_files(base, seen)
            if not _diff_complete(before, "") or not _diff_complete(now, ""):
                return ""
            files = _own_edits(before, now)
            if not files:
                return "(nothing)"
            about = "Each file is shown with all that the change does in it, old and new.\n\n"
    except GitHubError:  # the version is gone
        return ""
    text = _format_diff(files)
    return about + text if _diff_complete(files, text) else ""


def build_context(
    gh: GitHub,
    cfg: dict[str, Any],
    number: int,
    stage: str,
    note: str = "",
    checks_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build redacted prompt context for `stage` from a GitHub issue or pull request number."""
    redactor = Redactor()
    issue = gh.issue(number)
    issue_number = number
    pr_number = None

    # If invoked on a PR number, pull its linked issue number from body if present, else use PR.
    if "pull_request" in issue:
        pr_number = number

    comments = gh.comments(issue_number)
    rec = find_state(comments, expected_login=app_login(cfg))
    state = rec.doc if rec else {}
    if pr_number is None:
        pr_number = state.get("change")

    plan_json = json.dumps(state["plan"], indent=2) if state.get("plan") else "(none)"
    diff_text = ""
    diff_complete = False
    since = ""
    version = None
    if stage in ("review", "fix") and pr_number:
        pull = gh.pull(pr_number)
        version = pull["head"]["sha"]
        # By commit, so that the diff is of the very version that the review reports on.
        files = gh.changed_files(pull["base"]["ref"], version)
        diff_text = _format_diff(files)
        diff_complete = _diff_complete(files, diff_text)
        seen = state.get("reviewedVersion")
        if stage == "review" and seen:
            since = _edits(gh, pull["base"]["ref"], seen, version, files)
        said = _pull_discussion(gh, pull)
        comments = said if pr_number == issue_number else [*comments, *said]
    if checks_payload:
        checks_payload = {**checks_payload, "log": state.get("lastRun")}
    elif state.get("lastChecks"):
        checks_payload = {"checks": state["lastChecks"], "log": state.get("lastChecksRun")}

    raw = {
        "issue": issue_number,
        "pr": pr_number,
        "title": issue.get("title") or "",
        "body": issue.get("body") or "",
        "discussion": _format_discussion(_heard(gh, comments, app_login(cfg))),
        "note": note or "(none)",
        "plan": plan_json,
        "checks": cfg.get("checks") or [],
        "check_results": format_checks(checks_payload),
        "findings": format_findings(
            state.get("lastFindings") or [],
            (state.get("pastFindings") or []) if stage == "review" else [],
        ),
        "diff": diff_text,
        "since": since,
        "diff_complete": diff_complete,
        "version": version,
        "protected_paths": cfg.get("protected_paths") or [],
        "profiles": cfg["profiles"],
        "profile": (state.get("plan") or {}).get("profile"),
    }
    return redactor.data(raw)
