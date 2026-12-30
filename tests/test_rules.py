"""The hard rules "Accepted only as verified", "The core knows no host" and "Every item comes to
an end" of AGENTS.md, held for any order of events rather than case by case."""

from __future__ import annotations

import ast
import random
import re
import unittest
from collections import Counter
from pathlib import Path

from keel.config import default_config
from keel.engine.decide import ACTIVE, COMMANDS, STOPPED, decide
from keel.state import STATES, new_state

ENGINE = Path(__file__).resolve().parent.parent / "keel" / "engine"
WALKS = 1500
PLANS = (
    {},
    {"status": "blocked", "protected": ["a"]},
    {"questions": [{"question": "q", "options": []}]},
    {"parts": [{"title": "1"}, {"title": "2"}]},
    {"mechanisms": [{"problem": "p", "action": "new"}]},
)


def result(rng, kind):
    """An event as a host may send it: any outcome, and often about another version."""
    return {
        "command": lambda: {"command": rng.choice([*COMMANDS, "split"]), "auto": True},
        "plan_done": lambda: {"plan": rng.choice(PLANS), "autopilot": rng.random() < 0.7},
        "round_done": lambda: {
            "status": rng.choice(["done", "done", "done", "blocked"]),
            "error": rng.choice([None, None, None, "no"]),
            "empty": rng.random() < 0.1,
            "conflicts": rng.random() < 0.3,
            "change": 7,
            "version": rng.choice("ab"),
        },
        "verify_done": lambda: {
            "checksPassed": rng.choice([True, True, False, None, "yes"]),
            "review": rng.choice(
                [None, {"verdict": "request_changes"}]
                + [{"verdict": "approve", "findings": []}] * 3
                + [{"verdict": "approve", "findings": [{"severity": "blocking"}]}]
            ),
            "reviewComplete": rng.choice([True, True, True, False, None]),
            "version": rng.choice(["a", "b", None]),
        },
        "moved": lambda: {"conflicts": rng.random() < 0.5, "version": rng.choice(["a", "b", None])},
        "error": lambda: {
            "errorKind": rng.choice(["fatal", "transient", "transient", "usage_limit"])
        },
        "refused": lambda: {"message": "no"},
        "accepted": lambda: {},
        "closed": lambda: {},
    }[kind]() | {"type": kind}


def good(state):
    """What a host sends when the item's run goes well."""
    return {
        "planning": {"type": "plan_done", "plan": {}, "autopilot": True},
        "working": {"type": "round_done", "change": 7, "version": "a"},
        "fixing": {"type": "round_done", "change": 7, "version": "b"},
    }.get(state["state"]) or {
        "type": "verify_done",
        "checksPassed": True,
        "review": {"verdict": "approve", "findings": []},
        "reviewComplete": True,
        "version": state["version"],
    }


class EngineRulesTests(unittest.TestCase):
    def walk(self):
        for seed in range(WALKS):
            rng = random.Random(seed)
            cfg = default_config()
            cfg["accept"]["auto"] = rng.random() < 0.8
            with self.subTest(seed=seed):
                yield rng, cfg

    def test_only_whole_evidence_about_this_version_accepts(self):
        accepted = 0
        kinds = ("plan_done", "round_done", "verify_done", "verify_done", "moved", "error")
        for rng, cfg in self.walk():
            state = new_state(1)
            for _ in range(40):
                answer = {"planning": "plan_done", "working": "round_done", "fixing": "round_done"}
                due = answer.get(state["state"], "verify_done")
                event = result(rng, due if rng.random() < 0.6 else rng.choice(kinds))
                if rng.random() < 0.2:
                    event = {"type": "command", "command": rng.choice(["go", "review"])}
                found = decide(state, event, cfg)
                if found["state"]["state"] in ("accepting", "ready") and found["state"] != state:
                    accepted += 1
                    review = event["review"]
                    self.assertIs(event["checksPassed"], True)
                    self.assertIs(event["reviewComplete"], True)
                    self.assertEqual((review["verdict"], review["findings"]), ("approve", []))
                    self.assertEqual(event["version"], state["version"])
                    self.assertIn(state["state"], ("checking", "reviewing"))
                self.assertNotEqual(found["state"]["state"], "accepted", "only the host says so")
                state = found["state"]
        self.assertGreater(accepted, WALKS / 10, "the walks must reach what they test")

    def test_a_stopped_item_waits_for_a_person(self):
        """Whatever still arrives, late or doubled, changes nothing."""
        kinds = ("command", "plan_done", "round_done", "verify_done", "moved", "refused", "error")
        for rng, cfg in self.walk():
            for stopped in ("needs_person", "accepted", "closed"):
                state = {**new_state(1), "state": stopped, "change": 7, "version": "a"}
                event = result(rng, rng.choice(kinds))
                self.assertEqual(decide(state, event, cfg), {"state": state, "actions": []})
                asked = {"type": "command", "command": "review"}
                self.assertEqual(decide(state, asked, cfg)["state"]["state"], "reviewing")

    def test_every_item_comes_to_an_end_without_a_person(self):
        """Keel or a person always has the turn, and Keel's own rounds run out."""
        answers = {"planning": "plan_done", "working": "round_done", "fixing": "round_done"}
        ends = Counter()
        for rng, cfg in self.walk():
            # Now and then nothing works at all, however often it is tried.
            broken = rng.choice([None, None, None, "transient", "usage_limit"])
            luck = rng.choice([0, 0.8])
            found = decide(new_state(1), {"type": "command", "command": "plan"}, cfg)
            for _ in range(400):
                state = found["state"]
                status = state["state"]
                self.assertIn(status, STATES)
                if status not in ACTIVE:
                    break
                self.assertTrue(state["wait"] or found["actions"], f"{status}: nobody has the turn")
                if state["wait"]:
                    stage = {"implement": "go"}.get(state["wait"]["stage"], state["wait"]["stage"])
                    event = {"type": "command", "command": stage, "auto": True}
                else:
                    kind = answers.get(status, "verify_done")
                    event = result(rng, "error" if rng.random() < 0.3 else kind)
                    if rng.random() < luck:
                        event = good(state)
                    if broken:
                        event = {"type": "error", "errorKind": broken}
                found = decide(state, event, cfg)
            else:
                self.fail("the rounds never end")
            ends[status] += 1
            if status not in ("accepting", "awaiting_approval", "split"):
                self.assertTrue(state["needsPerson"]["step"], status)
        reached = {"accepting", "ready", "needs_person", "awaiting_approval", "split"}
        self.assertEqual(set(ends), reached)
        self.assertGreater(min(ends.values()), 20, ends)

    def test_the_engine_names_no_host_and_needs_none(self):
        """Another host has no pull request, and no `/keel` to type."""
        words = re.compile(
            r"github|pull request|\bmerged?\b|head.?sha|\bbranch\b|/keel|issue", re.I
        )
        for path in ENGINE.rglob("*.*"):
            if path.suffix in (".py", ".md"):
                text = path.read_text(encoding="utf-8")
                if path.suffix == ".py":  # its docstring may give examples
                    text = "\n".join(ast.unparse(node) for node in ast.parse(text).body[1:])
                self.assertEqual(words.findall(text), [], path.name)
        io = {"urllib", "http", "socket", "subprocess", "requests", "github", "os"}
        for path in ENGINE.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                for name in names:
                    self.assertNotIn(name.split(".")[0], io, path.name)

    def test_the_states_of_the_engine_and_the_document_agree(self):
        rest = ("new", "awaiting_approval", "accepting", "ready")
        self.assertEqual(sorted({*ACTIVE, *STOPPED, *rest}), sorted(STATES))
