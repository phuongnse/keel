"""Everything between a host of this package and the engine: the texts of a prompt, those of a
plan that people read, the events of a round, and the engine as an isolated subprocess with no
secrets or tokens in its env.

Every host uses these, so nothing here knows one.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from .textutil import clip_middle

ROOT = Path(__file__).resolve().parent.parent
# The most characters of a change that a review gets.
DIFF_LIMIT = 200_000
# The most characters of all failed output that the state and a prompt hold. The state's comment
# holds about this much, and `keel local` prints it to the session, where more would not arrive.
CHECKS_LIMIT = 40_000


class EngineError(RuntimeError):
    """Raised when `keel-engine` fails or returns invalid JSON."""


def _clean_env() -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(ROOT),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PYTHONUTF8": "1",
    }
    if "SYSTEMROOT" in os.environ:  # Windows needs it to start some system libraries.
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return env


def call_engine(call: str, payload: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
    """Call `keel.engine <call>` with isolated env (`-P` keeps CWD off `sys.path`)."""
    if call not in ("step", "next", "prompt"):
        raise ValueError(f"unknown engine call: {call}")
    proc = subprocess.run(
        [sys.executable, "-P", "-m", "keel.engine", call],
        input=json.dumps(payload),
        encoding="utf-8",
        capture_output=True,
        env=_clean_env(),
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise EngineError(f"keel-engine {call} exited {proc.returncode}: {proc.stderr.strip()}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise EngineError(f"keel-engine {call} returned invalid JSON: {exc}") from exc


def spell(step: str, prefix: str) -> str:
    """The engine's `{go}` as the commands of a host that start with `prefix`."""
    return re.sub(r"\{(\w+)\}", rf"`{prefix} \1`", step)


def format_checks(checks_payload: dict[str, Any] | None) -> str:
    if not checks_payload:
        return "(none)"
    checks = state_checks(checks_payload)
    if not checks:
        return "(none)"
    lines = []
    for c in checks:
        status = "PASS" if c.get("passed") else f"FAIL (exit {c.get('exit_code', '?')})"
        if c.get("skipped"):
            status = "SKIPPED (the change touches nothing it reads)"
        entry = f"### `{c.get('name', 'check')}`: {status}"
        if not c.get("passed") and c.get("output"):
            entry += f"\n{c['output']}"
        lines.append(entry)
    log = checks_payload.get("log")
    if log and not all(c.get("passed") for c in checks):
        lines.append(f"The log of the run of these checks has their whole output: {log}")
    return "\n\n".join(lines)


def format_findings(findings: list[dict[str, Any]], past: list[dict[str, Any]] = ()) -> str:
    """The findings of the last review and, for the next one, the `past` ones that are settled,
    numbered as the engine counts them."""
    if not findings and not past:
        return "(none)"
    lines = [
        f"{number}. **[{f.get('severity', 'suggestion')}]** `{f.get('location', '')}`: "
        f"{f.get('title', '')} {f.get('body', '')}"
        for number, f in enumerate(findings, 1)
    ]
    for number, f in enumerate(past, len(findings) + 1):
        lines.append(f"{number}. (settled in an earlier round) `{f['location']}`: {f['title']}")
    return "\n".join(lines)


def format_problem(number: int, problem: str, **answers: str) -> str:
    """A problem in the details of a plan or review, with what is said about it."""
    lines = [f"**Problem {number}:** {problem}", ""]
    for label, text in answers.items():
        inside = text.replace("\n", "\n  ")  # so that all of it stays in its list item
        lines.append(f"- **{label.capitalize().replace('_', ' ')}:** {inside}")
    return "\n".join(lines)


def format_mechanisms(mechanisms: list[dict[str, Any]]) -> list[str]:
    """Each problem of a plan, with what solves it today and what the plan does about that."""
    return [
        format_problem(number, m["problem"], now=m["today"], **{m["action"]: m["how"]})
        for number, m in enumerate(mechanisms, 1)
    ]


def state_checks(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The checks as the state keeps them for the next fix round: only failures keep their
    output, and share the room that there is for it."""
    checks = payload.get("checks") or []
    share = CHECKS_LIMIT // (sum(not check.get("passed") for check in checks) or 1)
    kept = []
    for check in checks:
        entry = {k: check[k] for k in ("name", "passed", "exit_code", "skipped") if k in check}
        if not check.get("passed"):
            entry["output"] = clip_middle(check.get("output") or "", share)
        kept.append(entry)
    return kept


def failure_event(payload: dict[str, Any], stage: str) -> dict[str, Any]:
    """What a stage that ended without a result means for the item."""
    return {
        "type": "error",
        "errorKind": payload.get("errorKind", "fatal"),
        "message": payload.get("error") or f"The {stage} ended without a result",
        "resetAt": payload.get("resetAt"),
        "stage": stage,
    }


def protected_needs(result: dict[str, Any]) -> list[str]:
    """The protected paths that work cannot go on without, by the word of its agent. Finished work
    has none: what the agent lists all the same is a remark, and must not throw the work away."""
    return result.get("protected") or [] if result.get("status") == "blocked" else []


def verify_event(
    checks: dict[str, Any], reviewed: dict[str, Any], protected: list[str]
) -> dict[str, Any]:
    """What the results of the checks and of the review say about the change, which touches the
    `protected` paths."""
    if checks.get("error"):
        # Not a change that moved: another look would end the same way.
        return failure_event(checks, "review")
    review, version = reviewed.get("result"), checks.get("version")
    passed = checks.get("passed") is True
    if passed and not review:
        # Checks alone never accept a change: without a review, try again or ask a person.
        return failure_event(reviewed, "review")
    if review and reviewed.get("version") != version:
        version = None
    return {
        "type": "verify_done",
        "version": version,
        "checksPassed": passed,
        "checks": state_checks(checks),
        "review": review,
        "reviewComplete": reviewed.get("diffComplete"),
        "protected": protected,
    }
