"""Tests for what issues mean for the engine's `next` (`keel/sweep.py`). What the engine makes of
it is in `test_next.py`."""

from __future__ import annotations

import unittest

from keel.config import default_config
from keel.state import new_state
from keel.sweep import plan_sweep


def _item(number, labels=(), **fields):
    return {"number": number, "labels": list(labels), "trusted": True, **fields}


class SweepTests(unittest.TestCase):
    def setUp(self):
        self.cfg = default_config()
        self.cfg["autopilot"] = {"enabled": True, "max_parallel": 2}
        self.cfg["hosts"]["github"]["priority"] = ["urgent", "bug"]
        self.cfg["hosts"]["github"]["labels"] = {"on-hold": {"hold": True}}

    def next(self, *items, **fields):
        return [step["number"] for step in plan_sweep(list(items), self.cfg, **fields)]

    def test_labels_order_and_hold_and_only_trusted_unblocked_issues_start(self):
        found = self.next(
            _item(10, ["enhancement"]),
            _item(11, ["on-hold", "urgent"]),
            _item(12, ["bug"], blocked_by=[99]),
            _item(13, ["urgent"], trusted=False),
            _item(14, ["bug"]),
            _item(15, ["urgent"]),
        )
        self.assertEqual(found, [15, 14])

    def test_only_the_milestone_of_autopilot_starts_but_all_work_counts(self):
        self.cfg["hosts"]["github"]["autopilot_scope"] = "milestone"
        items = [
            _item(1, state={**new_state(1), "state": "working"}, milestone="v2"),
            _item(2, milestone="v2"),
            _item(3, milestone="v1"),
            _item(4, milestone="v1"),
            _item(5),
        ]
        self.assertEqual(self.next(*items, active_milestone="v1"), [3])
        self.assertEqual(self.next(*items), [], "no milestone has open issues")

    def test_the_time_and_the_news_reach_the_engine(self):
        wait = {"kind": "retry", "until": "2026-12-21T09:00:00Z", "stage": "plan"}
        waits = _item(1, state={**new_state(1), "state": "planning", "wait": wait})
        self.assertEqual(self.next(waits, now="2026-12-21T08:00:00Z"), [])
        self.assertEqual(self.next(waits, now="2026-12-21T10:00:00Z"), [1])
        news = _item(2, state={**new_state(2), "state": "ready"}, happened={"type": "accepted"})
        self.assertEqual(self.next(news), [2])
