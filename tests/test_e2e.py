"""Local end-to-end pipeline tests using a real temporary git repo and an in-memory fake GitHub."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from keel.agent import save_patch
from keel.checks import run_checks
from keel.config import default_config
from keel.runner import (
    load_issue_state,
    publish_stage,
    report_round,
    route_event,
    run_sweep,
    start_command,
)


class FakeGitHub:
    """Minimal in-memory GitHub client implementing the subset Keel's runner uses."""

    def __init__(self, issues: dict[int, dict[str, Any]], app_login: str = "keel-agent[bot]"):
        self.app_login = app_login
        self.issues = issues
        self._comments: dict[int, list[dict[str, Any]]] = {n: [] for n in issues}
        self._next_comment_id = 1
        self._next_pr = 100
        self.pulls: dict[int, dict[str, Any]] = {}
        self.statuses: list[tuple[str, str, str, str]] = []
        # Where each of the statuses links to, in the same order.
        self.targets: list[str | None] = []
        self.merges: list[tuple[int, str, str]] = []
        self.stopped: list[tuple[int, int]] = []  # the pull request, and the statuses before
        self.dispatches: list[tuple[str, str, dict[str, Any]]] = []
        self.readers: set[str] = set()
        self.blockers: dict[int, list[dict[str, Any]]] = {}
        self.open_milestones: list[dict[str, Any]] = []
        self.reactions: list[tuple[int, str]] = []
        self.links: list[tuple[int, str, int]] = []
        self.runs: dict[str, list[dict[str, Any]]] = {}
        self.ahead = 0
        self.required = {"keel/checks": 7, "keel/review": 7}
        self.reruns: list[int] = []

    def react(self, comment_id: int, content: str = "eyes"):
        self.reactions.append((comment_id, content))

    def issue(self, number: int):
        return self.issues[number]

    def open_issues(self):
        return [i for i in self.issues.values() if i.get("state", "open") == "open"]

    def closed_issues(self, since: str):
        found = [i for i in self.issues.values() if i.get("state") == "closed"]
        return [i for i in found if i["closed_at"] >= since]

    def comments(self, number: int):
        return list(self._comments.get(number, []))

    def comment(self, number: int, body: str):
        rec = {
            "id": self._next_comment_id,
            "body": body,
            "user": {"login": self.app_login, "type": "Bot"},
            "html_url": f"https://github.com/o/r/issues/{number}#issuecomment-{self._next_comment_id}",
        }
        self._next_comment_id += 1
        self._comments.setdefault(number, []).append(rec)
        return rec

    def update_comment(self, comment_id: int, body: str):
        for lst in self._comments.values():
            for rec in lst:
                if rec["id"] == comment_id:
                    rec["body"] = body
                    return rec
        raise KeyError(comment_id)

    def create_pull(self, title: str, head: str, base: str, body: str):
        pr_num = self._next_pr
        self._next_pr += 1
        pr = {
            "number": pr_num,
            "title": title,
            "head": {"ref": head, "sha": "c" * 40},
            "base": {"ref": base},
            "node_id": f"PR{pr_num}",
            "state": "open",
            "body": body,
            "mergeable": True,
            "user": {"login": self.app_login, "type": "Bot"},
        }
        self.pulls[pr_num] = pr
        return pr

    def open_pulls(self, branch: str):
        found = self.pulls.values()
        return [p for p in found if p["head"]["ref"] == branch and p["state"] == "open"]

    def update_issue(self, number: int, milestone=None, labels=(), assignees=(), body=None):
        given = {
            "milestone": milestone,
            "labels": list(labels),
            "assignees": list(assignees),
            "body": body,
        }
        self.pulls[number].update({k: v for k, v in given.items() if v not in (None, [])})

    def can_write(self, user: str):
        return user not in self.readers

    def blocked_by(self, number: int):
        return self.blockers.get(number, [])

    def milestones(self):
        return self.open_milestones

    def create_issue(self, title: str, body: str, milestone=None, labels=()):
        number = max(self.issues, default=0) + 1
        self.issues[number] = {
            "number": number,
            "id": number * 1000,
            "title": title,
            "body": body,
            "state": "open",
            "milestone": {"number": milestone} if milestone else None,
            "labels": [{"name": name} for name in labels],
            "user": {"login": self.app_login, "type": "Bot"},
        }
        return self.issues[number]

    def close_issue(self, number: int, at: str | None = None, reason: str = "completed"):
        at = at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.issues[number].update(state="closed", state_reason=reason, closed_at=at)

    def add_sub_issue(self, number: int, child_id: int):
        self.links.append((number, "parent of", child_id // 1000))

    def add_blocked_by(self, number: int, blocker_id: int):
        self.links.append((number, "blocked by", blocker_id // 1000))
        self.blockers.setdefault(number, []).append(self.issues[blocker_id // 1000])

    def labeled_issues(self, label: str):
        found = self.issues.values()
        return [i for i in found if label in [name["name"] for name in i["labels"]]]

    def workflow_runs(self, workflow: str, branch: str):
        return self.runs.get(workflow, [])

    def commits_since(self, sha: str, branch: str):
        return self.ahead

    def rerun_failed_jobs(self, run_id: int):
        self.reruns.append(run_id)

    def attempt_jobs(self, run_id: int, attempt: int):
        steps = [{"name": "Unit tests", "conclusion": "failure"}]
        return [{"id": 5, "name": "test", "conclusion": "failure", "steps": steps}]

    def job_log(self, job_id: int):
        return "2026-12-21T10:00:00.1234567Z ok\n2026-12-21T10:00:01.1234567Z AssertionError\n"

    def changed_files(self, base: str, sha: str) -> list[dict[str, Any]]:
        return []

    def pull(self, number: int):
        return self.pulls[number]

    def set_status(self, sha: str, context: str, state: str, description: str, target_url=None):
        self.statuses.append((sha, context, state, description))
        self.targets.append(target_url)

    def rules(self, branch: str):
        checks = [{"context": name, "integration_id": app} for name, app in self.required.items()]
        parameters = {"required_status_checks": checks}
        return [{"type": "required_status_checks", "parameters": parameters}]

    def auto_merge(self, pull: dict[str, Any], sha: str, method: str):
        self.merges.append((pull["number"], sha, method))

    def stop_auto_merge(self, pull: dict[str, Any]):
        self.stopped.append((pull["number"], len(self.statuses)))

    def dispatch(self, workflow: str, ref: str, inputs: dict[str, Any], run_details: bool = False):
        self.dispatches.append((workflow, ref, inputs))


def _init_git_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=path, check=True)


class EndToEndPipelineTests(unittest.TestCase):
    def setUp(self):
        self.cfg = default_config()
        self.cfg["hosts"]["github"]["app"] = "keel-agent"
        self.cfg["accept"]["auto"] = True
        self.cfg["autopilot"]["enabled"] = True
        self.cfg["hosts"]["github"]["notify"] = ["phuongnse"]
        python = Path(sys.executable).as_posix()
        self.cfg["checks"] = [
            {
                "name": "ok",
                "run": f"'{python}' -c 'import app; assert app.add(2,3)==5'",
                "timeout_minutes": 1,
            }
        ]

    def test_happy_path_plan_implement_verify_review_merge(self):
        gh = FakeGitHub(
            {
                1: {
                    "number": 1,
                    "title": "Add multiply",
                    "labels": [{"name": "enhancement"}],
                    "author_association": "OWNER",
                }
            }
        )
        # 1. Sweep picks up issue #1 and dispatches /keel plan.
        planned = run_sweep(gh, self.cfg, "keel.yml", "main", now="2026-12-21T10:00:00Z")
        self.assertEqual([d["command"] for d in planned], ["plan"])
        self.assertEqual(len(gh.dispatches), 1)

        # 2. Route accepts writer's /keel plan.
        routed = route_event(
            "issue_comment",
            {
                "action": "created",
                "issue": {"number": 1},
                "comment": {"body": "/keel plan", "user": {"type": "User"}},
            },
            self.cfg,
            has_write_access=True,
        )
        self.assertEqual(routed["action"], "run")
        self.assertEqual(routed["command"], "plan")

        # 3. Publish clean plan -> autopilot immediately dispatches go.
        pub_plan = publish_stage(
            gh,
            self.cfg,
            1,
            {
                "stage": "plan",
                "result": {
                    "status": "ready",
                    "summary": "Add multiply(a, b) to app.py",
                    "changes": ["Add multiply helper"],
                    "assumptions": ["Keep pure function"],
                    "questions": [],
                    "mechanisms": [
                        {
                            "problem": "Multiplying",
                            "today": "app.py",
                            "action": "improve",
                            "kind": "logic",
                            "how": "One more function",
                        }
                    ],
                    "implementation_notes": ["Edit app.py"],
                    "protected": [],
                    "profile": "",
                    "parts": [],
                },
            },
        )
        self.assertEqual(pub_plan["state"]["state"], "working")
        self.assertEqual(gh.dispatches[-1][2]["command"], "go")

        # 4. Implement in a real git repo and produce patch.diff.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "app.py").write_text(
                "def add(a, b):\n    return a + b\n\ndef multiply(a, b):\n    return a * b\n",
                encoding="utf-8",
            )
            patch_file = repo / "patch.diff"
            save_patch(repo, patch_file)
            subprocess.run(["git", "reset", "-q", "--hard"], cwd=repo, check=True)

            pub_impl = publish_stage(
                gh,
                self.cfg,
                1,
                {
                    "stage": "implement",
                    "result": {
                        "status": "done",
                        "summary": "Added multiply",
                        "changes": ["Added multiply(a, b)"],
                        "assumptions": [],
                        "testing": "Checked add and multiply",
                        "blocker": "",
                        "protected": [],
                    },
                },
                patch_file=patch_file,
                workdir=repo,
            )
            self.assertEqual(pub_impl["state"]["state"], "checking")
            self.assertIsNotNone(pub_impl["change"])
            self.assertEqual(gh.pulls[pub_impl["change"]]["title"], "Add multiply")
            self.assertIsNotNone(pub_impl["version"])

            # 5. Verify checks run on the real repo checkout.
            head = pub_impl["version"]
            gh.pulls[pub_impl["change"]]["head"]["sha"] = head
            checks = {**run_checks(self.cfg, repo), "version": head}
            self.assertTrue(checks["passed"])

            # 6. Report with thin review approve -> merges PR!
            rep = report_round(
                gh,
                self.cfg,
                1,
                checks,
                review_payload={
                    "version": head,
                    "diffComplete": True,
                    "result": {
                        "verdict": "approve",
                        "summary": "Clean and minimal.",
                        "findings": [],
                        "mechanisms": [{"problem": "multiply", "solved_by": "app.py"}],
                    },
                },
            )
            self.assertEqual(rep["state"]["state"], "accepting")
            self.assertEqual(len(gh.merges), 1)
            self.assertEqual(gh.merges[0][0], pub_impl["change"])
            self.assertIn(("keel/checks", "success"), [(s[1], s[2]) for s in gh.statuses])
            self.assertIn(("keel/review", "success"), [(s[1], s[2]) for s in gh.statuses])

    def test_protected_path_stops_publish_and_mentions_owner(self):
        gh = FakeGitHub(
            {
                2: {
                    "number": 2,
                    "title": "Edit workflow",
                    "labels": [],
                    "author_association": "OWNER",
                }
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            wf = repo / ".github" / "workflows"
            wf.mkdir(parents=True)
            (wf / "ci.yml").write_text("name: CI\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(
                ["git", "commit", "-m", "add ci"], cwd=repo, check=True, capture_output=True
            )
            subprocess.run(
                ["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo, check=True
            )

            patch = (
                "--- a/.github/workflows/ci.yml\n"
                "+++ b/.github/workflows/ci.yml\n"
                "@@ -1 +1 @@\n-name: CI\n+name: Evil\n"
            )
            patch_file = repo / "patch.diff"
            patch_file.write_text(patch, encoding="utf-8", newline="\n")

            start_command(gh, self.cfg, 2, "go")
            res = publish_stage(
                gh,
                self.cfg,
                2,
                {
                    "stage": "implement",
                    "result": {
                        "status": "done",
                        "summary": "Edit workflow",
                        "changes": [],
                        "assumptions": [],
                        "testing": "",
                        "blocker": "",
                        "protected": [],
                    },
                },
                patch_file=patch_file,
                workdir=repo,
            )
            self.assertEqual(res["state"]["state"], "needs_person")
            self.assertEqual(gh.pulls, {})
            self.assertEqual(gh.merges, [])
            _, st = load_issue_state(gh, 2, self.cfg)
            self.assertIn(".github/workflows/ci.yml", st["needsPerson"]["reason"])
            self.assertTrue(any("@phuongnse" in c["body"] for c in gh.comments(2)))

    def test_ambiguous_plan_stops_for_human_instead_of_auto_answering(self):
        gh = FakeGitHub(
            {3: {"number": 3, "title": "Ambiguous", "labels": [], "author_association": "OWNER"}}
        )
        start_command(gh, self.cfg, 3, "plan")
        res = publish_stage(
            gh,
            self.cfg,
            3,
            {
                "stage": "plan",
                "result": {
                    "status": "ready",
                    "summary": "Need decision",
                    "changes": [],
                    "assumptions": [],
                    "questions": [{"question": "JSON or YAML?", "options": ["JSON", "YAML"]}],
                    "mechanisms": [
                        {
                            "problem": "Storing",
                            "today": "Nothing; looked in app.py",
                            "action": "new",
                            "kind": "logic",
                            "how": "A file",
                        }
                    ],
                    "implementation_notes": [],
                    "protected": [],
                    "profile": "",
                    "parts": [],
                },
            },
        )
        self.assertEqual(res["state"]["state"], "needs_person")
        self.assertEqual(gh.dispatches, [])
        asked = gh.comments(3)[-1]["body"]
        self.assertIn("@phuongnse", asked)
        self.assertIn("- JSON or YAML? (JSON, YAML)", asked)

    def test_start_command_updates_state_with_run_url_and_reacts_eyes(self):
        gh = FakeGitHub(
            {8: {"number": 8, "title": "Demo", "labels": [], "author_association": "OWNER"}}
        )
        run_url = "https://github.com/phuongnse/keel-sandbox/actions/runs/999"
        dec = start_command(gh, self.cfg, 8, "plan", comment_id=55, run_url=run_url)
        self.assertEqual(dec["state"]["state"], "planning")
        self.assertEqual(dec["state"]["lastRun"], run_url)
        self.assertEqual(gh.reactions, [(55, "eyes")])
        self.assertIn(run_url, gh.comments(8)[0]["body"])

    def test_failed_job_and_closed_issue_keep_state_accurate(self):
        gh = FakeGitHub(
            {9: {"number": 9, "title": "Crash", "labels": [], "author_association": "OWNER"}}
        )
        start_command(gh, self.cfg, 9, "plan")
        rep = report_round(gh, self.cfg, 9, {}, failed_job="agent")
        self.assertEqual(rep["state"]["state"], "needs_person")
        self.assertIn("agent", rep["state"]["needsPerson"]["reason"])

        gh.close_issue(9)
        run_sweep(gh, self.cfg, "keel.yml", "main")
        _, st = load_issue_state(gh, 9, self.cfg)
        self.assertEqual(st["state"], "closed")
