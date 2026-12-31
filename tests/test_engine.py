"""Tests for Keel's pure decision engine (`keel/engine/`)."""

from __future__ import annotations

import re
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
        event = {
            "type": "plan_done",
            "plan": {**plan, "status": "blocked", "protected": [".github/ci.yml"]},
        }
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
            "status": "blocked",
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
        # The same path as a remark: whether an agent makes one must not decide anything.
        event = {"type": "plan_done", "plan": {**plan, "status": "ready"}, "autopilot": True}
        res = decide(self.at("planning"), event, self.cfg)
        self.assertEqual(res["state"]["state"], "working")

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

    def verified(self, *findings, verdict="approve", **fields):
        """The decision on a change whose checks passed and whose whole review found these."""
        self.cfg["accept"]["auto"] = True
        found = [{"title": f"{s} thing", "location": "a", "severity": s} for s in findings]
        event = {"type": "verify_done", "version": "a", "checksPassed": True}
        event.update(reviewComplete=True, review={"verdict": verdict, "findings": found})
        event.update(fields)
        state = dict(self.state, state="checking", change=7, version="a")
        return decide(state, event, self.cfg)

    def test_only_a_person_lets_in_a_change_of_protected_paths(self):
        res = self.verified(protected=["rules/a.md"])
        self.assertEqual(res["state"]["state"], "ready")
        self.assertEqual([action["kind"] for action in res["actions"]], ["notify"])
        self.assertIn("rules/a.md", res["state"]["needsPerson"]["reason"])
        self.assertEqual(self.verified(protected=[])["state"]["state"], "accepting")
        partly = self.verified(protected=["rules/a.md"], reviewComplete=False)
        self.assertIn("rules/a.md", partly["state"]["needsPerson"]["reason"])

    def test_something_new_that_nobody_agreed_to_asks_a_person_at_once(self):
        # No fix round: an agent would take out what the person may want.
        for findings in (["consent"], ["blocking", "consent"]):
            for verdict in ("approve", "request_changes"):
                with self.subTest(findings=findings, verdict=verdict):
                    res = self.verified(*findings, verdict=verdict)
                    self.assertEqual(res["state"]["state"], "needs_person")
                    self.assertIn("consent thing", res["state"]["needsPerson"]["reason"])
                    self.assertEqual(res["state"]["fixRounds"], 0)
        self.assertEqual(self.verified("suggestion")["state"]["state"], "accepting")

    def test_a_weakness_that_the_change_brings_blocks_and_one_from_before_does_not(self):
        for findings in (["existing"], ["existing", "suggestion"]):
            with self.subTest(findings=findings):
                self.assertEqual(self.verified(*findings)["state"]["state"], "accepting")
        for verdict in ("approve", "request_changes"):
            with self.subTest(verdict=verdict):
                res = self.verified("blocking", "existing", verdict=verdict)
                self.assertEqual(res["state"]["state"], "fixing")
        # Come upon late, it is still nothing that a person has to decide on.
        late = {"severity": "existing", "title": "Old", "location": "a", "origin": "missed"}
        res = self.verified(review={"verdict": "approve", "findings": [late]})
        self.assertEqual(res["state"]["state"], "accepting")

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

    def reviewed(self, state, *findings, version="v1"):
        """The state after a whole review of `version` that found these."""
        verdict = "request_changes" if findings else "approve"
        event = {"type": "verify_done", "version": version, "checksPassed": True}
        event.update(reviewComplete=True, review={"verdict": verdict, "findings": [*findings]})
        state = {**state, "state": "checking", "version": version}
        return decide(state, event, self.cfg)["state"]

    def test_no_round_forgets_what_an_earlier_one_found(self):
        def finding(title, **fields):
            return {"severity": "blocking", "title": title, "location": "a", "body": "b", **fields}

        def past(state):
            return [f["title"] for f in state["pastFindings"]]

        state = self.reviewed(self.at("checking"), finding("A"), finding("B"))
        self.assertEqual((past(state), state["reviewedVersion"]), ([], "v1"))
        again = finding("B, said otherwise", origin="earlier", number=2)
        state = self.reviewed(state, again, finding("C", origin="edit", number=0), version="v2")
        self.assertEqual((past(state), state["reviewedVersion"]), (["A"], "v2"))
        # A is the third of what the next review is told, and it came back.
        state = self.reviewed(state, finding("A", origin="earlier", number=3), version="v3")
        self.assertEqual(past(state), ["B, said otherwise", "C"])

    def test_what_earlier_reviews_missed_is_for_a_person(self):
        """Else each round could find something else, and none would be the last."""
        late = {"severity": "blocking", "title": "Late", "location": "a", "body": "b", "number": 0}
        state = self.reviewed(self.at("checking"), {**late, "origin": "missed"})
        self.assertEqual((state["state"], state["fixRounds"]), ("needs_person", 0))
        self.assertIn("Late", state["needsPerson"]["reason"])
        state = self.reviewed(self.at("checking"), {**late, "origin": "edit"})
        self.assertEqual(state["state"], "fixing")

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

    def test_a_round_that_needs_protected_paths_says_what_comes_next(self):
        paths = {"protected": [".github/ci.yml"]}
        cases = (
            ("blocked with protected paths", {"status": "blocked", "blocker": "Stuck", **paths}),
            ("protected paths, not blocked", {"status": "done", **paths}),
        )
        for name, fields in cases:
            with self.subTest(name):
                res = decide(self.at("working"), {"type": "round_done", **fields}, self.cfg)
                self.assertEqual(res["state"]["state"], "needs_person")
                step = res["state"]["needsPerson"]["step"]
                # The review comes first: the change made by hand is what it checks.
                self.assertEqual(re.findall(r"\{(\w+)\}", step), ["review", "fix"])
        blocked = {"type": "round_done", "status": "blocked", "blocker": "Need API key"}
        res = decide(self.at("working"), blocked, self.cfg)
        self.assertEqual(res["state"]["state"], "needs_person")
        step = res["state"]["needsPerson"]["step"]
        self.assertEqual(re.findall(r"\{(\w+)\}", step), ["fix"])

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
