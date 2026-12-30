"""What the issues of GitHub mean for the engine's `next`: labels and milestones say which one is
held, which one autopilot may start and which one comes first. The engine decides the rest."""

from __future__ import annotations

from typing import Any

from .program import call_engine


def is_held(cfg: dict, labels: list[str]) -> bool:
    label_rules = cfg["hosts"]["github"]["labels"]
    return any(label_rules.get(lbl, {}).get("hold") for lbl in labels)


def priority_rank(cfg: dict, labels: list[str]) -> int:
    prio = cfg["hosts"]["github"]["priority"]
    ranks = [prio.index(lbl) for lbl in labels if lbl in prio]
    return min(ranks) if ranks else len(prio)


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
    """What the engine says is next for `items`: a `command` to dispatch, or an `event` to tell it.
    Each item has:
    - number (int)
    - labels (list[str])
    - milestone (str | None)
    - blocked_by (list[int])
    - trusted (bool)
    - state (dict | None)  # Keel state document
    - happened (dict | None)  # An event the engine has not heard of
    """
    everywhere = cfg["hosts"]["github"]["autopilot_scope"] != "milestone"

    def startable(item: dict[str, Any]) -> bool:
        if not item.get("trusted") or item.get("blocked_by"):
            return False
        return everywhere or bool(active_milestone and item.get("milestone") == active_milestone)

    def order(item: dict[str, Any]) -> tuple[int, int]:
        return priority_rank(cfg, item.get("labels") or []), item["number"]

    request: dict[str, Any] = {
        "items": [
            {
                "item": item["number"],
                "state": item.get("state"),
                "event": item.get("happened"),
                "held": is_held(cfg, item.get("labels") or []),
                "startable": startable(item),
            }
            for item in sorted(items, key=order)
        ],
        "config": {"autopilot": cfg["autopilot"]},
    }
    if now:
        request["now"] = now
    planned = []
    for step in call_engine("next", request)["next"]:
        event = step["event"]
        what = {"event": event}
        if event["type"] == "command":
            what = {key: event[key] for key in ("command", "note") if key in event}
        planned.append({"number": step["item"], "reason": step["reason"], **what})
    return planned
