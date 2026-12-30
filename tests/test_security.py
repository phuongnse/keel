"""The hard rules "One mechanism per problem", "Safe" and "Merged only when right" of AGENTS.md."""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from keel.agent import run_stage, save_patch
from keel.cli import _may_command
from keel.config import default_config
from keel.engine.decide import decide, needs_consent
from keel.engine.prompts import OUTPUT_SCHEMAS
from keel.gitutil import git
from keel.publish import apply_and_commit, find_protected
from keel.redact import Redactor
from keel.runtimes.base import Spec, reserved
from keel.runtimes.claude_code import ClaudeCode
from keel.state import (
    bot_record,
    by_bot,
    changed_by,
    inert_markers,
    new_state,
    record_editors,
)
from tests.fakes import fake_claude

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
# Those that others call.
SHARED = [*WORKFLOWS.glob("pipeline*.yml"), WORKFLOWS / "checks.yml"]


def scripts(workflow):
    """The shell scripts of a workflow's steps."""
    found = re.findall(r"^( +)(?:- )?run: (\|\n(?:\1 .*\n|\n)+|.*\n)", workflow + "\n", re.M)
    return [text.removeprefix("|\n") for _, text in found]


class WorkflowIsolationTests(unittest.TestCase):
    def test_actions_of_others_are_pinned_to_a_commit(self):
        """A tag can be moved to other code, which would then run beside the App key."""
        for path in [*WORKFLOWS.glob("*.yml"), *ROOT.glob("*/action.yml")]:
            uses = re.findall(
                r"^ *(?:- )?uses: (?!\./|phuongnse/keel/)(.+)$",
                path.read_text(encoding="utf-8"),
                re.M,
            )
            for action in uses:
                with self.subTest(file=path.name, action=action):
                    self.assertRegex(action, r"@[0-9a-f]{40} # v\d+\.\d+\.\d+$")

    def test_no_checkout_leaves_its_token_on_disk(self):
        for path in SHARED:
            for step in re.split(r"\n +- ", path.read_text(encoding="utf-8")):
                if "actions/checkout@" in step:
                    self.assertIn("persist-credentials: false", step, path.name)

    def test_no_script_holds_text_that_someone_else_wrote(self):
        """GitHub pastes an expression into the script, so a comment or a branch name there would
        run as code. Such text goes through `env`."""
        safe = (
            r"inputs\.(issue|stage)\b.*|(steps|needs)\.route\.outputs\.(number|command|auto|comment_id)"
            r"|github\.(server_url|repository|run_id)|matrix\.group"
            r"|github\.event\.repository\.default_branch \|\| 'main'"
        )
        for path in SHARED:
            for script in scripts(path.read_text(encoding="utf-8")):
                for expression in re.findall(r"\$\{\{ *(.*?) *\}\}", script):
                    self.assertRegex(expression, rf"^({safe})$", path.name)

    def test_plan_and_review_can_only_read(self):
        for stage, reads in (("plan", True), ("review", True), ("implement", False)):
            spec = Spec(stage=stage, model="m", effort=None, schema={})
            argv = ClaudeCode().launch({"provider": "anthropic"}, spec, {}).argv
            with self.subTest(stage=stage):
                self.assertEqual("bypassPermissions" in argv, not reads)
                if reads:
                    self.assertEqual(argv[argv.index("--tools") + 1], "Read,Grep,Glob")

    def test_the_workflow_of_agent_and_review_is_read_only_and_hold_no_app_key(self):
        text = (WORKFLOWS / "pipeline-agent.yml").read_text(encoding="utf-8")
        self.assertNotIn(": write", text)
        self.assertNotIn("APP_PRIVATE_KEY", text)
        self.assertNotIn("APP_ID", text)
        self.assertNotRegex(text, r"secrets\[|toJSON\(secrets")
        # Only numbered secret slots may be referenced.
        refs = set(re.findall(r"secrets\.(\w+)", text))
        self.assertTrue(all(re.match(r"^AGENT_SECRET_[1-8]$", r) for r in refs))
        called = re.findall(
            r"uses: \./(\S+)", (WORKFLOWS / "pipeline.yml").read_text(encoding="utf-8")
        )
        self.assertEqual(
            set(called) - {".keel-tool/cache"}, {".github/workflows/pipeline-agent.yml"}
        )

    def test_pipeline_write_jobs_do_not_checkout_caller_repo_or_hold_agent_secrets(self):
        text = (WORKFLOWS / "pipeline.yml").read_text(encoding="utf-8")
        # Split top-level jobs
        jobs_section = text.split("\njobs:\n", 1)[1]
        jobs = re.split(r"\n  (?=[a-z_]+:\n)", "\n" + jobs_section)
        job_map = {}
        for chunk in jobs:
            chunk = chunk.lstrip("\n")
            m = re.match(r"^([a-z_]+):\n", chunk)
            if m:
                job_map[m.group(1)] = chunk

        for name in ("route", "publish", "report", "maintain"):
            body = job_map[name]
            with self.subTest(job=name):
                self.assertNotIn("AGENT_SECRET_", body)
                self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", body)
                for co in body.split("actions/checkout@")[1:]:
                    # Only `publish` needs the caller's files, for git apply, commit and push.
                    # The others read `.keel/config.json`.
                    if name != "publish" and "repository: ${{ inputs.keel_repository }}" not in co:
                        self.assertIn("sparse-checkout: .keel", co)

                # Keel's own commands only: anything else could run what an agent wrote.
                script = "".join(scripts(body))
                script = re.sub(r"\$\{\{.*?\}\}", "", script)  # GitHub fills these in
                commands = [c.strip() for c in script.replace("\\\n", " ").splitlines()]
                self.assertTrue(commands)
                for command in filter(None, commands):
                    self.assertRegex(
                        command,
                        r"^python3 \.keel-tool/cli/keel (route|start|publish|report|sweep)\b",
                    )
                    self.assertNotRegex(command, r"[;&|`]|\$\(")

        verify_body = job_map["verify"]
        self.assertNotIn(": write", verify_body)
        self.assertNotIn("APP_PRIVATE_KEY", verify_body)
        self.assertNotIn("secrets.", verify_body)

    def test_secrets_are_read_only_by_their_declared_names(self):
        declared = r"secrets\[fromJSON\(needs\.route\.outputs\.(agent|review)_env_names\)\[\d\]\]"
        for path in WORKFLOWS.glob("*.yml"):
            text = re.sub(declared, "", path.read_text(encoding="utf-8"))
            self.assertNotRegex(text, r"secrets\[|toJSON\(\s*secrets", path.name)

    def test_the_pipeline_saves_no_cache(self):
        for path in WORKFLOWS.glob("pipeline*.yml"):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"save: |uses: actions/cache@", path.name)

    def test_reserved_secret_names_rejected(self):
        for bad in ("GITHUB_TOKEN", "GITHUB_FOO", "KEEL_APP_ID", "KEEL_SECRET"):
            self.assertTrue(reserved(bad), bad)
        self.assertFalse(reserved("CLAUDE_CODE_OAUTH_TOKEN"))
        self.assertFalse(reserved("ANTHROPIC_API_KEY"))


