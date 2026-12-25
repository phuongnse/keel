"""Single work-item state document stored in one GitHub App comment (`<!-- keel:state -->`).

During `0.x`, there is a single schema version (1) edited in place — no legacy migration chain.
Hard security invariant: markers only count in comments authored by Keel's GitHub App (never the
Actions bot or humans) that nobody else edited beyond task-list checkboxes.
"""

from __future__ import annotations

import base64
import copy
import json
import re
from dataclasses import dataclass
from typing import Any

from .engine.decide import SCHEMA_VERSION
from .engine.decide import new_state as new_state  # its callers find it beside the document
from .textutil import LIMIT_COMMENT, clip, clip_start

STATE_HEADING = "### Keel state"
PLAN_HEADING = "### Keel plan"
REVIEW_HEADING = "### Keel review"
NEEDS_HEADING = "### Keel needs you"
MARKER_RE = re.compile(r"<!--\s*keel:state\s+([A-Za-z0-9+/=]+)\s*-->")
INERT_RE = re.compile(r"<!--(\s*keel:)", re.I)
CHECKBOX_RE = re.compile(r"^(\s*[-*]\s+)\[[ xX]\]", re.M)
# The bytes of JSON that each long field has, so that one cannot crowd out another. The document
# is stored as base64, so a comment holds three quarters of its characters as such bytes: the
# rest of those is for Keel's own fields.
ROOM = {"plan": 28_000, "note": 8_000, "lastFindings": 9_000}
# How short `fit` makes a text, one size after the other until the comment is small enough.
SHORTER = (8_000, 4_000, 2_000, 1_000, 500, 100)

# Every state, and what its comment tells a person.
STATES = {
    "new": "Not started",
    "planning": "Writing a plan",
    "awaiting_approval": "Plan ready",
    "split": "Split into parts",
    "working": "Making the change",
    "checking": "Checking the change",
    "reviewing": "Checking the change",
    "fixing": "Fixing the change",
    "ready": "Ready to merge",
    "accepting": "Merging the change",
    "accepted": "Done",
    "needs_person": "Needs you",
    "closed": "Closed",
}


def unticked(text: str) -> str:
    """Normalize line endings and checkbox states so ticking a box leaves text equal."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return CHECKBOX_RE.sub(r"\1[ ]", normalized)


def is_bot(login: str | None) -> bool:
    """True for GitHub App bot logins (never github-actions[bot])."""
    if not login:
        return False
    low = login.lower()
    if low in ("github-actions", "github-actions[bot]"):
        return False
    return low.endswith("[bot]")


def by_bot(comment: dict[str, Any]) -> bool:
    """True when comment author is a GitHub App bot (or matches expected app login)."""
    user = comment.get("user") or {}
    login = user.get("login") or ""
    user_type = user.get("type") or ""
    if user_type == "Bot" and is_bot(login):
        return True
    return is_bot(login)


def record_editors(revisions: list[tuple[str, str | None]]) -> list[str]:
    """Logins that edited a comment beyond checkbox toggles, sorted."""
    found: set[str] = set()
    previous: str | None = None
    for index, (login, text) in enumerate(revisions):
        if index == 0 or text is None or previous is None or unticked(text) != unticked(previous):
            found.add(login)
        previous = text
    return sorted(found)


def changed_by(comment: dict[str, Any]) -> list[str]:
    """Non-bot logins that changed a comment beyond checkbox toggles."""
    return sorted({login for login in comment.get("editors") or () if not is_bot(login)})


def bot_record(comment: dict[str, Any], expected_login: str | None = None) -> bool:
    """True only if comment is authored by Keel's App and untampered by non-bots."""
    if not by_bot(comment):
        return False
    if expected_login:
        author = ((comment.get("user") or {}).get("login") or "").lower()
        if author != expected_login.lower():
            return False
    return not changed_by(comment)


