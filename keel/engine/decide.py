"""Pure decisions for one work item: given `(state, event, config)`, what is next.

The engine does not know where it runs. It speaks of a *change*, its *version* and *accepting*
it; the host says what those are, such as a pull request, its head commit and its merge. No I/O.

- A result counts only while the item waits for it, so late, lost and doubled ones do no harm.
- A change is accepted only on checks and a whole review of the version it has now, and only the
  host says that it was accepted.
- Every automatic round is counted. When they run out, or a person has to decide, the item stops
  until that person gives a command.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

Doc = dict[str, Any]

# command -> (state while it runs, stage)
COMMANDS = {
    "plan": ("planning", "plan"),
    "go": ("working", "implement"),
    "fix": ("fixing", "fix"),
    "review": ("reviewing", "review"),
}
# The states in which a run works on the item, and the stage to run again when that run is lost.
ACTIVE = {**{state: stage for state, stage in COMMANDS.values()}, "checking": "review"}
# The states that only a person leaves.
STOPPED = ("needs_person", "awaiting_approval", "split", "accepted", "closed")
# Every state of an item.
KNOWN_STATES = ("new", "accepting", "ready", *ACTIVE, *STOPPED)
SCHEMA_VERSION = 1
PARTS_LIMIT = 10
# Waits in a row for a usage limit that lets no work through.
LIMIT_WAITS = 50


def new_state(item: int | str, title: str = "", part_of: int | str | None = None) -> dict[str, Any]:
    """Create the initial state document for a work item."""
    return {
        "schemaVersion": SCHEMA_VERSION,
        "revision": 0,
        "item": item,
        "title": title[:256],
        "state": "new",
        # The change that does the work, and its version, as the host names them.
        "change": None,
        "version": None,
        "plan": None,
        # The items that this one was split into, and the item that it is part of.
        "parts": [],
        "partOf": part_of,
        "note": "",
        "fixRounds": 0,
        "movedRounds": 0,
        "retryCount": 0,
        "limitWaits": 0,
        "since": None,
        # When a person last gave a command. Empty as long as no person has.
        "commandAt": None,
        "wait": None,
        "needsPerson": None,
        # What the last review found, what earlier ones found that it did not raise again, and
        # the version that it saw whole.
        "lastFindings": [],
        "pastFindings": [],
        "reviewedVersion": None,
        "lastChecks": [],
        # The run of those checks, whose log has their whole output.
        "lastChecksRun": None,
        "lastRun": None,
    }


def clock(now: str | None) -> datetime:
    """The time that a host sent, or the engine's own."""
    if not now:
        return datetime.now(UTC)
    found = datetime.fromisoformat(now.replace("Z", "+00:00"))
    return found.astimezone(UTC) if found.tzinfo else found.replace(tzinfo=UTC)


