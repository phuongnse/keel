"""Pipeline job handlers connecting GitHub events to Keel's pure engine and thin sweep."""

from __future__ import annotations

import hashlib
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import profile_name, stage_settings
from .engine.decide import ACTIVE, needs_consent
from .engine.next import parse_iso
from .github import GitHub, GitHubError, app_login
from .gitutil import git, names
from .globs import find_protected, unaffected
from .program import call_engine, failure_event, protected_needs, state_checks, verify_event
from .publish import apply_and_commit, push_branch
from .redact import Redactor
from .state import (
    NEEDS_HEADING,
    PLAN_HEADING,
    REVIEW_HEADING,
    ROOM,
    STATES,
    StateRecord,
    find_state,
    fit,
    inert_markers,
    new_state,
    render_state,
    say,
)
from .sweep import pick_milestone, plan_sweep
from .textutil import LIMIT_COMMENT, clip, model_names, single_line, too_long
from .watch import watch

# The statuses that the rules of the base branch wait for.
STATUSES = ("keel/checks", "keel/review")
# A dispatched run needs a while to start and to name itself in the state.
LOST_AFTER = timedelta(hours=1)
ACCEPT_WITHIN = timedelta(days=1)
# How far back a sweep looks for closed items, so that an outage over a weekend loses none.
CLOSED_WITHIN = timedelta(days=3)
# What the models that wrote the result of a stage did.
WORKED = {
    "plan": "Planned by",
    "implement": "Implemented by",
    "fix": "Fixed by",
    "review": "Reviewed by",
}
COMMAND_RE = re.compile(r"^/keel\s+(plan|go|fix|review|split)\b(?:\s+(.*))?$", re.S)


def parse_command(body: str) -> tuple[str, str] | None:
    """Parse `/keel <command> [note]` from the start of a comment body."""
    match = COMMAND_RE.match((body or "").strip())
    if not match:
        return None
    return match.group(1), (match.group(2) or "").strip()


def parse_issue_from_branch(branch: str | None) -> int | None:
    """Extract the linked issue number from a `keel/issue-<n>` branch name."""
    match = re.match(r"^keel/issue-(\d+)$", branch or "")
    return int(match.group(1)) if match else None


def route_event(
    event_name: str,
    event: dict[str, Any],
    cfg: dict[str, Any],
    has_write_access: bool = False,
    pr_head: str | None = None,
) -> dict[str, Any]:
    """Map a GitHub event into an action descriptor (never runs repo code)."""
    if event_name == "issue_comment" and event.get("action") == "created":
        comment = event.get("comment") or {}
        parsed = parse_command(comment.get("body") or "")
        if not parsed:
            return {"action": "skip", "reason": "not a keel command"}
        if not has_write_access:
            return {"action": "skip", "reason": "author lacks write access"}
        cmd, note = parsed
        issue = event.get("issue") or {}
        is_pr = "pull_request" in issue
        raw_num = issue.get("number")
        linked = parse_issue_from_branch(pr_head) if is_pr else None
        branch = pr_head if (is_pr and pr_head) else (f"keel/issue-{raw_num}" if raw_num else "")
        return {
            "action": "split" if cmd == "split" else "run",  # no agent runs for a split
            "command": cmd,
            "number": linked if linked is not None else raw_num,
            "pr": raw_num if is_pr else None,
            "branch": branch,
            "comment_id": comment.get("id"),
            "note": note,
            "is_pr": is_pr,
            "auto": False,
        }

    if event_name == "workflow_dispatch":
        inputs = event.get("inputs") or {}
        cmd = inputs.get("command", "")
        if cmd == "sweep":
            return {"action": "maintain", "task": "sweep"}
        if cmd in ("plan", "go", "fix", "review"):
            raw_num = int(inputs["number"])
            linked = parse_issue_from_branch(pr_head)
            return {
                "action": "run",
                "command": cmd,
                "number": linked if linked is not None else raw_num,
                "branch": pr_head or f"keel/issue-{raw_num}",
                "note": inputs.get("note", ""),
                "auto": inputs.get("auto") == "true",
            }
        return {"action": "skip", "reason": f"unknown dispatch command: {cmd}"}

    if event_name in ("schedule", "push", "issues", "milestone"):
        return {"action": "maintain", "task": "sweep"}

    return {"action": "skip", "reason": f"unhandled event: {event_name}"}


def save_state(
    gh: GitHub,
    issue_number: int,
    doc: dict[str, Any],
    existing: StateRecord | None = None,
) -> str | None:
    """Create or update the single trusted state comment on `issue_number`, and return its
    page."""
    body = render_state(fit(doc))
    if existing:
        gh.update_comment(existing.comment_id, body)
        return existing.url
    return gh.comment(issue_number, body).get("html_url")


def load_issue_state(
    gh: GitHub,
    issue_number: int,
    cfg: dict[str, Any],
    title: str = "",
) -> tuple[StateRecord | None, dict[str, Any]]:
    """Read the trusted state comment for `issue_number`, or initialize a fresh document."""
    comments = gh.comments(issue_number)
    rec = find_state(comments, expected_login=app_login(cfg))
    if rec:
        return rec, rec.doc
    return None, new_state(issue_number, title=title)


