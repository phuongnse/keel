"""`keel status`: read-only view of open items, waits, and what the next sweep would start."""

from __future__ import annotations

from typing import Any

from .github import GitHub
from .runner import read_items
from .state import say
from .sweep import is_held, plan_sweep


def collect_status(gh: GitHub, cfg: dict[str, Any]) -> dict[str, Any]:
    """Summarize the open issues as the next sweep will read them."""
    items, active = read_items(gh, cfg)
    rows = []
    needs_person = []
    for item in items:
        doc = item["state"] or {}
        shown = {"number": item["number"], "title": item["title"]}
        rows.append(
            {
                **shown,
                "state": doc.get("state", "new"),
                "pr": doc.get("change"),
                "wait": doc.get("wait"),
                "hold": is_held(cfg, item["labels"]),
            }
        )
        if doc.get("state") == "needs_person":
            asked = doc["needsPerson"]
            needs_person.append({**shown, "reason": asked["reason"], "step": say(asked["step"])})
    scope = cfg["hosts"]["github"]["autopilot_scope"]
    return {
        "issues": rows,
        "needs_person": needs_person,
        "autopilot": {**cfg["autopilot"], "scope": scope},
        "next": plan_sweep(items, cfg, active_milestone=active),
    }