def _iso_after(now: str | None, minutes: int) -> str:
    return (clock(now) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to(state: Doc, status: str, *actions: Doc, **fields: Any) -> Doc:
    """The decision to go to `status`. Nothing of an earlier stop or wait is left."""
    new = copy.deepcopy(state)
    new.update(state=status, wait=None, needsPerson=None, **fields)
    new["revision"] = int(new.get("revision", 0)) + 1
    return {"state": new, "actions": list(actions)}


def _ask(
    state: Doc,
    reason: str,
    step: str,
    status: str = "needs_person",
    questions: list[Doc] | None = None,
    **fields: Any,
) -> Doc:
    """Stop for a person. In `step`, `{go}` stands for the command, which the host writes out."""
    notify = {"kind": "notify", "reason": reason, "questions": questions or []}
    found = _to(state, status, notify, **fields)
    found["state"]["needsPerson"] = {"reason": reason, "step": step}
    return found


def _check(state: Doc, **fields: Any) -> Doc:
    return _to(state, "checking", {"kind": "run_checks_and_review"}, **fields)


def _run(state: Doc, stage: str, note: str, **fields: Any) -> Doc:
    status = "fixing" if stage == "fix" else "working"
    return _to(state, status, {"kind": "run_agent", "stage": stage, "note": note}, **fields)


def approves(review: Doc) -> bool:
    """Nothing but an explicit approval approves, and only when no finding is more than a
    suggestion or a weakness from before the change."""
    findings = review.get("findings") or []
    return review.get("verdict") == "approve" and all(
        f["severity"] in ("suggestion", "existing") for f in findings
    )


def _settled(state: Doc, found: list[Doc]) -> list[Doc]:
    """What earlier reviews found and this one did not raise again, the oldest first. A review
    numbers what it was told: the findings of the last review, then the settled ones."""
    last, past = state.get("lastFindings") or [], state.get("pastFindings") or []
    again = {f.get("number") for f in found if f.get("origin") == "earlier"}
    open_still = [f for n, f in enumerate(last, 1) if n not in again]
    stay = [f for n, f in enumerate(past, len(last) + 1) if n not in again]
    return stay + [{key: f.get(key, "") for key in ("title", "location")} for f in open_still]


def _command(state: Doc, event: Doc, config: Doc) -> Doc:
    command, note = event["command"], event.get("note", "")
    if event.get("auto") and state["state"] in STOPPED:
        return {"state": state, "actions": []}
    if not event.get("auto"):
        state = {**state, "commandAt": event.get("at")}
    if command == "split":
        parts = (state.get("plan") or {}).get("parts") or []
        if not 2 <= len(parts) <= PARTS_LIMIT or state.get("change"):
            reason = "There is no plan with parts to split this into"
            return _ask(state, reason, "{plan} with what to split.")
        return _to(state, "split", {"kind": "create_parts"})
    if event.get("noteTooLong"):
        # Only the host knows what it can keep. Work on part of a note would not be what the
        # person asked for, so nothing starts.
        reason = f"The note is too long to keep, so nothing was started: {event['noteTooLong']}"
        step = (
            "Put the text in a comment, which every agent reads, then give "
            f"{{{command}}} with a short note or none."
        )
        return _ask(state, reason, step)
    status, stage = COMMANDS[command]
    # The note is kept so that a retry after a wait still knows what the person asked for.
    fields = {key: event[key] for key in ("change", "version") if key in event}
    fields["note"] = note
    if not event.get("auto"):
        # Only a person renews the budget: Keel's own rounds must use it up.
        fields.update(retryCount=0, limitWaits=0, fixRounds=0, movedRounds=0)
    if stage == "review":
        if not fields.get("change", state.get("change")):
            return _ask(state, "There is no open change to check and review", "{go} to make one.")
        return _to(state, status, {"kind": "run_checks_and_review"}, **fields)
    return _to(state, status, {"kind": "run_agent", "stage": stage, "note": note}, **fields)


def needs_consent(mechanism: Doc) -> bool:
    """Whether a person has to agree to what a plan does about a problem: to anything new, but
    not to a test, document or setting, which only comes with a solution."""
    comes_along = mechanism.get("kind") in ("test", "document", "setting")
    return mechanism["action"] == "new" and not comes_along


def _plan_done(state: Doc, event: Doc, config: Doc) -> Doc:
    plan = event["plan"]
    parts = plan.get("parts") or []
    kept = {"plan": plan, "retryCount": 0, "limitWaits": 0}
    # A person who asked for the plan has yet to agree to it, whatever autopilot may start.
    unasked = event.get("autopilot") and not state.get("commandAt")
    if plan.get("status") == "blocked":
        # Paths that a plan names without this are a remark, which needs no person to go on.
        return _ask(
            state,
            f"Plan requires protected paths: {', '.join(plan['protected']) or 'it names none'}",
            "Make this change by hand (or split the non-protected part into its own item).",
            questions=plan.get("questions"),
            **kept,
        )
    if plan.get("questions"):
        return _ask(
            state,
            f"Plan has {len(plan['questions'])} question(s) that need your decision",
            "Answer in a comment, then {plan} (or {go} if satisfied).",
            questions=plan["questions"],
            **kept,
        )
    if len(parts) > 1:
        alone = not state.get("partOf") and not state.get("change")
        if unasked and len(parts) <= PARTS_LIMIT and alone:
            return _to(state, "split", {"kind": "create_parts"}, **kept, parts=[])
        return _ask(
            state,
            f"The plan splits this into {len(parts)} parts",
            "{split} to file the parts as items of their own, {go} to do it as one change, or "
            "{plan} with what to leave out.",
            **kept,
            parts=[],
        )
    new = [m["problem"] for m in plan.get("mechanisms") or [] if needs_consent(m)]
    if new:
        # An agent never allows itself what needs a person's yes, whatever autopilot may start.
        return _ask(
            state,
            f"The plan adds something new where nothing could be improved: {'; '.join(new)}",
            "{go} to agree, or {plan} with what to improve instead.",
            **kept,
        )
    if unasked:
        return _run(state, "implement", "", **kept)
    found = _to(state, "awaiting_approval", **kept)
    step = "{go} to start, or {plan} with what to change."
    found["state"]["needsPerson"] = {"reason": "", "step": step}
    return found


def _round_done(state: Doc, event: Doc, config: Doc) -> Doc:
    kept = {key: event.get(key) or state.get(key) for key in ("change", "version")}
    reason = ""
    if event.get("status") == "blocked":
        reason = event.get("blocker") or "Agent stopped as blocked"
    if event.get("protected"):
        # The blocker names no files, and nothing else of a blocked round reaches a person.
        # The paths come first, since a host may cut a long reason short. Guidance does not
        # get past a protected path, so the next step is the change made by hand and a review.
        named = f"Change requires protected paths: {', '.join(event['protected'])}"
        step = (
            "Make the protected change by hand, then {review} on the change that holds it. "
            "{fix} helps only with instructions that do without the protected paths."
        )
        return _ask(state, f"{named}. {reason}" if reason else named, step, **kept)
    if reason:
        return _ask(state, reason, "Reply with guidance, then {fix} with instructions.", **kept)
    failure = ""
    if event.get("error"):
        failure = f"The change could not be applied: {event['error']}"
    elif event.get("empty") and not kept["change"]:
        failure = "The agent finished without changing any file"
    if failure:
        return _ask(state, failure, "Check the run log, then {go} or {fix}.", **kept)
    kept.update(retryCount=0, limitWaits=0)
    if event.get("conflicts"):
        return _moved({**state, **kept}, event, config)
    return _check(state, **kept)


def _moved(state: Doc, event: Doc, config: Doc) -> Doc:
    """The change, or what it is based on, is no longer what was looked at."""
    limits = config["conflicts"]
    rounds = state.get("movedRounds", 0)
    fields = {"movedRounds": rounds + 1}
    if event.get("version"):
        fields["version"] = event["version"]
    if event.get("conflicts"):
        if limits["auto_resolve"] and rounds < limits["max_rounds"]:
            return _run(state, "fix", "Resolve the conflicts with the base.", **fields)
        return _ask(state, "The change conflicts with its base", "Resolve them, then {review}.")
    if rounds < limits["max_rounds"]:
        return _check(state, **fields)
    reason = "The change keeps moving while Keel looks at it"
    version = event.get("version") or state.get("version")
    return _ask(state, reason, "{review} when it rests.", version=version)


def _verify_done(state: Doc, event: Doc, config: Doc) -> Doc:
    if not event.get("version") or event["version"] != state.get("version"):
        # Whatever this says, it says it about something else.
        return _moved(state, {}, config)
    checked = event.get("checksPassed") is True
    review = event.get("review") or {}
    kept = {
        "lastChecks": event.get("checks") or [],
        # The run that did the checks, until the next one starts.
        "lastChecksRun": state.get("lastRun"),
        # A round without a review solves no finding of the last one.
        "lastFindings": (review.get("findings") if review else state.get("lastFindings")) or [],
        "retryCount": 0,
        "limitWaits": 0,
    }
    if review:
        kept["pastFindings"] = _settled(state, kept["lastFindings"])
        if event.get("reviewComplete") is True:
            kept["reviewedVersion"] = event["version"]
    if checked and approves(review):
        # Whoever made the edit, only a person may let it in.
        protected = ", ".join(event.get("protected") or [])
        names = f", and the change touches protected paths: {protected}" if protected else ""
        if event.get("reviewComplete") is not True:
            return _ask(
                state,
                f"The review did not see the whole change{names}",
                "Review and accept it by hand, or split it.",
                **kept,
            )
        if config["accept"]["auto"] and not protected:
            return _to(state, "accepting", {"kind": "accept"}, **kept)
        reason = f"Checks and review passed{names}"
        return _ask(state, reason, "Accept the change.", "ready", **kept)
    unasked = [
        f.get("title", "") for f in review.get("findings") or [] if f["severity"] == "consent"
    ]
    if unasked:
        # As with a plan: no agent agrees to it, and none takes out what a person may want.
        return _ask(
            state,
            f"The change adds something new that nobody agreed to: {'; '.join(unasked)}",
            "{review} with your yes, or {fix} with what to do instead.",
            **kept,
        )
    missed = [
        f.get("title", "")
        for f in kept["lastFindings"]
        if review and f["severity"] == "blocking" and f.get("origin") == "missed"
    ]
    if missed:
        # Rounds that each find something else in what nobody edited would never end.
        return _ask(
            state,
            f"The review found what earlier ones had missed: {'; '.join(missed)}",
            "{fix} to have it fixed, or {review} with why it can stay.",
            **kept,
        )
    rounds = state.get("fixRounds", 0)
    if rounds < config["fix"]["max_auto_rounds"]:
        return _run(state, "fix", "", fixRounds=rounds + 1, **kept)
    why = "Review requested changes" if checked else "Checks failed"
    return _ask(
        state,
        f"{why} after {rounds} automatic fix round(s)",
        "Check the round summary, then {fix} with instructions.",
        **kept,
    )


def _error(state: Doc, event: Doc, config: Doc) -> Doc:
    """A run ended without a result. Only a failure from outside passes with time, so only that
    waits; every other kind is for a person."""
    kind, now = event.get("errorKind", "fatal"), event.get("now")
    message = event.get("message", "Run failed")
    until, fields = None, {}
    if kind == "usage_limit":
        limit, waits = config["usage_limit"], state.get("limitWaits", 0)
        if limit["resume"] and waits < LIMIT_WAITS:
            until = event.get("resetAt") or _iso_after(now, limit["wait_minutes"])
            fields = {"limitWaits": waits + 1}
        message = f"Usage limit reached: {message}"
    elif kind == "transient":
        minutes, retries = config["retry"]["wait_minutes"], state.get("retryCount", 0)
        kind = "retry"
        if retries < len(minutes):
            until = _iso_after(now, minutes[retries])
            fields = {"retryCount": retries + 1}
    stage = event.get("stage") or ACTIVE.get(state["state"])
    if not until or not stage:
        return _ask(state, message, "See the run log, then give the command again.")
    found = _to(state, state["state"], **fields)
    found["state"]["wait"] = {"kind": kind, "until": until, "stage": stage}
    return found


def _refused(state: Doc, event: Doc, config: Doc) -> Doc:
    step = "Accept the change by hand, or {review} when it can be accepted."
    return _ask(state, event["message"], step)


# event -> (what decides it, the states in which it counts; None is every state)
EVENTS: dict[str, tuple[Callable[[Doc, Doc, Doc], Doc], tuple[str, ...] | None]] = {
    "command": (_command, None),
    "plan_done": (_plan_done, ("planning",)),
    "round_done": (_round_done, ("working", "fixing")),
    "verify_done": (_verify_done, ("checking", "reviewing")),
    "moved": (_moved, ("checking", "reviewing", "accepting", "ready")),
    "error": (_error, (*ACTIVE, "split")),
    "refused": (_refused, ("accepting", "ready")),
    "accepted": (lambda state, event, config: _to(state, "accepted"), None),
    "closed": (lambda state, event, config: _to(state, "closed"), None),
}


def decide(state: Doc, event: Doc, config: Doc) -> Doc:
    """Advance one work item from `state` on `event` under `config`."""
    if event["type"] not in EVENTS:
        raise ValueError(f"unknown event type: {event['type']}")
    handler, counts_in = EVENTS[event["type"]]
    if counts_in is not None and state["state"] not in counts_in:
        return {"state": state, "actions": []}
    found = handler(state, event, config)
    if found["state"] is not state:
        found["state"]["since"] = _iso_after(event.get("now"), 0)
    return found