def apply_step(
    gh: GitHub,
    issue_number: int,
    event: dict[str, Any],
    cfg: dict[str, Any],
    title: str = "",
    last_run: str | None = None,
) -> dict[str, Any]:
    """Load state, ask isolated engine for next state & actions, persist state. The decision's
    `link` is the page of the state comment."""
    event = {"now": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), **event}
    rec, state = load_issue_state(gh, issue_number, cfg, title=title)
    decision = call_engine("step", {"state": state, "event": event, "config": cfg})
    if last_run:
        decision["state"]["lastRun"] = last_run
    decision["link"] = save_state(gh, issue_number, decision["state"], existing=rec)
    return decision


def write_status(
    gh: GitHub, sha: str, context: str, state: str, words: str, link: str | None
) -> None:
    """Write a status that only informs, so a refusal must not stop or change the work."""
    try:
        gh.set_status(sha, context, state, words, link)
    except GitHubError as exc:
        print(f"warning: could not set {context} on {sha}: {exc}", file=sys.stderr)


def show_state(gh: GitHub, before: dict[str, Any], decision: dict[str, Any]) -> None:
    """Say on the version of the change what Keel is doing now that `before` became the state of
    `decision`, if that says something new. It is `pending`, so it never approves anything."""
    after = decision["state"]
    version = after.get("version")
    if not decision["actions"] or not after.get("change") or not version:
        return
    if version == before.get("version"):
        # An approved or planned item's version may hold an approval, which no text takes back.
        if before["state"] in ("accepting", "ready", "planning"):
            return
        if STATES[after["state"]] == STATES[before["state"]]:
            return
    for name in STATUSES:
        write_status(gh, version, name, "pending", STATES[after["state"]], decision["link"])


def issue_branch(issue_number: int) -> str:
    return f"keel/issue-{issue_number}"


def open_pull(gh: GitHub, branch: str, known: int | None = None) -> dict[str, Any] | None:
    """The open pull request from `branch`, preferring the `known` one. The state may name one
    that a person has closed since."""
    pulls = gh.open_pulls(branch) or []
    return next((p for p in pulls if p["number"] == known), pulls[0] if pulls else None)


def _models(payload: dict[str, Any]) -> list[str]:
    """How the models that wrote the result of an agent's job are named."""
    return model_names((payload.get("used") or {}).get("models"))


def _worked(stage: str, names: list[str]) -> str:
    """The line that says which models did the work of `stage`."""
    return f"**{WORKED[stage]}:** {', '.join(names)}"


def name_in_description(gh: GitHub, pull: dict[str, Any], stage: str, names: list[str]) -> None:
    """Add to the description of a pull request that Keel opened which models did the work of
    `stage`: on the line of that stage, or on a new one. A person may have edited the text."""
    body = pull.get("body") or ""
    label = re.escape(f"**{WORKED[stage]}:** ")
    found = re.search(rf"(?m)^{label}[^\r\n]*", body)
    if found:
        line, end = found[0], found.end()
        more = [name for name in names if name not in line]
        if not more:
            return
        body = f"{body[:end]}, {', '.join(more)}{body[end:]}"
    else:
        body = f"{body}\n\n{_worked(stage, names)}".lstrip()
    try:
        gh.update_issue(pull["number"], body=body)
    except GitHubError as exc:
        # The change is pushed already, so say why and go on.
        print(f"warning: could not name the model in #{pull['number']}: {exc}", file=sys.stderr)


def copy_issue_fields(gh: GitHub, issue: dict[str, Any], pr_number: int) -> None:
    """Give a new pull request its issue's labels, milestone and assignees."""
    labels = [label["name"] for label in issue.get("labels") or []]
    milestone = (issue.get("milestone") or {}).get("number")
    assignees = [user["login"] for user in issue.get("assignees") or []]
    if not (labels or milestone or assignees):
        return
    try:
        gh.update_issue(pr_number, milestone=milestone, labels=labels, assignees=assignees)
    except GitHubError as exc:
        # The change itself is fine, so say why and go on.
        print(f"warning: could not copy the issue's fields to #{pr_number}: {exc}", file=sys.stderr)


def closed_last(issue: dict[str, Any], commanded: str | None) -> bool:
    """Whether the issue was closed after the person's last command, given at `commanded`. In the
    same second the closing counts: "Close with comment" posts the comment first."""
    if issue.get("state") != "closed":
        return False
    given = parse_iso(commanded)
    return not (given and given > parse_iso(issue["closed_at"]))


