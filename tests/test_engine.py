"""Tests for Keel's pure decision engine (`keel/engine/`)."""

from __future__ import annotations

import unittest

from keel.config import default_config
from keel.engine.decide import decide
from keel.runner import format_notification
from keel.state import new_state, render_state
from keel.textutil import LIMIT_COMMENT


class DecideTests(unittest.TestCase):
    def setUp(self):
        self.cfg = default_config()
        self.state = new_state(42, "Fix bug")

    def at(self, state):
        return {**self.state, "state": state}

    def test_plan_command_starts_plan_agent(self):
        res = decide(
            self.state, {"type": "command", "command": "plan", "note": "keep small"}, self.cfg
        )
        self.assertEqual(res["state"]["state"], "planning")
        self.assertEqual(
            res["actions"], [{"kind": "run_agent", "stage": "plan", "note": "keep small"}]
        )

    def test_plan_with_questions_stops_for_person_never_auto_answers(self):
        plan = {
            "summary": "s",
            "changes": [],
            "assumptions": [],
            "questions": [{"question": "Which format?", "options": ["JSON", "YAML"]}],
            "implementation_notes": [],
            "protected": [],
        }
        res = decide(
            self.at("planning"), {"type": "plan_done", "plan": plan, "autopilot": True}, self.cfg
        )
        self.assertEqual(res["state"]["state"], "needs_person")
        self.assertEqual(res["actions"][0]["kind"], "notify")
        # A plan that also needs a protected path must not swallow its questions.
        event = {"type": "plan_done", "plan": {**plan, "protected": [".github/ci.yml"]}}
        res = decide(self.at("planning"), event, self.cfg)
        self.assertEqual(res["actions"][0]["questions"], plan["questions"])

    def test_clean_plan_under_autopilot_proceeds_straight_to_implement(self):
        plan = {
            "summary": "s",
            "changes": ["c"],
            "assumptions": ["use default timeout"],
            "questions": [],
            "implementation_notes": [],
            "protected": [],
        }
        res = decide(
            self.at("planning"), {"type": "plan_done", "plan": plan, "autopilot": True}, self.cfg
        )
        self.assertEqual(res["state"]["state"], "working")
        self.assertEqual(res["actions"][0]["kind"], "run_agent")
        self.assertEqual(res["actions"][0]["stage"], "implement")

    def test_autopilot_goes_on_with_a_new_test_but_not_with_new_logic(self):
        for kind, status in (("test", "working"), ("logic", "needs_person")):
            plan = {"mechanisms": [{"problem": "p", "action": "new", "kind": kind}]}
            event = {"type": "plan_done", "plan": plan, "autopilot": True}
            with self.subTest(kind=kind):
                res = decide(self.at("planning"), event, self.cfg)
                self.assertEqual(res["state"]["state"], status)

    def test_a_plan_that_a_person_asked_for_waits_under_autopilot(self):
        asked = {**self.at("planning"), "commandAt": "2026-12-21T10:00:00Z"}
        res = decide(asked, {"type": "plan_done", "plan": {}, "autopilot": True}, self.cfg)
        self.assertEqual((res["state"]["state"], res["actions"]), ("awaiting_approval", []))
        plan = {"parts": [{"title": "1"}, {"title": "2"}]}
        res = decide(asked, {"type": "plan_done", "plan": plan, "autopilot": True}, self.cfg)
        self.assertEqual(res["state"]["state"], "needs_person")
        self.assertIn("{split}", res["state"]["needsPerson"]["step"])

    def test_a_clean_plan_without_autopilot_says_how_to_start_it(self):
        res = decide(self.at("planning"), {"type": "plan_done", "plan": {}}, self.cfg)
        self.assertEqual((res["state"]["state"], res["actions"]), ("awaiting_approval", []))
        step = "**Next step:** `/keel go` to start, or `/keel plan` with what to change."
        self.assertIn(f"### Keel state: Plan ready\n\n{step}\n", render_state(res["state"]))

    def test_a_request_to_a_person_has_a_heading_and_a_next_step(self):
        shown = format_notification("It has no plan", "{go} to make one.", ["owner", "@other"])
        asked = "### Keel needs you\n\n@owner @other It has no plan"
        self.assertEqual(shown, f"{asked}\n\n**Next step:** `/keel go` to make one.")

    def test_a_reason_longer_than_a_comment_leaves_the_rest_of_the_request(self):
        questions = [{"question": "Which store?", "options": ["files", "tables"]}]
        shown = format_notification("why " * 20_000, "{go}.", ["owner"], questions)
        self.assertLessEqual(len(shown), LIMIT_COMMENT)
        rest = "\n… (truncated)\n\n- Which store? (files, tables)\n\n**Next step:** `/keel go`."
        self.assertTrue(shown.endswith(rest))

    def test_plan_touching_protected_path_stops_for_person(self):
        plan = {
            "summary": "s",
            "changes": [],
            "assumptions": [],
            "questions": [],
            "implementation_notes": [],
            "protected": [".github/workflows/ci.yml"],
        }
        res = decide(
            self.at("planning"), {"type": "plan_done", "plan": plan, "autopilot": True}, self.cfg
        )
        self.assertEqual(res["state"]["state"], "needs_person")
        self.assertIn(".github/workflows/ci.yml", res["state"]["needsPerson"]["reason"])

    def test_verify_done_auto_merges_when_approved_and_merge_auto_on(self):
        self.cfg["accept"]["auto"] = True
        st = dict(self.state, state="checking", change=7, version="a")
        res = decide(
            st,
            {
                "type": "verify_done",
                "version": "a",
                "reviewComplete": True,
                "checksPassed": True,
                "review": {"verdict": "approve", "findings": []},
            },
            self.cfg,
        )
        self.assertEqual(res["state"]["state"], "accepting")
        self.assertEqual(res["actions"], [{"kind": "accept"}])

    def test_verify_done_waits_for_human_when_merge_auto_off(self):
        self.cfg["accept"]["auto"] = False
        st = dict(self.state, state="checking", change=7, version="a")
        res = decide(
            st,
            {
                "type": "verify_done",
                "version": "a",
                "reviewComplete": True,
                "checksPassed": True,
                "review": {"verdict": "approve", "findings": []},
            },
            self.cfg,
        )
        self.assertEqual(res["state"]["state"], "ready")
        self.assertEqual(res["actions"][0]["kind"], "notify")

    def test_fix_budget_enforced(self):
        self.cfg["fix"]["max_auto_rounds"] = 1
        st = dict(self.state, state="checking", change=7, version="a", fixRounds=0)
        res1 = decide(
            st,
            {
                "type": "verify_done",
                "version": "a",
                "reviewComplete": True,
                "checksPassed": False,
                "review": {"verdict": "request_changes"},
            },
            self.cfg,
        )
        self.assertEqual(res1["state"]["state"], "fixing")
        self.assertEqual(res1["state"]["fixRounds"], 1)
        self.assertEqual(res1["actions"][0]["kind"], "run_agent")

        res2 = decide(
            {**res1["state"], "state": "checking"},
            {
                "type": "verify_done",
                "version": "a",
                "reviewComplete": True,
                "checksPassed": False,
                "review": {"verdict": "request_changes"},
            },
            self.cfg,
        )
        self.assertEqual(res2["state"]["state"], "needs_person")
        self.assertEqual(res2["actions"][0]["kind"], "notify")

    def test_a_round_without_a_review_keeps_the_last_findings(self):
        findings = [{"severity": "blocking", "location": "a.py:1", "body": "wrong"}]
        state = {**self.at("checking"), "version": "v1", "lastFindings": findings}
        event = {"type": "verify_done", "version": "v1", "checksPassed": False}
        kept = decide(state, {**event, "review": None}, self.cfg)["state"]
        self.assertEqual(kept["lastFindings"], findings)
        review = {"verdict": "approve", "findings": []}
        kept = decide(state, {**event, "review": review}, self.cfg)["state"]
        self.assertEqual(kept["lastFindings"], [])

    def test_conflict_budget_enforced(self):
        self.cfg["conflicts"]["max_rounds"] = 1
        st = dict(self.state, state="working", change=7, version="a", movedRounds=0)
        res1 = decide(
            st, {"type": "round_done", "status": "done", "conflicts": True, "change": 7}, self.cfg
        )
        self.assertEqual(res1["state"]["state"], "fixing")
        self.assertEqual(res1["state"]["movedRounds"], 1)

        res2 = decide(
            res1["state"],
            {"type": "round_done", "status": "done", "conflicts": True, "change": 7},
            self.cfg,
        )
        self.assertEqual(res2["state"]["state"], "needs_person")

    def test_a_change_that_keeps_moving_stops_at_its_new_version(self):
        self.cfg["conflicts"]["max_rounds"] = 0
        state = {**self.at("checking"), "change": 7, "version": "a"}
        found = decide(state, {"type": "moved", "version": "b"}, self.cfg)["state"]
        self.assertEqual((found["state"], found["version"]), ("needs_person", "b"))

    def test_blocked_and_fatal_errors_never_auto_retry(self):
        res_b = decide(
            self.at("working"),
            {"type": "round_done", "status": "blocked", "blocker": "Need API key"},
            self.cfg,
        )
        self.assertEqual(res_b["state"]["state"], "needs_person")
        self.assertEqual(res_b["actions"][0]["kind"], "notify")

        for kind in ("fatal", "unusable"):
            with self.subTest(kind=kind):
                res_f = decide(
                    self.at("working"),
                    {"type": "error", "errorKind": kind, "message": "Crash"},
                    self.cfg,
                )
                self.assertEqual(res_f["state"]["state"], "needs_person")
                self.assertIsNone(res_f["state"]["wait"])
                self.assertEqual(res_f["actions"][0]["kind"], "notify")

    def test_a_blocked_round_names_the_protected_paths_it_needs(self):
        event = {
            "type": "round_done",
            "status": "blocked",
            "blocker": "The build settings must change. " + "They are old. " * 50,
            "protected": [".github/ci.yml", "pyproject.toml"],
        }
        reason = decide(self.at("working"), event, self.cfg)["state"]["needsPerson"]["reason"]
        shown = format_notification(reason, "", [])
        for text in ("The build settings must change", *event["protected"]):
            self.assertIn(text, shown)

    def test_transient_and_usage_limit_schedule_waits(self):
        res_t = decide(
            self.at("working"),
            {
                "type": "error",
                "errorKind": "transient",
                "message": "502",
                "stage": "plan",
                "now": "2026-12-21T10:00:00Z",
            },
            self.cfg,
        )
        self.assertEqual(res_t["state"]["wait"]["kind"], "retry")
        self.assertEqual(res_t["state"]["retryCount"], 1)
        self.assertEqual(res_t["state"]["wait"]["until"], "2026-12-21T10:15:00Z")

        res_u = decide(
            self.at("working"),
            {
                "type": "error",
                "errorKind": "usage_limit",
                "message": "limit",
                "stage": "implement",
                "resetAt": "2026-12-21T12:00:00Z",
            },
            self.cfg,
        )
        self.assertEqual(res_u["state"]["wait"]["kind"], "usage_limit")
        self.assertEqual(res_u["state"]["wait"]["until"], "2026-12-21T12:00:00Z")
