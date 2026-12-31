"""Tests for the GitHub client (`keel/github.py`) against canned answers."""

from __future__ import annotations

import io
import json
import unittest
from datetime import UTC, datetime
from http.client import IncompleteRead
from unittest import mock
from urllib.error import HTTPError

from keel.github import GitHub, GitHubError

BOT = {"login": "keel-agent[bot]", "type": "Bot"}


def _failure(status, headers=None):
    return HTTPError("https://x", status, "no", headers or {}, io.BytesIO(b"no"))


def _made(**fields):
    """What a bot made just now, as GitHub lists it."""
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"user": BOT, "created_at": now, **fields}


class GitHubTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.bodies = []
        self.answers = []
        self.slept = []
        for name, fake in (("urlopen", self.open), ("time.sleep", self.slept.append)):
            patch = mock.patch(f"keel.github.{name}", fake)
            patch.start()
            self.addCleanup(patch.stop)
        self.gh = GitHub("o/r", "token", "https://api.github.com")

    def open(self, request, timeout):
        self.sent.append((request.get_method(), request.full_url))
        self.bodies.append(request.data)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(json.dumps(answer).encode())

    def test_only_errors_that_may_pass_are_tried_again(self):
        self.answers = [_failure(502), {"number": 1}]
        self.assertEqual(self.gh.issue(1), {"number": 1})
        self.assertEqual(self.slept, [2])
        self.answers = [_failure(403)]
        with self.assertRaises(GitHubError):
            self.gh.issue(1)

    def test_a_near_rate_limit_is_waited_for_and_a_far_one_is_not(self):
        self.answers = [_failure(429, {"retry-after": "30"}), {"number": 1}]
        self.gh.issue(1)
        self.assertAlmostEqual(self.slept[0], 31, delta=2)
        self.answers = [_failure(429, {"retry-after": "3000"})]
        with self.assertRaises(GitHubError) as caught:
            self.gh.issue(1)
        self.assertTrue(caught.exception.rate_limited)

    def methods(self):
        return [method for method, _ in self.sent]

    def test_what_was_made_although_its_answer_was_lost_is_not_made_twice(self):
        for name, create, made in (
            ("comment", lambda: self.gh.comment(1, "hi"), _made(number=7, body="hi")),
            ("issue", lambda: self.gh.create_issue("T", "B"), _made(number=7, title="T", body="B")),
            (
                "pull request",
                lambda: self.gh.create_pull("T", "keel/1", "main", "B"),
                _made(number=7, base={"ref": "main"}),
            ),
        ):
            with self.subTest(name):
                self.sent.clear()
                self.answers = [_failure(502), [made]]
                self.assertEqual(create()["number"], 7)
                self.assertEqual(self.methods(), ["POST", "GET"])

    def test_a_refusal_after_a_lost_answer_finds_what_was_made(self):
        # The list may not show it yet, so GitHub refuses the second try.
        pull = _made(number=7, base={"ref": "main"})
        self.answers = [_failure(502), [], _failure(422), [pull]]
        self.assertEqual(self.gh.create_pull("T", "keel/1", "main", "B"), pull)
        self.assertEqual(self.methods(), ["POST", "GET", "POST", "GET"])

    def test_the_last_lost_answer_is_looked_into_too(self):
        lost = [_failure(502), []]
        self.answers = [*lost, *lost, _failure(502), [_made(number=7, body="hi")]]
        self.assertEqual(self.gh.comment(1, "hi")["number"], 7)
        self.assertEqual(self.methods(), ["POST", "GET"] * 3)

    def test_a_server_error_that_names_a_time_is_looked_into_before_anything_is_sent(self):
        self.answers = [_failure(503, {"retry-after": "1"}), [_made(number=7, body="hi")]]
        self.assertEqual(self.gh.comment(1, "hi")["number"], 7)
        self.assertEqual(self.methods(), ["POST", "GET"])

    def test_a_named_time_is_waited_for_before_it_is_sent_again(self):
        self.answers = [_failure(503, {"retry-after": "30"}), [], {"number": 8}]
        self.assertEqual(self.gh.comment(1, "hi"), {"number": 8})
        self.assertEqual(self.methods(), ["POST", "GET", "POST"])
        self.assertEqual(len(self.slept), 1)
        self.assertAlmostEqual(self.slept[0], 31, delta=2)

    def test_a_far_named_time_is_not_waited_for(self):
        self.answers = [_failure(503, {"retry-after": "3000"}), []]
        with self.assertRaisesRegex(GitHubError, "503"):
            self.gh.comment(1, "hi")
        self.assertEqual(self.methods(), ["POST", "GET"])
        self.assertEqual(self.slept, [])

    def test_an_answer_that_breaks_off_is_a_lost_one(self):
        self.answers = [IncompleteRead(b"{"), [_made(number=7, body="hi")]]
        self.assertEqual(self.gh.comment(1, "hi")["number"], 7)
        self.assertEqual(self.methods(), ["POST", "GET"])

    def test_only_what_a_bot_made_just_now_is_taken_for_it(self):
        same = _made(number=7, title="T", body="B")
        person = {**same, "user": {"login": "eve", "type": "User"}}
        old = {**same, "created_at": "2020-01-01T00:00:00Z"}
        self.answers = [_failure(502), [person, old], {"number": 8}]
        self.assertEqual(self.gh.create_issue("T", "B"), {"number": 8})
        self.assertEqual(self.methods(), ["POST", "GET", "POST"])

    def test_nothing_is_sent_again_unless_github_says_what_is_there(self):
        self.answers = [_failure(502), _failure(403)]
        with self.assertRaisesRegex(GitHubError, "403"):
            self.gh.create_issue("T", "B")
        self.assertEqual(self.methods(), ["POST", "GET"])

    def test_a_refusal_at_the_first_try_is_the_answer(self):
        self.answers = [_failure(422)]
        with self.assertRaisesRegex(GitHubError, "422"):
            self.gh.create_pull("T", "keel/1", "main", "B")
        self.assertEqual(self.methods(), ["POST"])

    def test_a_list_that_github_wraps_is_read_over_all_pages(self):
        first = [{"name": f"S{number}"} for number in range(100)]
        self.answers = [{"secrets": first}, {"secrets": [{"name": "LAST"}]}]
        names = self.gh.secret_names()
        self.assertEqual((len(names), names[-1]), (101, "LAST"))
        self.answers = [{"secrets": []}]
        self.assertEqual(self.gh.secret_names(shared=True), [])
        self.assertIn("/actions/organization-secrets?", self.sent[-1][1])

    def test_a_long_list_is_read_whole_or_not_at_all(self):
        page = [{"number": number} for number in range(100)]
        self.answers = [page] * 11 + [[{"number": "last"}]]
        found = self.gh.labeled_issues("bug")
        self.assertEqual((len(found), found[-1]["number"]), (1101, "last"))
        self.answers = [page] * 11 + [_failure(422)]
        with self.assertRaisesRegex(GitHubError, "422: no"):
            self.gh.open_issues()
        self.answers = [{"jobs": page}, {"jobs": [{"number": "last"}]}]
        self.assertEqual(len(self.gh.attempt_jobs(5, 1)), 101)

    def test_the_rules_of_a_branch_keep_where_they_come_from(self):
        self.answers = [[{"type": "deletion", "ruleset_id": 3}]]
        self.assertEqual(self.gh.rules("a/b"), [{"type": "deletion", "ruleset_id": 3}])
        self.assertIn("/rules/branches/a%2Fb?", self.sent[0][1])

    def test_two_versions_are_compared_in_one_question_that_names_both(self):
        files = [{"filename": "app.py"}]
        self.answers = [{"files": files}, {"ahead_by": 3}, {"merge_base_commit": {"sha": "f"}}]
        self.assertEqual(self.gh.changed_files("a/b", "abc"), files)
        self.assertEqual(self.gh.commits_since("abc", "a/b"), 3)
        self.assertEqual(self.gh.merge_base("a/b", "abc"), "f")
        compare = "https://api.github.com/repos/o/r/compare"
        asked = [f"{compare}/a%2Fb...abc?per_page=1", f"{compare}/abc...a%2Fb?per_page=1"]
        asked.append(asked[0])
        self.assertEqual(self.sent, [("GET", url) for url in asked])

    def test_an_update_sends_a_text_only_when_given(self):
        self.answers = [{}, {}]
        self.gh.update_issue(1, labels=["bug"])
        self.gh.update_issue(1, body="")
        self.assertEqual([json.loads(b) for b in self.bodies], [{"labels": ["bug"]}, {"body": ""}])

    def test_closed_issues_are_asked_for_by_time(self):
        self.answers = [[{"number": 1}]]
        self.assertEqual(self.gh.closed_issues("2026-01-01T00:00:00Z"), [{"number": 1}])
        url = self.sent[0][1]
        self.assertIn("state=closed", url)
        self.assertIn("since=2026-01-01", url)

    def test_the_token_stays_with_github(self):
        with mock.patch("keel.github.urlopen") as opened:
            opened.return_value.__enter__.return_value.read.return_value = b"log"
            self.assertEqual(self.gh.job_log(5), "log")
        request = opened.call_args.args[0]
        self.assertTrue(request.has_header("Authorization"))
        # `headers` is what urllib sends again to the host that a redirect names.
        self.assertNotIn("Authorization", request.headers)

    def editors(self, *revisions, more=False):
        """The editors that `comments` finds for a comment with these (login, text) edits."""
        comment = {"id": 1, "node_id": "N", "user": BOT, "created_at": "1", "updated_at": "2"}
        nodes = [
            {"editedAt": str(at), "diff": text, "editor": {"__typename": kind, "login": login}}
            for at, (kind, login, text) in enumerate(revisions)
        ]
        edits = {"nodes": nodes[::-1], "pageInfo": {"hasNextPage": more, "endCursor": None}}
        found = {"data": {"nodes": [{"userContentEdits": edits}]}}
        self.answers = [[comment], found, found]
        return self.gh.comments(1)[0]["editors"]

    def test_who_changed_a_comment_of_the_app(self):
        app = ("Bot", "keel-agent", "- [ ] a")
        self.assertEqual(self.editors(app, app), ["keel-agent[bot]"])
        # Ticking a box is no change of the text; anything else is, and so is what is unknown.
        self.assertEqual(self.editors(app, ("User", "eve", "- [x] a")), ["keel-agent[bot]"])
        self.assertIn("eve", self.editors(app, ("User", "eve", "- [x] b")))
        self.assertIn("", self.editors(app, app, more=True))
