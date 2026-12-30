"""Tests for what is next among all items (`keel/engine/next.py`), as any host asks it."""

from __future__ import annotations

import unittest

from keel.engine.decide import COMMANDS, new_state
from keel.engine.next import next_steps

NOW = "2026-12-21T10:00:00Z"


def _state(item, status="new", **fields):
    return {**new_state(item), "state": status, **fields}


def _wait(stage, until="2026-12-21T09:00:00Z"):
    return {"kind": "retry", "until": until, "stage": stage}


class NextTests(unittest.TestCase):
    def ask(self, *items, enabled=True, max_parallel=2, now=NOW):
        config = {"autopilot": {"enabled": enabled, "max_parallel": max_parallel}}
        return next_steps(list(items), config, now)

    def started(self, *items, **settings):
        found = self.ask(*items, **settings)
        plan = {"type": "command", "command": "plan", "auto": True}
        for step in found:
            self.assertEqual((step["reason"], step["event"]), ("autopilot", plan))
        return [step["item"] for step in found]

    def test_a_wait_that_is_over_gives_the_command_of_its_stage_again(self):
        for command, (status, stage) in COMMANDS.items():
            with self.subTest(stage=stage):
                due = _state("T-1", status, wait=_wait(stage), note="as asked")
                event = {"type": "command", "command": command, "auto": True, "note": "as asked"}
                expected = [{"item": "T-1", "reason": "retry", "event": event}]
                self.assertEqual(self.ask({"item": "T-1", "state": due}, enabled=False), expected)

    def test_a_time_without_a_zone_is_utc(self):
        due = {"item": 1, "state": _state(1, "planning", wait=_wait("plan"))}
        for now, expected in (("2026-12-21T09:00:00", 1), ("2026-12-21T08:59:59", 0)):
            with self.subTest(now=now):
                self.assertEqual(len(self.ask(due, now=now)), expected)

    def test_a_wait_that_is_not_over_or_has_no_end_gives_nothing(self):
        for until in ("2026-12-21T12:00:00Z", None, "soon"):
            with self.subTest(until=until):
                waits = _state(1, "planning", wait=_wait("plan", until))
                self.assertEqual(self.ask({"item": 1, "state": waits}), [])

    def test_news_of_an_item_comes_before_all_else(self):
        news = {"type": "moved", "conflicts": True}
        due = _state(1, "planning", wait=_wait("plan"))
        found = self.ask({"item": 1, "state": due}, {"item": 5, "event": news, "startable": True})
        self.assertEqual([step["item"] for step in found], [5, 1])
        self.assertEqual(found[0], {"item": 5, "reason": "moved", "event": news})

    def test_a_held_item_starts_no_round_but_its_end_counts(self):
        due = _state(1, "planning", wait=_wait("plan"))
        items = [
            {"item": 1, "state": due},
            {"item": 2, "startable": True},
            {"item": 3, "state": _state(3, "ready"), "event": {"type": "moved"}},
        ]
        self.assertEqual(len(self.ask(*items)), 3)
        self.assertEqual(self.ask(*({**item, "held": True} for item in items)), [])
        ended = {"item": 4, "held": True, "event": {"type": "accepted"}}
        self.assertEqual([step["reason"] for step in self.ask(ended)], ["accepted"])

    def test_autopilot_starts_new_items_in_the_order_given(self):
        items = [
            {"item": "c", "startable": True},
            {"item": "x"},  # nobody said that it may start
            {"item": "a", "startable": True, "state": _state("a")},
            {"item": "y", "startable": True, "state": _state("y", "awaiting_approval")},
            {"item": "b", "startable": True},
        ]
        self.assertEqual(self.started(*items), ["c", "a"])
        self.assertEqual(self.started(*items, max_parallel=9), ["c", "a", "b"])
        self.assertEqual(self.started(*items, enabled=False), [])

    def test_what_is_worked_on_or_goes_on_takes_a_place(self):
        new = [{"item": n, "startable": True} for n in (7, 8)]
        working = {"item": 1, "state": _state(1, "working")}
        self.assertEqual(self.started(working, *new), [7])
        self.assertEqual(self.started(working, *new, max_parallel=1), [])
        waits = _state(2, "planning", wait=_wait("plan", "2026-12-21T12:00:00Z"))
        self.assertEqual(self.started({"item": 2, "state": waits}, *new), [7, 8])
        due = {"item": 3, "state": _state(3, "planning", wait=_wait("plan"))}
        self.assertEqual([step["item"] for step in self.ask(due, *new)], [3, 7])
        self.assertEqual([s["item"] for s in self.ask(working, due, *new, max_parallel=1)], [3])