def end_item(
    gh: GitHub,
    cfg: dict[str, Any],
    issue: dict[str, Any],
    doc: dict[str, Any],
    link: str | None,
) -> dict[str, Any]:
    """Take back the approval of a closed issue's change and write down the end, unless the state
    says so already. The end comes last: when GitHub refuses the status, the item is not ended,
    and the next sweep tries again."""
    if doc["state"] in ("closed", "accepted"):
        return {"state": doc, "actions": []}
    # A merge closes the issue too.
    merged = False
    if doc.get("change"):
        pull = gh.pull(doc["change"])
        if not pull.get("merged"):
            # On the head, since that is what GitHub would merge.
            gh.set_status(pull["head"]["sha"], STATUSES[1], "failure", STATES["closed"], link)
            pull = gh.pull(doc["change"])  # GitHub may have merged it until then
        merged = pull.get("merged")
    event = {"type": "accepted" if merged else "closed"}
    return apply_step(gh, issue["number"], event, cfg, title=issue.get("title") or "")


def start_command(
    gh: GitHub,
    cfg: dict[str, Any],
    issue_number: int,
    command: str,
    note: str = "",
    comment_id: int | None = None,
    run_url: str | None = None,
    branch: str = "",
    auto: bool = False,
    given: str | None = None,
) -> dict[str, Any]:
    """Record that a command started in `Keel state` and acknowledge with eyes reaction. The run
    may have waited since the person gave the command at `given`, so a closing after that ends
    the item instead."""
    issue = gh.issue(issue_number)
    title = issue.get("title") or ""
    rec, doc = load_issue_state(gh, issue_number, cfg, title=title)
    event = {"type": "command", "command": command, "note": note, "auto": auto}
    long = too_long(note, ROOM["note"]) if command != "split" else ""  # a split keeps no note
    if long:
        event["noteTooLong"] = long
    if not auto:
        event["at"] = given or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if closed_last(issue, doc.get("commandAt") if auto else event["at"]):
        return end_item(gh, cfg, issue, doc, rec.url if rec else None)
    if command in ("go", "fix", "review"):
        # Work on what is on the branch now, which a person may have pushed to.
        pull = open_pull(gh, branch or issue_branch(issue_number), doc.get("change"))
        if pull:
            event.update(change=pull["number"], version=pull["head"]["sha"])
        elif command == "review":
            event.update(change=None, version=None)
    decision = apply_step(
        gh,
        issue_number,
        event,
        cfg,
        title=title,
        last_run=run_url,
    )
    # The engine keeps no version when a note is too long.
    version = event.get("version") or decision["state"].get("version")
    if (command in ("go", "fix", "review") or long) and version:
        # Until this round ends, or a person has given the command again, GitHub must not merge
        # what an earlier one approved. So the review's status comes last, and must be written.
        words, link = STATES[decision["state"]["state"]], decision["link"]
        write_status(gh, version, STATUSES[0], "pending", words, link)
        gh.set_status(version, STATUSES[1], "pending", words, link)
    if comment_id:
        try:
            gh.react(comment_id, "eyes")
        except Exception:
            pass
    if decision["state"]["state"] not in ACTIVE:
        # This job carries out what the next jobs do not: a split, or a question.
        execute_actions(gh, issue_number, decision["state"], decision["actions"], cfg)
    return decision


def format_notification(
    reason: str, step: str, notify: list[str], questions: list[dict[str, Any]] | None = None
) -> str:
    """Format a safe mention comment without leaking markers. It has the questions of a plan in
    full, since the answers in the discussion mean nothing without them. A reason too long for
    the comment is cut, so that it cannot push out them or the next step."""
    mentions = "".join(f"@{login.lstrip('@')} " for login in notify)
    lines = [NEEDS_HEADING, "", mentions, ""]
    for q in questions or []:
        opts = ", ".join(q.get("options") or [])
        asked = q["question"] + (f" ({opts})" if opts else "")
        lines.append(f"- {single_line(asked, LIMIT_COMMENT)}")
    if questions:
        lines.append("")
    lines.append(f"**Next step:** {single_line(say(step), LIMIT_COMMENT)}")
    room = LIMIT_COMMENT - len("\n".join(lines))
    lines[2] += single_line(reason, max(room, 0))
    return clip("\n".join(lines), LIMIT_COMMENT)


def _details(paragraphs: list[str]) -> list[str]:
    """What a person needs only when in doubt, folded away."""
    if not paragraphs:
        return []
    text = "\n\n".join(paragraphs)
    return ["", "<details><summary>Details</summary>", "", text, "", "</details>"]


def _problem(number: int, problem: str, **answers: str) -> str:
    """A problem in the details of a plan or review, with what is said about it."""
    lines = [f"**Problem {number}:** {problem}", ""]
    for label, text in answers.items():
        inside = text.replace("\n", "\n  ")  # so that all of it stays in its list item
        lines.append(f"- **{label.capitalize().replace('_', ' ')}:** {inside}")
    return "\n".join(lines)


