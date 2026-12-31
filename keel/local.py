"""The host on a person's own machine: it stores the item and does the work, the engine decides.

The agent of the session plans and makes the change with the person beside it. The checks and the
review are Keel's: it runs them itself, so that their results are never the word of the agent whose
work they judge. Where changes go in through a gate (`accept.gate`), that gate judges them: this
host then only tries the quick checks and hands the item over, so that nothing is judged twice and
no two hosts work on it at once.

The item stands in `.git`, one at a time for each checkout, and the change is what the checkout
holds, committed or not. Keel commits nothing here.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .agent import program_path, run_stage
from .checks import left_out, run_checks
from .config import load, stage_settings, wrong_version
from .engine.decide import ACTIVE, COMMANDS
from .engine.prompts import output_schema
from .gitutil import changed_paths, git, scratch_index
from .globs import find_protected
from .program import (
    DIFF_LIMIT,
    call_engine,
    format_checks,
    format_findings,
    format_mechanisms,
    protected_needs,
    spell,
    verify_event,
)
from .redact import Redactor
from .runtimes import RUNTIMES
from .schema import problems
from .textutil import clip

LOCAL_COMMANDS = (*COMMANDS, "split")
# Another item may start: this one is over, or only the person's commit is left.
OVER = ("ready", "split", "accepted", "closed")
# What the checks and the review said, or will say, is about one version.
LOOKED_AT = ("checking", "reviewing", "ready")
CHANGE = "checkout"


class LocalError(RuntimeError):
    """A command that does not fit what the item waits for."""


class LocalHost:
    def __init__(self, start: Path, program: str | None = None):
        self.root = Path(git(start, "rev-parse", "--show-toplevel").strip())
        self.cfg = load(self.root)
        if wrong_version(self.cfg):
            raise LocalError(f"{wrong_version(self.cfg)}: install that one")
        self.file = self.root / git(self.root, "rev-parse", "--git-path", "keel.json").strip()
        self.program = program
        self.trouble = ""  # why this run of the check has no review
        self.item: dict[str, Any] = {}
        self.stored = self._stored()
        if self.stored:
            self.item = json.loads(self.stored)

    def _stored(self) -> str:
        return self.file.read_text(encoding="utf-8") if self.file.is_file() else ""

    # -- what the checkout holds ---------------------------------------------------------

    def _version(self) -> str:
        """The tree of all that is in the checkout now, but what git ignores."""
        with scratch_index(self.root, "HEAD") as env:
            git(self.root, "add", "-A", env=env)
            return git(self.root, "write-tree", env=env).strip()

    def _base(self) -> str:
        return git(self.root, "rev-parse", f"{self.item['base']}^{{tree}}").strip()

    def _protected(self, old: str, new: str) -> list[str]:
        """What only a person may change, of all that differs between two versions."""
        touched = sorted(changed_paths(self.root, old, new))
        return find_protected(touched, self.cfg["protected_paths"])

    # -- steps ---------------------------------------------------------------------------

    def _step(self, event: dict[str, Any]) -> dict[str, Any]:
        """Ask the engine what is next, and keep it."""
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Only the person accepts a change here, so no setting does it for them.
        cfg = {**self.cfg, "accept": {**self.cfg["accept"], "auto": False}}
        request = {"event": {"now": now, **event}, "config": cfg}
        if self.item.get("state"):
            request["state"] = self.item["state"]
        else:
            request.update(item=CHANGE, title=self.item["title"], partOf=self.item["partOf"])
        found = call_engine("step", request)
        self.item.update(state=found["state"], actions=found["actions"])
        self._keep()
        return found["state"]

    def _keep(self, **fields: Any) -> None:
        """Store the item, unless another command did so since this one read it: a check takes
        long, and what the person decided meanwhile stands."""
        self.item.update(fields)
        if self._stored() != self.stored:
            raise LocalError(
                "another command changed the item meanwhile, so this one counts for nothing: "
                "see `keel local status`"
            )
        self._pin()
        self.stored = json.dumps(self.item, indent=2)
        fresh = self.file.with_suffix(".new")
        fresh.write_text(self.stored, encoding="utf-8")
        fresh.replace(self.file)

    def _pin(self) -> None:
        """Refer to what the item names. A version is a tree that nothing else may refer to, so
        git would delete it after a while, and with it what a later step compares with."""
        state = self.item["state"]
        named = {"base": self.item["base"], "version": state["version"]}
        named["reviewed"] = state["reviewedVersion"]
        for name, found in named.items():
            if found:
                git(self.root, "update-ref", f"refs/worktree/keel/{name}", found)

    def _state(self) -> dict[str, Any]:
        if not self.item:
            raise LocalError("there is no item yet: start one with --title")
        return self.item["state"]

    def command(self, name: str, note: str, title: str, request: str, base: str) -> None:
        """A command of the person, which starts a new item when it has a title."""
        if title:
            if self.item and self.item["state"]["state"] not in OVER:
                raise LocalError(
                    f"`{self.item['title']}` is not over: go on with it, or give `keel local close`"
                )
            commit = git(self.root, "rev-parse", "--verify", f"{base}^{{commit}}").strip()
            left = self.item.get("parts") or []
            part = next((part for part in left if part["title"] == title), None)
            self.item = {
                "title": title,
                "request": request or (part["body"] if part else ""),
                "base": commit,
                "partOf": CHANGE if part else None,
                # What the person said with their commands, which every later stage hears.
                "said": [],
                # The version whose quick checks passed, where a gate judges.
                "tried": None,
                # The parts of a split item that nobody started yet outlive it.
                "parts": [other for other in left if other is not part],
            }
        else:
            self._state()
        if note:
            self.item["said"].append(note)
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        event = {"type": "command", "command": name, "note": note, "at": now}
        if name in ("go", "fix", "review"):
            version = self._version()
            there = version != self._base()
            event.update(change=CHANGE if there else None, version=version if there else None)
        state = self._step(event)
        if state["state"] == "split":
            # Before those that wait, which may build on what these parts make.
            parts = state["plan"]["parts"]
            waiting = [part for part in self.item["parts"] if part not in parts]
            self._keep(parts=[*parts, *waiting])

    def notice(self) -> dict[str, Any]:
        """Tell the engine when the checkout is no longer what the item was about, so that no
        word on it outlives an edit."""
        state = self._state()
        if state["state"] not in LOOKED_AT:
            return state
        version = self._version()
        if version == state["version"]:
            return state
        protected = self._protected(state["version"], version)
        state = self._step({"type": "moved", "version": version})
        if protected and state["state"] in ACTIVE:
            message = f"An edit after the result touches protected paths: {', '.join(protected)}"
            state = self._step({"type": "error", "message": message})
        return state

    def result(self, file: Path) -> None:
        """Take the result of the stage that the agent of the session worked on."""
        state = self._state()
        stage = ACTIVE.get(state["state"], "review")
        if stage == "review":
            raise LocalError(f"nothing waits for a result: the item is in `{state['state']}`")
        try:
            result = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LocalError(f"cannot read the result: {exc}") from exc
        wrong = problems(result, output_schema(stage))
        if wrong:
            raise LocalError("the result does not fit its schema: " + "; ".join(wrong))
        if stage == "plan":
            self._step({"type": "plan_done", "plan": result})
            return
        version, base = self._version(), self._base()
        # What this round changed, whatever the agent says of it.
        protected = self._protected(state["version"] or base, version)
        self._step(
            {
                "type": "round_done",
                "status": result["status"],
                "blocker": result["blocker"],
                "protected": sorted({*protected, *protected_needs(result)}),
                "empty": version == base,
                "change": CHANGE if version != base else None,
                "version": version,
            }
        )

    def check(self, review: bool = False) -> None:
        """Run the checks and the review on what the checkout holds now. Where a gate does that,
        only the quick checks run, unless the person wants the `review` early."""
        state = self._state()
        if state["state"] not in LOOKED_AT:
            raise LocalError(f"there is nothing to check: the item is in `{state['state']}`")
        state = self.notice()
        if ACTIVE.get(state["state"]) != "review":
            return
        if state["wait"]:
            again = {"type": "command", "command": "review", "auto": True, "note": state["note"]}
            state = self._step(again)
        if self.cfg["accept"]["gate"] and not review:
            self._try(state["version"])
            return
        runtime = RUNTIMES[stage_settings(self.cfg, "review")["agent"]["runtime"]]
        if not shutil.which(self.program or runtime.program, path=program_path()):
            raise LocalError(f"the review needs `{runtime.program}`, which is not installed here")
        version = state["version"]
        checks = self._checks(version, slow=True)
        reviewed = self._review(checks) if checks["passed"] else {}
        self.trouble = reviewed.get("error", "")
        if self.notice()["version"] == version:
            protected = self._protected(self._base(), version)
            self._step(verify_event(checks, reviewed, protected))
            if checks["passed"] and self.cfg["accept"]["gate"]:
                self._keep(tried=version)

    def _checks(self, version: str, slow: bool) -> dict[str, Any]:
        changed = sorted(changed_paths(self.root, self._base(), version))
        base = self.item["base"]
        checks = run_checks(self.cfg, self.root, changed, base_sha=base, slow=slow)
        return {**checks, "version": version}

    def _try(self, version: str) -> None:
        checks = self._checks(version, slow=False)
        if self.notice()["version"] != version:
            return
        if checks["passed"]:
            self._keep(tried=version)
        else:
            self._step(verify_event(checks, {}, self._protected(self._base(), version)))

    def hand_over(self) -> str:
        """End the item here, and return what the gate has to know: what was asked and agreed,
        never that it is good, since the gate finds that out itself."""
        state = self._state()
        if state["state"] not in LOOKED_AT or self.notice()["version"] != self.item["tried"]:
            raise LocalError("only a change whose quick checks passed goes on: `keel local check`")
        self._step({"type": "closed"})
        lines = [f"# {self.item['title']}", self.item["request"]]
        if self.item["said"]:
            lines += ["## Decided", *(f"- {note}" for note in self.item["said"])]
        plan = state["plan"]
        if plan:
            lines += ["## Plan", plan["summary"], *(f"- {change}" for change in plan["changes"])]
            lines += format_mechanisms(plan["mechanisms"])
            if plan["assumptions"]:
                lines += ["## Assumptions", *(f"- {text}" for text in plan["assumptions"])]
        return Redactor()("\n\n".join(line for line in lines if line))

    def _diff(self, old: str, new: str) -> str:
        """All that differs between two versions. Git runs in an empty folder,
        where it finds no attributes of the project: those may leave the content of a file out."""
        folder = git(self.root, "rev-parse", "--absolute-git-dir").strip()
        with tempfile.TemporaryDirectory(prefix="keel-diff-") as tmp:
            index = str(Path(tmp) / "none")
            env = {**os.environ, "GIT_DIR": folder, "GIT_WORK_TREE": tmp, "GIT_INDEX_FILE": index}
            return git(tmp, "diff", "--no-ext-diff", old, new, env=env)

    def _review(self, checks: dict[str, Any]) -> dict[str, Any]:
        """The review of an agent that knows nothing of the session: it can only read, and
        it reads the project without the change."""
        diff, state = self._diff(self._base(), checks["version"]), self.item["state"]
        seen = state["reviewedVersion"]
        since = (self._diff(seen, checks["version"]) or "(nothing)") if seen else ""
        if len(since) > DIFF_LIMIT:
            since = ""  # a review that looked only at a part could miss the rest
        context = {
            **self._context(checks["checks"]),
            "findings": format_findings(state["lastFindings"], state["pastFindings"]),
            "since": since,
            "diff": clip(diff, DIFF_LIMIT),
            "diff_complete": len(diff) <= DIFF_LIMIT,
            "version": checks["version"],
        }
        with tempfile.TemporaryDirectory(prefix="keel-review-") as tmp:
            before = Path(tmp) / "project"
            before.mkdir()
            with scratch_index(self.root, self.item["base"]) as env:
                git(self.root, "checkout-index", "-a", f"--prefix={before.as_posix()}/", env=env)
            with redirect_stdout(sys.stderr):  # its log, beside the answer of the command
                return run_stage(
                    "review",
                    self.cfg,
                    Redactor().data(context),
                    before,
                    Path(tmp) / "out",
                    program=self.program,
                )

    def close(self) -> None:
        """Give up the item or, when it is over already, the parts that wait."""
        if self._state()["state"] in OVER:
            self._keep(parts=[])
        self._step({"type": "closed"})

    # -- what the session is told ----------------------------------------------------------

    def _context(self, checks: list[dict[str, Any]]) -> dict[str, Any]:
        state = self.item["state"]
        note = next((a["note"] for a in self.item["actions"] if a.get("note")), state["note"])
        return {
            "title": self.item["title"],
            "body": self.item["request"],
            "discussion": "\n\n".join(self.item["said"]) or "(none)",
            "note": note or "(none)",
            "plan": json.dumps(state["plan"], indent=2) if state["plan"] else "(none)",
            "checks": self.cfg["checks"],
            "check_results": format_checks({"checks": checks}),
            "findings": format_findings(state["lastFindings"]),
            "protected_paths": self.cfg["protected_paths"],
        }

    def told(self) -> dict[str, Any]:
        """Where the item stands, and what the session does next."""
        state = self._state()
        found: dict[str, Any] = {"title": self.item["title"], "state": state["state"]}
        # A weakness from before the change is told apart from what is about the change.
        before = [f for f in state["lastFindings"] if f["severity"] == "existing"]
        for key, value in (
            ("lastChecks", state["lastChecks"]),
            ("lastFindings", [f for f in state["lastFindings"] if f not in before]),
            ("weaknessesFromBefore", before),
        ):
            if value:
                found[key] = value
        if state["version"]:
            # Also those that changed while the item waited for the person.
            protected = self._protected(self._base(), state["version"])
            if protected:
                found["onlyThePersonMayChange"] = protected
        stage, needs = ACTIVE.get(state["state"]), state["needsPerson"]
        if state["state"] in LOOKED_AT and self.item["tried"] == state["version"]:
            found["next"] = (
                "The quick checks passed. Tell the person: once they have committed the change, "
                "`keel local handover` ends the item here and prints what goes with it to the gate."
            )
            if self.trouble:
                found["reason"] = f"There was no early review: {self.trouble}"
        elif stage == "review":
            wait = f" after {state['wait']['until']}" if state["wait"] else ""
            found["next"] = f"Give `keel local check`{wait}."
            if self.trouble:
                found["reason"] = self.trouble
        elif stage:
            asked = {"stage": stage, "context": self._context(state["lastChecks"])}
            answer = call_engine("prompt", asked)
            found["next"] = (
                "Do what `prompt` says. Write the result, JSON that fits `schema`, to a file "
                "outside the project, then give `keel local result <file>`."
            )
            found.update(prompt=answer["prompt"], schema=answer["schema"])
        elif needs:
            found["next"] = "Tell the person, and give only the command that they choose."
            found["reason"] = needs["reason"]
            found["step"] = spell(needs["step"], "keel local")
            if state["plan"] and state["state"] != "ready":
                found["plan"] = state["plan"]
        if state["state"] in LOOKED_AT and left_out(self.cfg):
            found["notCheckedHere"] = left_out(self.cfg)  # they need another system
        if self.item["parts"] and state["state"] in OVER:
            found["parts"] = self.item["parts"]
            found["then"] = (
                "When the person has committed what is ready, start the first of `parts` as an "
                "item of its own, with its title as it is. `keel local close` drops them."
            )
        return found
