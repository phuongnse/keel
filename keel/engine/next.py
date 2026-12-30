"""What to do next among all items of a host: given `(items, config, now)`, the events to send.

The host asks this from time to time, since nothing happens to an item that waits or was never
started. It says what only it can know: what it keeps, what holds an item back and in which order
to start new ones. No I/O.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from .decide import ACTIVE, COMMANDS, Doc, clock


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _command(stage: str | None, note: str = "") -> Doc:
    """The command that runs `stage`, as the host gives it by itself."""
    name = next((name for name, (_, runs) in COMMANDS.items() if runs == stage), "plan")
    return {"type": "command", "command": name, "auto": True, **({"note": note} if note else {})}


def next_steps(items: list[Doc], config: Doc, now: str | None = None) -> list[Doc]:
    """The events to send, each with its `item` and the `reason`:

    1. What happened to an item that the engine has not heard of yet.
    2. The command again for an item whose wait is over.
    3. With autopilot, a plan for new items, in the order given, while fewer than `max_parallel`
       are being worked on.
    """
    current = clock(now)
    found: list[Doc] = []

    def send(item: Doc, reason: str, event: Doc) -> None:
        found.append({"item": item["item"], "reason": reason, "event": event})

    def state(item: Doc) -> Doc:
        return item.get("state") or {}

    running = sum(state(i).get("state") in ACTIVE and not state(i).get("wait") for i in items)
    for item in items:
        # On a held item no round starts, but how a run or a change ended still counts.
        event = item.get("event")
        if event and not (event["type"] == "moved" and item.get("held")):
            send(item, event["type"], event)
    quiet = [item for item in items if not item.get("event") and not item.get("held")]
    for item in quiet:
        wait = state(item).get("wait") or {}
        until = parse_iso(wait.get("until"))
        if until and until <= current:
            reason = wait.get("kind", "resume")
            send(item, reason, _command(wait.get("stage"), state(item).get("note") or ""))
            running += 1
    autopilot: dict[str, Any] = config["autopilot"]
    if autopilot["enabled"]:
        new = [i for i in quiet if i.get("startable") and state(i).get("state", "new") == "new"]
        for item in new[: max(0, autopilot["max_parallel"] - running)]:
            send(item, "autopilot", _command("plan"))
    return found