def format_plan_comment(plan: dict[str, Any], cfg: dict[str, Any], by: str = "") -> str:
    """Render a plan comment safely (markers neutralized). `by` says which models wrote it."""
    p = inert_markers(plan)
    lines = [PLAN_HEADING, "", p.get("summary", "")]
    if p.get("changes"):
        lines.extend(["", "**Changes:**", *[f"- {c}" for c in p["changes"]]])
    if p.get("assumptions"):
        lines.extend(["", "**Assumptions:**", *[f"- {a}" for a in p["assumptions"]]])
    planned = plan.get("profile")
    if cfg["profiles"]:
        if planned in cfg["profiles"]:
            why = single_line(p.get("profile_reason", ""), LIMIT_COMMENT)
        else:
            why = "the default, since the plan names no profile that exists"
        shown = f"**Profile:** `{profile_name(cfg, planned)}`"
        lines.extend(["", f"{shown}: {why}" if why else shown])
    if by:
        lines.extend(["", by])
    # What the settings choose for the stages to come, not what has run.
    expected = []
    for stage in ("implement", "fix", "review"):
        names = model_names([stage_settings(cfg, stage, planned)["model"]])
        expected.append(f"{stage} {', '.join(names)}")
    lines.extend(["", f"**Expected models:** {' · '.join(expected)}"])
    if p.get("protected"):
        lines.extend(
            ["", "**Only you may change:** " + ", ".join(f"`{x}`" for x in p["protected"])]
        )
    if p.get("parts"):
        parts = [f"{number}. {part['title']}" for number, part in enumerate(p["parts"], 1)]
        lines.extend(["", "**Parts:**", *parts])
    mechanisms = p.get("mechanisms") or []
    # Something new solves these, which needs a person's yes.
    new = [f"- {m['problem']}" for m in mechanisms if needs_consent(m)]
    if new:
        lines.extend(["", "**Gaps to fill:**", *new])
    details = [
        _problem(number, m["problem"], now=m["today"], **{m["action"]: m["how"]})
        for number, m in enumerate(mechanisms, 1)
    ]
    if p.get("implementation_notes"):
        details.extend(["**Steps:**", *p["implementation_notes"]])
    lines.extend(_details(details))
    return clip("\n".join(lines), LIMIT_COMMENT)


def _format_check(check: dict[str, Any]) -> str:
    word = "skipped" if check.get("skipped") else "passed" if check["passed"] else "failed"
    return f"`{check['name']}` {word}"


def format_review_comment(
    review: dict[str, Any], checks: list[dict[str, Any]], by: str = ""
) -> str:
    """Render the thin review summary posted to the pull request. `by` says which models
    reviewed."""
    redactor = Redactor()
    # Keel's App posts this, so a marker in the agent's text would pass for Keel's own state.
    review = inert_markers(review)
    verdict = review.get("verdict", "request_changes")
    badge = "Approved" if verdict == "approve" else "Changes needed"
    lines = [f"{REVIEW_HEADING}: {badge}", "", redactor(review.get("summary", ""))]
    if checks:
        shown = " · ".join(_format_check(c) for c in checks)
        lines.extend(["", f"**Checks:** {shown}"])
    if by:
        lines.extend(["", by])
    details = []
    if review.get("findings"):
        lines.extend(["", "**Findings:**"])
        for number, f in enumerate(review["findings"], 1):
            severity = f.get("severity", "suggestion").capitalize()
            severity = "Needs your yes" if severity == "Consent" else severity
            lines.append(f"{number}. **{severity}:** {redactor(f.get('title', ''))}")
            place = f.get("location", "").replace("`", "")
            body = redactor(f.get("body", ""))
            details.append(f"**Finding {number}:** {body}\n\n**In:** `{place}`")
    for number, m in enumerate(review.get("mechanisms") or [], 1):
        solved_by = redactor(m["solved_by"])
        details.append(_problem(number, redactor(m["problem"]), solved_by=solved_by))
    lines.extend(_details(details))
    return clip("\n".join(lines), LIMIT_COMMENT)


class AcceptRefused(RuntimeError):
    """GitHub will not merge the change by itself."""


def unheld_statuses(
    rules: list[dict[str, Any]], app: int | None = None
) -> tuple[list[str], dict[str, list[dict[str, Any]]]]:
    """Which of Keel's results the rules of a branch do not hold back: those that no rule requires
    from Keel's App, and those that a rule takes from another App, each with such rules. Without
    `app`, the id of Keel's App, any App counts."""
    found: dict[str, list] = {name: [] for name in STATUSES}
    for rule in rules:
        if rule["type"] == "required_status_checks":
            for check in rule["parameters"]["required_status_checks"]:
                if check["context"] in found:
                    found[check["context"]].append((check.get("integration_id"), rule))
    missing, others = [], {}
    for name, required in found.items():
        wrong = [rule for source, rule in required if app and source not in (None, app)]
        if wrong:
            others[name] = wrong
        # Without an App, anyone who may write here could report the result. All rules apply at
        # once, so one that names the App is enough beside one that does not.
        elif not any(source and app in (None, source) for source, _ in required):
            missing.append(name)
    return missing, others


def gate_problem(gh: GitHub, branch: str) -> str:
    """Why the rules of `branch` do not hold back what Keel did not verify, or ""."""
    missing, _ = unheld_statuses(gh.rules(branch))
    if not missing:
        return ""
    return f"The rules of `{branch}` do not require {' and '.join(missing)} from Keel's App"