def inert_markers(value: Any) -> Any:
    """Prevent untrusted text from opening a `<!-- keel:` marker."""
    if isinstance(value, str):
        return INERT_RE.sub(r"‹!--\1", value)
    if isinstance(value, list):
        return [inert_markers(item) for item in value]
    if isinstance(value, dict):
        return {k: inert_markers(v) for k, v in value.items()}
    return value


def say(step: str) -> str:
    """The engine's `{go}` as a person types it in a comment."""
    return re.sub(r"\{(\w+)\}", r"`/keel \1`", step)


def _packed(value: Any) -> bytes:
    """`value` as the document stores it."""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return text.encode("utf-8")


def too_long(field: str, value: Any) -> str:
    """How much longer than its share `value` of `field` is, or ""."""
    size = len(_packed(value))
    return f"{size:,} bytes, and at most {ROOM[field]:,} fit" if size > ROOM[field] else ""


def encode_state(doc: dict[str, Any]) -> str:
    return base64.b64encode(_packed(doc)).decode("ascii")


def decode_state(body: str) -> dict[str, Any] | None:
    match = MARKER_RE.search(body or "")
    if not match:
        return None
    try:
        data = json.loads(base64.b64decode(match.group(1)).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or data.get("schemaVersion") != SCHEMA_VERSION:
        return None
    if data.get("state") not in STATES:
        return None
    return data


def render_state(doc: dict[str, Any]) -> str:
    """Render the human-readable state comment with its hidden state marker."""
    lines = [f"{STATE_HEADING}: {STATES[doc['state']]}"]
    asked = doc.get("needsPerson") or {}
    if asked.get("reason"):
        lines.extend(["", inert_markers(asked["reason"])])
    if asked.get("step"):
        lines.extend(["", f"**Next step:** {inert_markers(say(asked['step']))}"])
    if doc.get("wait"):
        w = doc["wait"]
        lines.extend(["", f"**Tries again:** after {w.get('until')} (`{w.get('kind')}`)"])
    links = []
    if doc.get("change") and doc["change"] != doc["item"]:  # else it is the page one is on
        links.append(f"**Pull request:** #{doc['change']}")
    if doc.get("parts"):
        links.append("**Parts:** " + ", ".join(f"#{number}" for number in doc["parts"]))
    if doc.get("lastRun"):
        links.append(f"**Run:** [log]({inert_markers(str(doc['lastRun']))})")
    if links:
        lines.extend(["", *links])
    lines.extend(["", f"<!-- keel:state {encode_state(doc)} -->"])
    return "\n".join(lines)


def fit(doc: dict[str, Any]) -> dict[str, Any]:
    """`doc` as it fits in its comment. Only what can be read again elsewhere gets shorter, and
    says so: the output of checks, and why Keel stopped, which the message to a person has in
    full."""
    if len(render_state(doc)) <= LIMIT_COMMENT:
        return doc
    doc = copy.deepcopy(doc)
    for size in SHORTER:
        for check in doc.get("lastChecks") or []:
            if check.get("output"):
                check["output"] = clip_start(check["output"], size)
        asked = doc.get("needsPerson")
        if asked:
            asked["reason"] = clip(asked["reason"], size)
        if len(render_state(doc)) <= LIMIT_COMMENT:
            return doc
    raise ValueError(
        f"The state of item {doc['item']} does not fit in a comment: it takes "
        f"{len(render_state(doc)):,} characters, and at most {LIMIT_COMMENT:,} fit"
    )


@dataclass
class StateRecord:
    comment_id: int
    doc: dict[str, Any]
    # The comment's page, as GitHub names it, for those who link to it.
    url: str | None = None


def find_state(
    comments: list[dict[str, Any]], expected_login: str | None = None
) -> StateRecord | None:
    """Find the latest trusted state document among an issue's comments."""
    for comment in reversed(comments):
        if not bot_record(comment, expected_login):
            continue
        doc = decode_state(comment.get("body") or "")
        if doc is not None:
            return StateRecord(comment_id=comment["id"], doc=doc, url=comment.get("html_url"))
    return None