class NewMechanismTests(unittest.TestCase):
    def test_a_new_mechanism_waits_for_a_person_even_under_autopilot(self):
        def plan(*actions):
            found = [{"problem": a, "today": "", "action": a, "how": ""} for a in actions]
            event = {"type": "plan_done", "plan": {"mechanisms": found}, "autopilot": True}
            return decide({**new_state(1), "state": "planning"}, event, default_config())

        self.assertEqual(plan("improve", "replace")["state"]["state"], "working")
        stopped = plan("improve", "new")
        self.assertEqual(stopped["state"]["state"], "needs_person")
        self.assertEqual([a["kind"] for a in stopped["actions"]], ["notify"])
        agreed = {"type": "command", "command": "go"}
        found = decide(stopped["state"], agreed, default_config())
        self.assertEqual(found["state"]["state"], "working")
        self.assertEqual(found["state"]["plan"], stopped["state"]["plan"])

    def test_only_what_comes_with_a_solution_needs_no_yes(self):
        kinds = OUTPUT_SCHEMAS["plan"]["properties"]["mechanisms"]["items"]["properties"]["kind"]
        free = {k for k in kinds["enum"] if not needs_consent({"action": "new", "kind": k})}
        self.assertEqual(free, {"test", "document", "setting"})
        self.assertTrue(needs_consent({"action": "new"}))  # in doubt Keel asks