def accept_change(gh: GitHub, cfg: dict[str, Any], state: dict[str, Any]) -> None:
    """Hand the change to GitHub, the one gate: it merges this version once the rules allow it."""
    try:
        pull = gh.pull(state["change"])
        problem = gate_problem(gh, pull["base"]["ref"])
        if problem:
            raise AcceptRefused(problem)
        gh.auto_merge(pull, state["version"], cfg["hosts"]["github"]["merge_method"])
    except GitHubError as exc:
        raise AcceptRefused(f"GitHub did not take the change: {exc}") from exc


def create_parts(gh: GitHub, cfg: dict[str, Any], number: int) -> None:
    """File the parts of a plan as issues of their own. Each is recorded as soon as it exists,
    so that `/keel split` goes on where a failure stopped it."""
    issue = gh.issue(number)
    labels = [label["name"] for label in issue.get("labels") or []]
    milestone = (issue.get("milestone") or {}).get("number")
    rec, doc = load_issue_state(gh, number, cfg)
    ids: list[int] = []
    for index, part in enumerate(doc["plan"]["parts"]):
        if index < len(doc["parts"]):
            created = gh.issue(doc["parts"][index])
        else:
            body = clip(inert_markers(part["body"]), LIMIT_COMMENT)
            created = gh.create_issue(
                single_line(part["title"], 250),
                f"{body}\n\nPart {index + 1} of #{number}.",
                milestone=milestone,
                labels=labels,
            )
            doc["parts"].append(created["number"])
            save_state(gh, number, doc, existing=rec)
            child = new_state(created["number"], title=part["title"], part_of=number)
            save_state(gh, created["number"], child)
        ids.append(created["id"])
        gh.add_sub_issue(number, created["id"])
        for need in part["needs"]:
            if 1 <= need <= index:
                gh.add_blocked_by(created["number"], ids[need - 1])


def end_split(gh: GitHub, cfg: dict[str, Any], number: int, doc: dict[str, Any]) -> None:
    """Close a split issue whose parts are all closed, or ask a person when none was done."""
    ended = [gh.issue(part) for part in doc["parts"]]
    if not ended or any(part["state"] == "open" for part in ended):
        return
    if len(ended) < len(doc["plan"]["parts"]):  # the job that filed them was cut off
        execute_actions(gh, number, doc, [{"kind": "create_parts"}], cfg)
        return
    if any(part.get("state_reason") == "completed" for part in ended):
        gh.close_issue(number)
        apply_step(gh, number, {"type": "closed"}, cfg)
        return
    fail_item(gh, cfg, number, "Every part of this issue was closed without being done")


def fail_item(gh: GitHub, cfg: dict[str, Any], number: int, message: str) -> None:
    event = {"type": "error", "errorKind": "fatal", "message": message}
    decision = apply_step(gh, number, event, cfg)
    execute_actions(gh, number, decision["state"], decision["actions"], cfg)


def execute_actions(
    gh: GitHub,
    issue_number: int,
    state: dict[str, Any],
    actions: list[dict[str, Any]],
    cfg: dict[str, Any],
    workflow: str = "keel.yml",
    ref: str = "main",
) -> dict[str, Any]:
    """Carry out engine actions on GitHub via the single `GitHub` client, and return the state
    that the item then has: another one than `state` when GitHub refused the change."""
    ended = state
    for action in actions:
        kind = action["kind"]
        if kind == "notify":
            np = state.get("needsPerson") or {}
            text = format_notification(
                # The action has all of it; the state may hold a shorter form.
                action.get("reason") or np.get("reason", "Attention needed"),
                np.get("step") or "Review the run comment and respond.",
                cfg["hosts"]["github"]["notify"],
                action.get("questions"),
            )
            gh.comment(state.get("change") or issue_number, text)
        elif kind == "accept":
            try:
                accept_change(gh, cfg, state)
            except AcceptRefused as exc:
                found = apply_step(gh, issue_number, {"type": "refused", "message": str(exc)}, cfg)
                ended = execute_actions(gh, issue_number, found["state"], found["actions"], cfg)
        elif kind == "create_parts":
            try:
                create_parts(gh, cfg, issue_number)
            except GitHubError as exc:
                why = f"Not every part could be filed; `/keel split` goes on with the rest: {exc}"
                fail_item(gh, cfg, issue_number, why)
        elif kind in ("run_agent", "run_checks_and_review"):
            stage = action.get("stage", "review")
            cmd = "go" if stage == "implement" else stage
            gh.dispatch(
                workflow,
                ref,
                {
                    "command": cmd,
                    "number": str(issue_number),
                    "note": action.get("note", ""),
                    "auto": "true",
                },
            )
    return ended


