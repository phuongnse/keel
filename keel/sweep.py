"""Thin sweep planner: does exactly three things.

1. Tell the engine what happened to an item while no run looked at it (see `read_items`).
2. Resume or retry items whose timed wait has expired.
3. When `autopilot.enabled` is true and running items < `max_parallel`, start the next eligible
   open issue that nobody has started yet (ordered by priority labels, then issue number).

Pure function — returns dispatch intents so callers can test it without touching GitHub.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from .config import is_held, priority_rank
from .engine.decide import ACTIVE


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _stage_to_command(stage: str | None) -> str:
    if stage == "implement":
        return "go"
    if stage == "fix":
        return "fix"
    if stage == "review":
        return "review"
    return "plan"


def pick_milestone(milestones: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The milestone autopilot works on: of the open ones that have open issues, the one due
    first, then the oldest."""
    found = [m for m in milestones if m.get("open_issues")]
    if not found:
        return None
    return min(found, key=lambda m: (not m.get("due_on"), m.get("due_on") or "", m["number"]))


def plan_sweep(
    items: list[dict[str, Any]],
    cfg: dict[str, Any],
    now: str | None = None,
    active_milestone: str | None = None,
) -> list[dict[str, Any]]:
    """Compute the list of dispatches a sweep should send.

    Each item dict holds:
      - number (int)
      - labels (list[str])
      - milestone (str | None)
      - blocked_by (list[int])
      - trusted (bool)
      - state (dict | None)  # Keel state document
      - happened (dict | None)  # An event the engine has not heard of
    """
    current = parse_iso(now) or datetime.now(UTC)
    dispatches: list[dict[str, Any]] = []
    running = 0

    for item in items:
        st = item.get("state") or {}
        if st.get("state") in ACTIVE and not st.get("wait"):
            running += 1

    # 1. What happened meanwhile.
    news = [item for item in items if item.get("happened")]
    for item in news:
        # On a held item Keel starts no round, but it still notes how a run or a change ended.
        if item["happened"]["type"] != "moved" or not is_held(cfg, item.get("labels") or []):
            event = item["happened"]
            dispatches.append({"reason": event["type"], "event": event, "number": item["number"]})
    items = [item for item in items if not item.get("happened")]

    # 2. Resume / retry due waits.
    for item in items:
        st = item.get("state") or {}
        wait = st.get("wait")
        if not wait or is_held(cfg, item.get("labels") or []):
            continue
        until = parse_iso(wait.get("until"))
        if until and until <= current:
            cmd = _stage_to_command(wait.get("stage"))
            resume = {
                "reason": wait.get("kind", "resume"),
                "command": cmd,
                "number": item["number"],
            }
            if st.get("note"):
                resume["note"] = st["note"]
            dispatches.append(resume)
            running += 1

    # 3. Autopilot: start eligible open issues while slots remain.
    if not cfg["autopilot"]["enabled"]:
        return dispatches

    max_parallel = cfg["autopilot"]["max_parallel"]
    if running >= max_parallel:
        return dispatches
    scope = cfg["autopilot"]["scope"]
    candidates = []
    for item in items:
        if not item.get("trusted", False):
            continue
        if is_held(cfg, item.get("labels") or []):
            continue
        if item.get("blocked_by"):
            continue
        if scope == "milestone" and (
            active_milestone is None or item.get("milestone") != active_milestone
        ):
            continue
        if (item.get("state") or {}).get("state", "new") != "new":
            continue
        candidates.append(item)

    candidates.sort(key=lambda it: (priority_rank(cfg, it.get("labels") or []), it["number"]))
    for item in candidates:
        if running >= max_parallel:
            break
        dispatches.append(
            {
                "reason": "autopilot",
                "command": "plan",
                "number": item["number"],
            }
        )
        running += 1

    return dispatches
