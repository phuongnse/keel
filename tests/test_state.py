"""Tests for single state document (`keel/state.py`)."""

from __future__ import annotations

import unittest

from keel.state import (
    ROOM,
    decode_state,
    find_state,
    fit,
    new_state,
    render_state,
)
from keel.textutil import LIMIT_COMMENT, too_long


class StateTests(unittest.TestCase):
    def test_round_trip_and_trust_filter(self):
        doc = new_state(7, "Add feature")
        doc["state"] = "working"
        doc["change"] = 12
        body = render_state(doc)
        parsed = decode_state(body)
        self.assertEqual(parsed, doc)

        comments = [
            {"id": 3, "body": body, "user": {"login": "keel-agent[bot]", "type": "Bot"}},
            {"id": 1, "body": body, "user": {"login": "github-actions[bot]", "type": "Bot"}},
            {"id": 2, "body": body, "user": {"login": "mallory", "type": "User"}},
        ]
        found = find_state(comments, expected_login="keel-agent[bot]")
        self.assertIsNotNone(found)
        self.assertEqual(found.comment_id, 3)

    def test_rejects_wrong_schema_version_or_corrupt_marker(self):
        self.assertIsNone(decode_state("<!-- keel:state not-base64!!! -->"))
        self.assertIsNone(decode_state("no marker here"))

    def test_the_comment_links_the_pull_request_only_from_elsewhere(self):
        for item, linked in ((4, False), (1, True)):
            doc = {**new_state(item), "state": "accepting", "change": 4}
            self.assertEqual("#4" in render_state(doc), linked)

    def test_the_comment_says_where_the_item_stands(self):
        run = "https://example.com/run/1"
        doc = {**new_state(1), "state": "fixing", "lastRun": run}
        body = render_state(doc)
        self.assertIn("### Keel state: Fixing the change", body)
        self.assertIn(f"\n**Run:** [log]({run})", body)
        self.assertNotIn("Next step", body)
        self.assertNotIn("Tries again", body)

    def test_the_comment_says_what_a_person_can_do(self):
        asked = {"reason": "It has no plan", "step": "Check the run log, then {go} or {fix}."}
        body = render_state({**new_state(1), "state": "needs_person", "needsPerson": asked})
        self.assertIn("### Keel state: Needs you\n\nIt has no plan", body)
        self.assertIn("**Next step:** Check the run log, then `/keel go` or `/keel fix`.", body)

    def test_the_comment_says_when_keel_tries_again(self):
        wait = {"kind": "limit", "until": "2026-01-02T03:04:05Z", "stage": "fix"}
        body = render_state({**new_state(1), "state": "fixing", "wait": wait})
        self.assertIn("**Tries again:** after 2026-01-02T03:04:05Z (`limit`)", body)

    def checked(self, **fields):
        """A document with checks whose output is far longer than a comment holds."""
        checks = [{"name": f"c{i}", "passed": False, "output": "é" * 9000} for i in range(10)]
        return {**new_state(1), "state": "needs_person", "lastChecks": checks, **fields}

    def test_a_document_that_fits_keeps_all_of_it(self):
        check = {"name": "t", "passed": False, "output": "x" * 20_000}
        doc = {**new_state(1), "lastChecks": [check]}
        self.assertIs(fit(doc), doc)

    def test_only_what_can_be_read_again_gets_shorter_and_says_so(self):
        asked = {"reason": "why " * 20_000, "step": "{go}."}
        doc = self.checked(plan={"summary": "p" * 20_000}, note="n" * 6000, needsPerson=asked)
        found = fit(doc)
        self.assertLessEqual(len(render_state(found)), LIMIT_COMMENT)
        self.assertEqual((found["plan"], found["note"]), (doc["plan"], doc["note"]))
        for check in found["lastChecks"]:
            output = check["output"]
            self.assertIn("(truncated)", output)
            self.assertEqual((output[0], output[-1]), ("é", "é"))  # both ends stay
        self.assertTrue(found["needsPerson"]["reason"].endswith("… (truncated)"))
        self.assertEqual(len(doc["lastChecks"][0]["output"]), 9000)  # the caller's stays whole

    def test_many_settled_findings_leave_room_for_the_rest(self):
        past = [{"title": "t" * 300, "location": str(number)} for number in range(300)]
        found = fit({**new_state(1), "pastFindings": past})
        self.assertLessEqual(len(render_state(found)), LIMIT_COMMENT)
        self.assertEqual(found["pastFindings"][-1], past[-1], "the oldest go first")

    def test_plan_note_and_findings_fit_at_their_full_share(self):
        for letter in ("x", "é", "語", "🐛"):
            with self.subTest(letter=letter):
                full = {}
                for field, room in ROOM.items():
                    text = letter * ((room - 2) // len(letter.encode()))  # its quotes take two
                    self.assertEqual(too_long(text, room), "")
                    self.assertIn("at most", too_long(text + letter * 4, room))
                    full[field] = text
                asked = {"reason": "r" * 30_000, "step": "{go}."}
                run = "https://github.com/some-owner/some-repository/actions/runs/12345678901"
                runs = {"lastRun": run, "lastChecksRun": run}
                found = fit(self.checked(needsPerson=asked, **runs, **full))
                self.assertLessEqual(len(render_state(found)), LIMIT_COMMENT)
                self.assertEqual({field: found[field] for field in ROOM}, full)

    def test_a_document_that_cannot_fit_says_so(self):
        with self.assertRaisesRegex(ValueError, "item 1 does not fit in a comment"):
            fit({**new_state(1), "plan": {"summary": "p" * LIMIT_COMMENT}})