def publish_stage(
    gh: GitHub,
    cfg: dict[str, Any],
    issue_number: int,
    agent_payload: dict[str, Any],
    patch_file: Path | None = None,
    workdir: Path | None = None,
    base: str = "main",
    workflow: str = "keel.yml",
    ref: str = "main",
    push: bool = False,
    token: str | None = None,
    branch: str = "",
) -> dict[str, Any]:
    """Publish a `plan`, `implement`, or `fix` result and advance state via the engine."""
    _, current_state = load_issue_state(gh, issue_number, cfg)
    if current_state["state"] not in ACTIVE:
        return {"state": current_state, "actions": []}  # nothing waits for this result
    if "error" in agent_payload:
        decision = apply_step(
            gh,
            issue_number,
            failure_event(agent_payload, agent_payload.get("stage", "plan")),
            cfg,
        )
        execute_actions(
            gh, issue_number, decision["state"], decision["actions"], cfg, workflow, ref
        )
        show_state(gh, current_state, decision)
        return {"stage": agent_payload.get("stage"), "error": agent_payload["error"], **decision}

    stage = agent_payload["stage"]
    result = agent_payload["result"]

    if stage == "plan":
        by = _worked("plan", _models(agent_payload))
        gh.comment(issue_number, format_plan_comment(result, cfg, by))
        decision = apply_step(
            gh,
            issue_number,
            {
                "type": "plan_done",
                "plan": result,
                "autopilot": cfg["autopilot"]["enabled"],
            },
            cfg,
        )
        execute_actions(
            gh, issue_number, decision["state"], decision["actions"], cfg, workflow, ref
        )
        return {"stage": "plan", **decision}

    # implement / fix
    branch = branch or issue_branch(issue_number)
    issue = gh.issue(issue_number)
    title = issue.get("title") or f"Issue #{issue_number}"
    names = _models(agent_payload)
    pull, own = None, False
    applied = {
        "applied": False,
        "empty": True,
        "protected": protected_needs(result),
        "conflicts": False,
        "sha": None,
    }
    summary = result.get("summary") or ""
    if result.get("protected") and not applied["protected"]:
        summary += f"\n\nOnly a person may change: {', '.join(result['protected'])}"
    if branch == base:
        applied["error"] = f"Keel does not push to {base}"
    elif result["status"] == "done" and patch_file and workdir and not applied["protected"]:
        pull = open_pull(gh, branch, current_state.get("change"))
        own = bool(pull) and (pull.get("user") or {}).get("login") == app_login(cfg)
        message = f"{title} (#{issue_number})\n\n{summary}".strip()
        if pull and not own:
            # The description of a person's pull request is theirs, so the commit says it.
            message += f"\n\n{WORKED[stage]}: {', '.join(names)}"
        applied = apply_and_commit(
            patch_file=patch_file,
            workdir=workdir,
            branch=branch,
            base=base,
            message=message,
            protected_patterns=cfg.get("protected_paths") or [],
            merged_base=agent_payload.get("mergedBase"),
        )

    pr_number = None
    if applied["applied"]:
        if push and workdir and token:
            push_branch(workdir, branch, token=token)
        if pull:
            pr_number = pull["number"]
            if own:
                name_in_description(gh, pull, stage, names)
        else:
            summary = inert_markers(summary)
            # Only Keel's own lines may look like those on who worked: `name_in_description`.
            summary = re.sub(rf"(?m)^\*\*({'|'.join(WORKED.values())}):\*\*", r"\1:", summary)
            pr_body = f"Closes #{issue_number}\n\n{summary}"
            footer = f"\n\n{_worked(stage, names)}"
            created = gh.create_pull(
                title=title,
                head=branch,
                base=base,
                body=clip(pr_body, LIMIT_COMMENT - len(footer)) + footer,
            )
            pr_number = created["number"]
            copy_issue_fields(gh, issue, pr_number)

    event = {
        "type": "round_done",
        "status": result["status"],
        "blocker": result.get("blocker", ""),
        "error": applied.get("error"),
        "empty": applied["empty"],
        "protected": applied["protected"],
        "conflicts": applied["conflicts"],
        "change": pr_number,
        "version": applied["sha"],
    }
    decision = apply_step(gh, issue_number, event, cfg)
    if decision["state"].get("state") == "needs_person" or applied["conflicts"]:
        execute_actions(
            gh, issue_number, decision["state"], decision["actions"], cfg, workflow, ref
        )
    show_state(gh, current_state, decision)
    return {
        "stage": stage,
        "change": pr_number,
        "version": applied["sha"],
        "conflicts": applied["conflicts"],
        **decision,
    }


