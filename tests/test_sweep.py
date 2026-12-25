"""Tests for the thin sweep (`keel/sweep.py`): resume/retry, conflicts, autopilot."""

from __future__ import annotations

import unittest

from keel.config import default_config
from keel.state import new_state
from keel.sweep import plan_sweep


def _item(
    number,
    labels=None,
    state=None,
    trusted=True,
    blocked_by=None,
    milestone=None,
    happened=None,
):
    return {
        "number": number,
        "labels": labels or [],
        "state": state,
        "trusted": trusted,
        "blocked_by": blocked_by or [],
        "milestone": milestone,
        "happened": happened,
    }


class SweepTests(unittest.TestCase):
    def setUp(self):
        self.cfg = default_config()
        self.cfg["autopilot"]["enabled"] = True
        self.cfg["autopilot"]["max_parallel"] = 2

    def test_resumes_due_waits_and_ignores_future_waits(self):
        due = new_state(1)
        due["wait"] = {"kind": "usage_limit", "until": "2026-12-21T09:00:00Z", "stage": "implement"}
        later = new_state(2)
        later["wait"] = {"kind": "retry", "until": "2026-12-21T12:00:00Z", "stage": "plan"}
        self.cfg["autopilot"]["enabled"] = False
        out = plan_sweep(
            [_item(1, state=due), _item(2, state=later)], self.cfg, now="2026-12-21T10:00:00Z"
        )
        self.assertEqual(out, [{"reason": "usage_limit", "command": "go", "number": 1}])

    def test_news_of_an_item_comes_before_starting_it(self):
        news = {"type": "moved", "conflicts": True}
        out = plan_sweep([_item(5, happened=news)], self.cfg, now="2026-12-21T10:00:00Z")
        self.assertEqual(out, [{"reason": "moved", "event": news, "number": 5}])

    def test_autopilot_orders_by_priority_then_number_and_respects_holds_and_blockers(self):
        items = [
            _item(10, labels=["enhancement"]),
            _item(11, labels=["on-hold", "urgent"]),
            _item(12, labels=["bug"], blocked_by=[99]),
            _item(13, labels=["urgent"], trusted=False),
            _item(14, labels=["bug"]),
            _item(15, labels=["urgent"]),
        ]
        out = plan_sweep(items, self.cfg, now="2026-12-21T10:00:00Z")
        self.assertEqual([d["number"] for d in out], [15, 14])
        self.assertTrue(all(d["command"] == "plan" for d in out))

    def test_autopilot_respects_milestone_scope_and_running_slots(self):
        self.cfg["autopilot"]["scope"] = "milestone"
        running = new_state(1)
        running["state"] = "working"
        items = [
            _item(1, state=running, milestone="v1"),
            _item(2, milestone="v2"),
            _item(3, milestone="v1"),
            _item(4, milestone="v1"),
        ]
        out = plan_sweep(items, self.cfg, now="2026-12-21T10:00:00Z", active_milestone="v1")
        self.assertEqual([d["number"] for d in out], [3])

    def test_autopilot_does_not_start_a_plan_that_waits_for_approval(self):
        self.cfg["autopilot"]["max_parallel"] = 1
        waiting = new_state(1)
        waiting["state"] = "awaiting_approval"
        out = plan_sweep([_item(1, state=waiting), _item(2)], self.cfg)
        self.assertEqual(out, [{"reason": "autopilot", "command": "plan", "number": 2}])