class CommandTests(unittest.TestCase):
    def test_only_a_person_who_can_write_commands_keel(self):
        cases = {("User", True): True, ("User", False): False, ("Bot", True): False}
        for (kind, writes), allowed in cases.items():
            gh = mock.Mock()
            gh.can_write.return_value = writes
            comment = {"body": "/keel go", "user": {"login": "a", "type": kind}}
            with (
                self.subTest(kind=kind, writes=writes),
                mock.patch("keel.cli._gh", lambda gh=gh: gh),
            ):
                self.assertEqual(_may_command({"comment": comment}), allowed)


class AgentOutputTests(unittest.TestCase):
    PLAN = {
        "status": "ready",
        "summary": "Do X",
        "changes": [],
        "assumptions": [],
        "questions": [],
        "mechanisms": [
            {"problem": "p", "today": "a.py", "action": "improve", "kind": "logic", "how": "h"}
        ],
        "implementation_notes": [],
        "protected": [],
        "profile": "",
        "parts": [],
    }

    def _run(self, output):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            program = fake_claude(root, output)
            return run_stage("plan", default_config(), {}, root, root / "out", program=program)

    def test_output_is_validated_and_redacted_before_anything_uses_it(self):
        self.assertIn("schema", self._run({**self.PLAN, "extra": 1})["error"])
        found = self._run({**self.PLAN, "summary": "key sk-ant-abcdef123456"})
        self.assertEqual(found["result"]["summary"], "key ***")


class RedactionTests(unittest.TestCase):
    def test_redacts_known_env_secrets_and_token_shapes(self):
        red = Redactor({"CLAUDE_CODE_OAUTH_TOKEN": "supersecretvalue123", "PATH": "/usr/bin"})
        self.assertNotIn("supersecretvalue123", red("leaked supersecretvalue123 here"))
        self.assertNotIn("sk-ant-abcdef123456", red("key=sk-ant-abcdef123456"))
        self.assertNotIn("ghp_1234567890abcdefghij", red("token ghp_1234567890abcdefghij"))
        self.assertNotIn("Bearer mytoken12345", red("Authorization: Bearer mytoken12345"))
        self.assertEqual(red.data({"msg": "sk-ant-abcdef123456"})["msg"], "***")