def report_round(
    gh: GitHub,
    cfg: dict[str, Any],
    issue_number: int,
    checks_payload: dict[str, Any],
    review_payload: dict[str, Any] | None = None,
    workflow: str = "keel.yml",
    ref: str = "main",
    failed_job: str | None = None,
) -> dict[str, Any]:
    """Post review/statuses, decide outcome via the pure engine, and execute follow-up actions."""
    if failed_job:
        rec, current_state = load_issue_state(gh, issue_number, cfg)
        # A wait means that `publish` recorded the failure already, with when to try again.
        if rec and current_state.get("state") in ACTIVE and not current_state.get("wait"):
            decision = apply_step(
                gh,
                issue_number,
                {
                    "type": "error",
                    "errorKind": "fatal",
                    "message": f"Pipeline job `{failed_job}` failed before completing this round.",
                },
                cfg,
            )
            execute_actions(
                gh, issue_number, decision["state"], decision["actions"], cfg, workflow, ref
            )
            if decision["state"]["state"] == "needs_person":
                show_state(gh, current_state, decision)
            return decision
        return {"state": current_state, "actions": []}

    rec, current = load_issue_state(gh, issue_number, cfg)
    if current["state"] not in ("checking", "reviewing"):
        return {"state": current, "actions": []}  # nothing waits for these results
    issue = gh.issue(issue_number)
    if closed_last(issue, current.get("commandAt")):
        return end_item(gh, cfg, issue, current, rec.url)
    change = current["change"]
    review_payload = review_payload or {}
    review = review_payload.get("result")
    pull = gh.pull(change)
    head = pull["head"]["sha"]
    checks_ok = checks_payload.get("passed") is True
    checks = state_checks(checks_payload)
    if pull.get("merged"):
        event = {"type": "accepted"}
    elif head != current["version"]:
        event = {"type": "moved", "version": head}
    else:
        # Of the whole change, since a person may have pushed to it too.
        files = gh.changed_files(pull["base"]["ref"], head)
        touched = [f[key] for f in files for key in ("filename", "previous_filename") if key in f]
        protected = find_protected(touched, cfg["protected_paths"])
        event = verify_event(checks_payload, review_payload, protected)
    found = apply_step(gh, issue_number, event, cfg)
    if event["type"] == "verify_done" and event["version"] == head:
        # GitHub merges on these, so only the engine's word turns the second one green. They
        # come after `accept`: GitHub takes no change that it could merge at once.
        verified = found["state"]["state"] in ("accepting", "ready")
        shown = review or {"summary": "Project checks failed."}
        # No model reviewed anything else.
        by = _worked("review", _models(review_payload)) if review else ""
        gh.comment(change, format_review_comment(shown, checks, by))
        after = execute_actions(
            gh, issue_number, found["state"], found["actions"], cfg, workflow, ref
        )
        if found["state"]["state"] == "ready":
            # Keel may have handed over an earlier version, and GitHub would merge this one too.
            # When GitHub refuses, the run ends here, before anything turns green.
            gh.stop_auto_merge(pull)
        for name, passed in zip(STATUSES, (checks_ok, verified), strict=True):
            state = "success" if passed else "failure"
            gh.set_status(head, name, state, STATES[after["state"]], found["link"])
        # A sweep may have ended the item just before the approval, and does not look again. One
        # that notices a later closing comes after the approval, and takes it back.
        issue = gh.issue(issue_number)
        if verified and closed_last(issue, current.get("commandAt")):
            return end_item(gh, cfg, issue, found["state"], found["link"])
        return found
    execute_actions(gh, issue_number, found["state"], found["actions"], cfg, workflow, ref)
    # For a round that goes on, the run that starts it says what it does.
    if found["state"]["state"] == "needs_person":
        show_state(gh, current, found)
    return found


def cache_key(cfg: dict[str, Any], workdir: Path) -> str:
    """The key of the cache, which changes with the content of its `key_files`, or "" without."""
    cache = cfg["hosts"]["github"]["cache"]
    patterns = cache["key_files"]
    if not patterns or not cache["paths"]:
        return ""
    digest = hashlib.sha256()
    for name in sorted(names(git(workdir, "ls-files", "-z"))):
        path = workdir / name
        if path.is_file() and unaffected([name], patterns):
            digest.update(f"{name}\0{path.stat().st_size}\0".encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:32]


def active_milestone(gh: GitHub, cfg: dict[str, Any]) -> dict[str, Any] | None:
    scope = cfg["hosts"]["github"]["autopilot_scope"]
    if cfg["autopilot"]["enabled"] and scope == "milestone":
        return pick_milestone(gh.milestones())
    return None


def _happened(
    gh: GitHub, doc: dict[str, Any], pull: dict[str, Any] | None, now: datetime
) -> dict[str, Any] | None:
    """What the engine has not heard of an item yet, such as the end of a run that died."""
    status = doc["state"]
    waited = now - (parse_iso(doc.get("since")) or now)
    if pull and pull.get("merged") and status != "accepted":
        return {"type": "accepted"}
    if status in ACTIVE and not doc.get("wait") and waited > LOST_AFTER:
        run = re.search(r"/runs/(\d+)", doc.get("lastRun") or "")
        if not run or gh.run(int(run[1])).get("status") == "completed":
            message = "The run ended without a word"
            return {"type": "error", "errorKind": "transient", "message": message}
    if not pull or status not in ("accepting", "ready"):
        return None
    if pull.get("state", "open") != "open":
        return {"type": "refused", "message": "The pull request was closed"}
    if pull["head"]["sha"] != doc["version"]:
        return {"type": "moved", "version": pull["head"]["sha"]}
    if pull.get("mergeable") is False or pull.get("mergeable_state") == "dirty":
        return {"type": "moved", "conflicts": True}
    if status == "accepting" and waited > ACCEPT_WITHIN:
        message = "GitHub has not merged the pull request for a day; its page says why"
        return {"type": "refused", "message": message}
    return None


