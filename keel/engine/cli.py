"""The engine's calls: a JSON request in, a JSON answer out.

`keel-engine step`, `next` and `prompt` read one request on stdin, and `keel-engine serve` takes
the same ones over HTTP. A request is checked before anything reads it, and the sentence that
refuses one names fields and allowed values, but never repeats what was sent.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from ..schema import problems
from .decide import COMMANDS, EVENTS, KNOWN_STATES, decide, new_state
from .next import next_steps
from .prompts import OUTPUT_SCHEMAS, STANDARD, build_prompt, output_schema, reviewed_before

USAGE = "usage: keel-engine <step|next|prompt|serve [address:port]>"
# The most problems that one refusal names.
PROBLEMS_LIMIT = 10


def _object(**properties: dict[str, Any]) -> dict[str, Any]:
    """An object that has at least these fields."""
    return {"type": "object", "required": list(properties), "properties": properties}


def _one_of(*allowed: str) -> dict[str, Any]:
    return {"type": "string", "enum": list(allowed)}


def _open(most: dict[str, Any], least: dict[str, Any]) -> dict[str, Any]:
    """The schema for what a host hands on: what `least` asks for is needed, and what only `most`
    has may come too. Any other field does no harm, and refusing it would repeat its name."""
    found = {key: value for key, value in most.items() if key != "additionalProperties"}
    if "properties" in most:
        known = least["properties"]
        found["required"] = least["required"]
        found["properties"] = {
            key: _open(part, known.get(key, part)) for key, part in most["properties"].items()
        }
    if "items" in most:
        found["items"] = _open(most["items"], least["items"])
    return found


_TEXT = {"type": "string"}
_OBJECT = {"type": "object"}
_FLAG = {"type": "boolean"}
_COUNT = {"type": "integer"}
_ID = {"type": ["integer", "string"]}

# The settings that `decide` reads.
_CONFIG = _object(
    accept=_object(auto=_FLAG),
    fix=_object(max_auto_rounds=_COUNT),
    conflicts=_object(auto_resolve=_FLAG, max_rounds=_COUNT),
    retry=_object(wait_minutes={"type": "array", "items": _COUNT}),
    usage_limit=_object(resume=_FLAG, wait_minutes=_COUNT),
)
_STEP = _object(event=_object(type=_one_of(*EVENTS)), config=_CONFIG)
# Only a plan that chose a profile says why, and only a later review where a finding comes from.
_PLAN = _open(output_schema("plan", profiles=True), OUTPUT_SCHEMAS["plan"])
# A round whose checks failed has no review.
_REVIEW = {
    **_open(output_schema("review", again=True), OUTPUT_SCHEMAS["review"]),
    "type": ["object", "null"],
}
# The fields that an event cannot do without. What an agent made has to fit the schema of its
# stage here too, whether its host looked at it or not.
_EVENT_FIELDS = {
    "command": _object(command=_one_of(*COMMANDS, "split")),
    "plan_done": _object(plan=_PLAN),
    "round_done": {**_OBJECT, "properties": {"status": _one_of("done", "blocked")}},
    # A host that leaves out what only a person may let in would pass over it without a word.
    "verify_done": _object(protected={"type": "array", "items": _TEXT}),
    "refused": _object(message=_TEXT),
}
_EVENT_FIELDS["verify_done"]["properties"]["review"] = _REVIEW
_EVENT_FIELDS["command"]["properties"].update(note=_TEXT, noteTooLong=_TEXT)
# A step is about an item that has a state document, or it starts one.
_KNOWN_ITEM = _object(state=_object(state=_one_of(*KNOWN_STATES)))
_NEW_ITEM = _object(item=_ID, title=_TEXT)
_NEW_ITEM["properties"]["partOf"] = {"type": ["integer", "string", "null"]}
# Where an item stands among the others. What is left out holds nothing back and starts nothing.
_ITEM = _object(item=_ID)
_ITEM["properties"].update(
    state={**_KNOWN_ITEM["properties"]["state"], "type": ["object", "null"]},
    event={**_STEP["properties"]["event"], "type": ["object", "null"]},
    held=_FLAG,
    startable=_FLAG,
)
_NEXT = _object(
    items={"type": "array", "items": _ITEM},
    config=_object(autopilot=_object(enabled=_FLAG, max_parallel=_COUNT)),
)
_PROMPT = _object(stage=_one_of(*OUTPUT_SCHEMAS), context=_OBJECT)


class Refused(ValueError):
    """A request that gets no answer. Its text may go back to the sender."""


def _check(value: Any, schema: dict[str, Any], where: str = "request") -> None:
    found = problems(value, schema, where)
    if found:
        raise Refused("; ".join(found[:PROBLEMS_LIMIT]))


def _parse(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError:
        raise Refused("The request is not UTF-8") from None
    except json.JSONDecodeError as exc:
        raise Refused(f"The request is not JSON: line {exc.lineno}, column {exc.colno}") from None


def _step(request: Any) -> dict[str, Any]:
    _check(request, _STEP)
    event, state = request["event"], request.get("state")
    _check(event, _EVENT_FIELDS.get(event["type"], _OBJECT), "request.event")
    if state is None:
        _check(request, _NEW_ITEM)
        state = new_state(request["item"], request["title"], request.get("partOf"))
    else:
        _check(request, _KNOWN_ITEM)
    return decide(state, event, request["config"])


def _next(request: Any) -> dict[str, Any]:
    _check(request, _NEXT)
    return {"next": next_steps(request["items"], request["config"], request.get("now"))}


def _prompt(request: Any) -> dict[str, Any]:
    _check(request, _PROMPT)
    stage, context = request["stage"], request["context"]
    return {
        "prompt": build_prompt(stage, context),
        "schema": output_schema(stage, bool(context.get("profiles")), reviewed_before(context)),
        "standard": STANDARD,
    }


_CALLS = {"step": _step, "next": _next, "prompt": _prompt}


def answer(call: str, raw: bytes) -> str:
    """The JSON text that answers the request `raw` of `call`, or `Refused`."""
    try:
        return json.dumps(_CALLS[call](_parse(raw))) + "\n"
    except Refused:
        raise
    except RecursionError:
        raise Refused("The request is nested too deeply") from None
    except Exception:
        # The text of an exception may repeat what was sent.
        reason = "a field that it reads may have the wrong form"
        raise Refused(f"The engine could not answer this request: {reason}") from None


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if args[:1] == ["serve"] and len(args) <= 2:
        from ..serve import serve  # a single call needs no network

        return serve(*args[1:])
    if len(args) != 1 or args[0] not in _CALLS:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        # Bytes both ways: JSON is UTF-8 and ends its line the same way on every system.
        text = answer(args[0], sys.stdin.buffer.read())
    except Refused as exc:
        print(exc, file=sys.stderr)
        return 1
    sys.stdout.buffer.write(text.encode())
    return 0