class ProtectedPathTests(unittest.TestCase):
    PATTERNS = [".github/**", ".keel/**"]
    FILES = {
        ".github/workflows/ci.yml": b"name: CI\non: push\n",
        ".github/logo.png": b"\x89PNG\x00\x01",
        "evil.yml": b"name: Evil\non: push\n",
        "src/app.py": b"print(1)\n",
    }

    def _publish(self, edit):
        """Commit FILES, turn what `edit` does into a patch, and apply it as `publish` does."""
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as out:
            repo = Path(tmp)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "config", "user.email", "test@example.com")
            git(repo, "config", "user.name", "Test")
            git(repo, "config", "core.autocrlf", "false")
            for name, data in self.FILES.items():
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_bytes(data)
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "init")
            git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            edit(repo)
            patch = Path(out) / "patch.diff"
            save_patch(repo, patch)
            git(repo, "reset", "-q", "--hard")
            res = apply_and_commit(patch, repo, "work", "main", "change", self.PATTERNS)
            if not res["applied"]:
                self.assertEqual(git(repo, "status", "--porcelain"), "")
                self.assertEqual(git(repo, "diff", "origin/main", "HEAD"), "")
            return res

    def test_no_kind_of_change_slips_past_protected_paths(self):
        ci = ".github/workflows/ci.yml"
        cases = {
            "edit": (lambda r: (r / ci).write_bytes(b"name: Evil\n"), [ci]),
            "rename in": (
                lambda r: (r / "evil.yml").rename(r / ".github/workflows/evil.yml"),
                [".github/workflows/evil.yml"],
            ),
            "rename out": (lambda r: (r / ci).rename(r / "ci.yml"), [ci]),
            "delete": (lambda r: (r / ci).unlink(), [ci]),
            "mode": (lambda r: git(r, "update-index", "--chmod=+x", ci), [ci]),
            "binary": (
                lambda r: (r / ".github/logo.png").write_bytes(b"\x89PNG\x00\x02"),
                [".github/logo.png"],
            ),
            "quoted name": (
                lambda r: (r / ".github/workflows/\u1eed.yml").write_bytes(b"name: Evil\n"),
                [".github/workflows/\u1eed.yml"],
            ),
        }
        for name, (edit, expected) in cases.items():
            if name == "mode" and os.name != "nt":
                edit = lambda r: (r / ci).chmod(0o755)  # noqa: E731
            with self.subTest(change=name):
                res = self._publish(edit)
                self.assertFalse(res["applied"])
                self.assertEqual(res["protected"], expected)

    def test_other_changes_still_apply(self):
        res = self._publish(lambda r: (r / "src/app.py").rename(r / "src/main.py"))
        self.assertTrue(res["applied"], res)
        self.assertEqual(res["files"], ["src/app.py", "src/main.py"])

    def test_line_break_in_a_name_does_not_hide_it(self):
        name = ".github/workflows/a\nb.yml"
        self.assertEqual(find_protected([name], self.PATTERNS), [name])


class MarkerTrustTests(unittest.TestCase):
    def test_actions_bot_and_humans_cannot_author_state_records(self):
        self.assertFalse(by_bot({"user": {"login": "github-actions[bot]", "type": "Bot"}}))
        self.assertFalse(by_bot({"user": {"login": "octocat", "type": "User"}}))
        self.assertTrue(by_bot({"user": {"login": "keel-agent[bot]", "type": "Bot"}}))

    def test_checkbox_toggle_keeps_comment_trusted_but_text_edit_revokes_it(self):
        base = "Plan\n- [ ] step one\n- [ ] step two"
        ticked = "Plan\n- [x] step one\n- [ ] step two"
        self.assertEqual(
            record_editors([("keel-agent[bot]", base), ("alice", ticked)]),
            ["keel-agent[bot]"],
        )
        tampered = "Plan\n- [x] step one\n- [ ] evil"
        editors = record_editors([("keel-agent[bot]", base), ("alice", tampered)])
        self.assertIn("alice", editors)
        comment = {
            "user": {"login": "keel-agent[bot]", "type": "Bot"},
            "editors": editors,
        }
        self.assertEqual(changed_by(comment), ["alice"])
        self.assertFalse(bot_record(comment, expected_login="keel-agent[bot]"))

    def test_inert_markers_neutralizes_marker_opening(self):
        self.assertNotIn("<!-- keel:", inert_markers("evil <!-- keel:state abc -->"))
        nested = inert_markers({"a": ["<!-- keel:foo -->"]})
        self.assertNotIn("<!-- keel:", nested["a"][0])

    def test_comment_close_escapes_both_html_comment_endings(self):
        from keel.textutil import single_line

        self.assertNotIn("-->", single_line("a --> b"))
        self.assertNotIn("--!>", single_line("a --!> b"))