def read_items(
    gh: GitHub, cfg: dict[str, Any], now: str | None = None
) -> tuple[list[dict[str, Any]], str | None]:
    """The open issues, and the pull requests that a person gave a command without an issue, as
    `plan_sweep` reads them, and the milestone autopilot works on.
    Changes nothing, so `keel status` shows what the next sweep sees."""
    login = app_login(cfg)
    active = active_milestone(gh, cfg)
    current = parse_iso(now) or datetime.now(UTC)
    items: list[dict[str, Any]] = []
    for iss in gh.open_issues():
        number = iss["number"]
        # The list says how many comments there are, which saves a call for most new issues.
        comments = gh.comments(number) if iss.get("comments", 1) else []
        rec = find_state(comments, expected_login=login)
        doc = rec.doc if rec else None
        is_pull = "pull_request" in iss
        if is_pull and not doc:
            continue
        pull = gh.pull(doc["change"]) if doc and doc.get("change") else None
        trusted, blockers = False, []
        startable = (doc or {}).get("state", "new") == "new"
        if cfg["autopilot"]["enabled"] and startable and not is_pull:
            # An association such as MEMBER does not say that its holder may write here. Keel
            # itself files the parts of a split and the failures of CI.
            author = (iss.get("user") or {}).get("login") or ""
            trusted = (login is not None and author == login) or (
                iss.get("author_association") in ("OWNER", "MEMBER", "COLLABORATOR")
                and gh.can_write(author)
            )
            if trusted:
                blockers = [b["number"] for b in gh.blocked_by(number) if b.get("state") == "open"]
        items.append(
            {
                "number": number,
                "title": iss.get("title") or "",
                "labels": [lbl["name"] for lbl in iss.get("labels") or []],
                "milestone": (iss.get("milestone") or {}).get("title"),
                "blocked_by": blockers,
                "trusted": trusted,
                "state": doc,
                "happened": _happened(gh, doc, pull, current) if doc else None,
            }
        )
    return items, active["title"] if active else None


def end_closed(gh: GitHub, cfg: dict[str, Any], now: datetime) -> None:
    """End the items that were closed. GitHub may cancel the run that a closed issue starts, so
    every sweep looks at all that closed lately. A person's command after the closing goes first,
    until nothing has happened to the item for a day. What GitHub refuses for one item does not
    stop the rest."""
    since = (now - CLOSED_WITHIN).strftime("%Y-%m-%dT%H:%M:%SZ")
    for issue in gh.closed_issues(since):
        if not issue.get("comments", 1):
            continue
        try:
            rec, doc = load_issue_state(gh, issue["number"], cfg)
            if not rec or doc["state"] in ("closed", "accepted"):
                continue
            if not closed_last(issue, doc.get("commandAt")):
                if now - parse_iso(doc["since"]) < ACCEPT_WITHIN:
                    continue
            end_item(gh, cfg, issue, doc, rec.url)
        except GitHubError as exc:
            print(f"warning: could not end #{issue['number']}: {exc}", file=sys.stderr)


def run_sweep(
    gh: GitHub,
    cfg: dict[str, Any],
    workflow: str,
    ref: str,
    now: str | None = None,
) -> list[dict[str, Any]]:
    """End closed items, read open issues, run `plan_sweep`, and dispatch commands."""
    # First, since GitHub may merge the change of a closed issue at any moment.
    end_closed(gh, cfg, parse_iso(now) or datetime.now(UTC))
    watch(gh, cfg, ref, (active_milestone(gh, cfg) or {}).get("number"))
    items, active = read_items(gh, cfg, now)
    for item in items:
        if (item["state"] or {}).get("state") == "split":
            end_split(gh, cfg, item["number"], item["state"])
    by_number = {item["number"]: item for item in items}
    planned = plan_sweep(items, cfg, now=now, active_milestone=active)
    for d in planned:
        item = by_number[d["number"]]
        if "event" in d:
            found = apply_step(gh, d["number"], d["event"], cfg)
            execute_actions(gh, d["number"], found["state"], found["actions"], cfg, workflow, ref)
            if found["state"]["state"] == "needs_person":
                show_state(gh, item["state"], found)
            continue
        note = d.get("note", "")
        inputs = {"command": d["command"], "number": str(d["number"]), "note": note, "auto": "true"}
        gh.dispatch(workflow, ref, inputs)
        # Record it now: the run takes a while to start, and until then the next sweep would
        # start the same item again.
        event = {"type": "command", "command": d["command"], "note": note, "auto": True}
        apply_step(gh, d["number"], event, cfg, title=item["title"])
    return planned
