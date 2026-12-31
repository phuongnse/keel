"""Tests for `init` and `doctor`, CLI routing, globs, schema, and the run log."""

from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from keel import RUNNERS, __version__
from keel.agent import format_summary, print_event, run_stage
from keel.checks import run_command, this_system
from keel.cli import main
from keel.config import CONFIG_PATH, default_config
from keel.doctor import USED_ACTIONS, doctor
from keel.github import GitHub, GitHubError
from keel.globs import GlobError, compile_glob, unaffected
from keel.redact import Redactor
from keel.runner import STATUSES, gate_problem, parse_command, route_event
from keel.runtimes.base import Event, Spec
from keel.runtimes.claude_code import ClaudeCode, ClaudeReader
from keel.scaffold import WORKFLOW_PATH, init_repo
from keel.shell import run_program
from keel.state import ROOM
from keel.textutil import clip_middle
from tests.fakes import fake_claude

TOKENS = ("input", "cached", "output")
ROOT = Path(__file__).resolve().parent.parent
REPO = "/repos/o/r"
SECRETS = ["KEEL_APP_ID", "KEEL_APP_PRIVATE_KEY", "CLAUDE_CODE_OAUTH_TOKEN"]
RULESET_LINK = "https://github.com/o/r/rules/1"


def said(block, role="assistant"):
    """A message of Claude Code's stream with one block."""
    return {"type": role, "message": {"model": "m", "content": [block]}}


# Claude Code does not accept a result, and says why.
REJECTED = [
    said({"type": "tool_use", "id": "1", "name": "StructuredOutput", "input": {}}),
    said(
        {
            "type": "tool_result",
            "tool_use_id": "1",
            "is_error": True,
            "content": "result.testing is missing",
        },
        "user",
    ),
]


def stopped(subtype):
    """The event with which Claude Code ends a failed run."""
    return {"type": "result", "subtype": subtype, "is_error": True}


def finished(output):
    """The events of a run that ends with `output` and uses one token of each kind."""
    usage = {"inputTokens": 0, "cacheReadInputTokens": 1, "outputTokens": 1}
    return [
        {
            "type": "result",
            "subtype": "success",
            "structured_output": output,
            "modelUsage": {"m": usage},
        }
    ]


def read(events, stderr=""):
    """How Keel reads a run of Claude Code that exits with 1 after `events`."""
    reader = ClaudeReader()
    for event in events:
        reader.events(event)
    return reader.outcome(1, stderr)


def named(*names):
    """GitHub's answer that lists secrets."""
    return {"total_count": len(names), "secrets": [{"name": name} for name in names]}


def rule(kind, ruleset=1, **parameters):
    return {"type": kind, "ruleset_id": ruleset, "parameters": parameters}


def statuses(*checks, ruleset=1):
    """The rule that requires these (name, App id) checks."""
    required = [{"context": name, "integration_id": app} for name, app in checks]
    return rule("required_status_checks", ruleset, required_status_checks=required)


def all_rules(app=7):
    return [
        rule("pull_request"),
        statuses(*[(name, app) for name in STATUSES]),
        rule("non_fast_forward"),
        rule("deletion"),
    ]


def ruleset(*actors):
    links = {"html": {"href": RULESET_LINK}}
    return {"name": "Keel", "bypass_actors": list(actors), "_links": links}


ADMIN = {"actor_type": "RepositoryRole", "actor_id": 5, "bypass_mode": "pull_request"}


def github(repo=None, **answers):
    """What GitHub answers for a repository that is set up as it must be, with `repo` added to the
    repository itself. A None removes a setting, and an error is raised."""
    settings = {
        "default_branch": "main",
        "owner": {"type": "User"},
        "allow_auto_merge": True,
        "allow_squash_merge": True,
        "delete_branch_on_merge": True,
        **(repo or {}),
    }
    found = {
        REPO: {key: value for key, value in settings.items() if value is not None},
        f"{REPO}/actions/secrets": named(*SECRETS),
        f"{REPO}/actions/permissions": {"enabled": True, "allowed_actions": "all"},
        "/apps/keel-engine": {"id": 7},
        f"{REPO}/rules/branches/main": all_rules(),
        f"{REPO}/rulesets/1": ruleset(ADMIN),
    }
    paths = {
        "repo": REPO,
        "secrets": f"{REPO}/actions/secrets",
        "shared": f"{REPO}/actions/organization-secrets",
        "actions": f"{REPO}/actions/permissions",
        "app": "/apps/keel-engine",
        "bot": "/users/keel-engine%5Bbot%5D",
        "rules": f"{REPO}/rules/branches/main",
        "ruleset": f"{REPO}/rulesets/1",
        "labels": f"{REPO}/labels",
    }
    return found | {paths[name]: answer for name, answer in answers.items()}


class AnsweringGitHub(GitHub):
    """The client, with GitHub's answers given by path."""

    def __init__(self, answers):
        super().__init__("o/r", "token", "https://api.github.com")
        self.answers, self.methods = answers, set()

    def request(self, method, path, body=None, params=None, waits=None, text=False):
        self.methods.add(method)
        found = self.answers.get(path, GitHubError(404, '{\n  "message": "Not Found"\n}'))
        if isinstance(found, Exception):
            raise found
        page = (params or {}).get("page", 1)
        return found if page == 1 else []


def ruleset_of(line):
    """The ruleset that a command in this line of `keel doctor` creates."""
    command = line.split("`echo '", 1)[1]
    body, rest = command.split("'", 1)
    assert rest.startswith(" | gh api repos/o/r/rulesets --input -`"), line
    return json.loads(body)


class RuntimeAndCliTests(unittest.TestCase):
    def run_doctor(
        self, answers=None, auto=True, change=None, ref=None, programs=("git", "bash", "claude")
    ):
        """The exit code and the lines of `keel doctor` where GitHub gives these answers. `change`
        goes into the settings, `ref` is the Keel that the workflow names, and `programs` are
        those that this machine has."""
        gh = AnsweringGitHub(github() if answers is None else answers)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repo(root, ref=ref)
            cfg = {
                "version": 1,
                "checks": [{"name": "test", "run": "true"}],
                "hosts": {"github": {"app": "keel-engine"}},
                "accept": {"auto": auto},
                **(change or {}),
            }
            (root / CONFIG_PATH).write_text(json.dumps(cfg), encoding="utf-8")
            with (
                mock.patch("keel.cli._local_gh", return_value=gh),
                mock.patch("keel.cli.Path.cwd", return_value=root),
                mock.patch(
                    "keel.doctor.shutil.which",
                    side_effect=lambda name, path=None: name if name in programs else None,
                ),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                code = main(["doctor"])
        self.assertLessEqual(gh.methods, {"GET"})
        lines = out.getvalue().splitlines()
        for line in lines:
            self.assertRegex(line, r"^\[(OK|FAIL|RECOMMENDED|CHECK)\] ")
        return code, lines

    def one(self, lines, text):
        """The only line that holds `text`."""
        found = [line for line in lines if text in line]
        self.assertEqual(len(found), 1, (text, lines))
        return found[0]

    def assert_finding(self, lines, level, *texts):
        line = self.one(lines, texts[0])
        self.assertTrue(line.startswith(f"[{level}] "), line)
        for text in texts[1:]:
            self.assertIn(text, line)
        return line

    def test_init_writes_the_version_that_the_workflow_runs(self):
        for ref, version in (("v9.8.7", "9.8.7"), ("v9.8.7-rc.1", "9.8.7-rc.1"), ("main", None)):
            with self.subTest(ref=ref), tempfile.TemporaryDirectory() as tmp:
                init_repo(Path(tmp), ref=ref)
                text = (Path(tmp) / CONFIG_PATH).read_text(encoding="utf-8")
                self.assertEqual(json.loads(text).get("keel"), version)

    def test_init_and_doctor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def connect():
                return AnsweringGitHub(github())

            self.assertIn("run `keel init`", doctor(root, connect)[0][1])
            written = init_repo(root)
            self.assertEqual(written, [".keel/config.json", ".github/workflows/keel.yml"])
            texts = [text for level, text in doctor(root, connect) if level == "FAIL"]
            self.assertEqual(len(texts), 2, texts)
            self.assertIn("no checks configured", texts[0])
            self.assertIn("hosts.github.app is not set", texts[1])

    def test_doctor_compares_the_version_of_the_project(self):
        lines = self.run_doctor(change={"keel": "0.0.1"})[1]
        self.assert_finding(lines, "RECOMMENDED", "`keel` in .keel/config.json", "0.0.1")

    def test_doctor_names_what_this_machine_lacks(self):
        tools = [
            {"name": "git", "install": "-"},
            {"name": "no-such-tool", "systems": [*RUNNERS], "install": "get it from the shop"},
            {"name": "for-others", "systems": [*(set(RUNNERS) - {this_system()})], "install": "-"},
            {"name": "python-venv", "run": "exit 1", "install": "apt install python3-venv"},
        ]
        code, lines = self.run_doctor(change={"tools": tools})
        self.assertEqual(code, 1)
        self.assert_finding(lines, "OK", "this machine has git")
        self.assert_finding(lines, "FAIL", "do not find no-such-tool", "get it from the shop")
        self.assert_finding(lines, "FAIL", "do not find python-venv", "apt install python3-venv")
        self.assertNotIn("for-others", "\n".join(lines))
        code, lines = self.run_doctor(programs=("git", "bash"))
        self.assertEqual(code, 0, "only `keel local` needs it")
        self.assert_finding(lines, "RECOMMENDED", "`keel local` needs `claude`")
        if os.name != "nt":  # there, Keel takes the bash that comes with git
            code, lines = self.run_doctor(programs=("git", "claude"))
            self.assertEqual(code, 1)
            self.assert_finding(lines, "FAIL", "cannot run the checks", "bash is missing")

    def test_the_doctor_asks_nothing_of_github_where_keel_does_not_run_there(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, connect = Path(tmp), mock.Mock(side_effect=GitHubError(404, "none"))
            settings = {"version": 1, "checks": [{"name": "test", "run": "true"}]}

            def failed(**accept):
                text = json.dumps({**settings, "accept": accept})
                (root / CONFIG_PATH).write_text(text, encoding="utf-8")
                return [text for level, text in doctor(root, connect) if level == "FAIL"]

            (root / CONFIG_PATH).parent.mkdir()
            here = failed()
            self.assertFalse(any("GitHub" in text or WORKFLOW_PATH in text for text in here), here)
            connect.assert_not_called()
            # Without its workflow, a project that relies on GitHub has no gate at all.
            self.assertIn(f"{WORKFLOW_PATH} is missing", " ".join(failed(gate="github")))
            connect.assert_called_once()
            # Nor does a setting that was left out hide what a workflow needs.
            (root / WORKFLOW_PATH).parent.mkdir(parents=True)
            (root / WORKFLOW_PATH).write_text("on: push\n", encoding="utf-8")
            self.assertIn("GitHub could not be asked", " ".join(failed()))

    def test_the_doctor_names_labels_that_only_the_settings_know(self):
        def lines(there, **settings):
            hosts = {"github": {"app": "keel-engine", **settings}}
            return self.run_doctor(github(labels=there), change={"hosts": hosts})

        hold = {"on hold": {"hold": True}}
        priority = ["urgent", "keel:ci"]
        code, found = lines([{"name": "bug"}], labels=hold, priority=priority)
        self.assertEqual(code, 1)
        self.assert_finding(
            found, "FAIL", "the label on hold", "gh label create 'on hold' -R o/r --description"
        )
        self.assert_finding(found, "RECOMMENDED", "the label urgent", "gh label create urgent")
        self.assertNotIn("keel:ci", "\n".join(found), "Keel gives that one itself")
        # Keel compares the names letter by letter, and GitHub does not.
        code, found = lines([{"name": "On hold"}, {"name": "urgent"}], labels=hold)
        self.assertEqual(code, 1)
        self.assert_finding(found, "FAIL", "the label on hold is On hold on GitHub")
        code, found = lines(
            [{"name": "on hold"}, {"name": "urgent"}], labels=hold, priority=priority
        )
        self.assertEqual(code, 0)
        self.assert_finding(found, "OK", "the repository has the labels on hold, urgent")
        # Without any in the settings there is nothing to ask.
        self.assertNotIn("label", "\n".join(lines(GitHubError(403, "no"))[1]))
        self.assertEqual(lines(GitHubError(403, "no"), labels=hold)[0], 1)

    def test_a_broken_settings_file_is_named_in_one_sentence(self):
        broken = (b'{"version": 1,}', b"\xff", b'{"version": 1, "no": 1}')
        commands = ((["local", "status"], 2, "error: "), (["doctor"], 1, "[FAIL] "))
        for text, (command, code, start) in itertools.product(broken, commands):
            with self.subTest(text=text, command=command), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                subprocess.run(["git", "init", "-q", tmp], check=True)
                (root / CONFIG_PATH).parent.mkdir()
                (root / CONFIG_PATH).write_bytes(text)
                with (
                    mock.patch("keel.cli.Path.cwd", return_value=root),
                    contextlib.redirect_stdout(io.StringIO()) as out,
                    contextlib.redirect_stderr(out),
                ):
                    self.assertEqual(main(command), code)
                said = out.getvalue()
                self.assertTrue(said.startswith(f"{start}{CONFIG_PATH}: "), said)
                self.assertEqual(len(said.splitlines()), 1, said)

    def test_the_doctor_says_where_the_skills_are(self):
        found = str(ROOT / "skills")
        self.assert_finding(self.run_doctor()[1], "CHECK", "skills for working with Keel", found)
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch("keel.doctor.SKILLS", Path(tmp) / "skills"),
        ):
            code, lines = self.run_doctor()
        self.assertEqual(code, 0)
        self.assert_finding(lines, "RECOMMENDED", "no skills beside it", f"v{__version__}")

    def test_the_doctor_finds_a_tool_only_where_a_check_would(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / ".local" / "bin"
            folder.mkdir(parents=True)
            tool = folder / "only-in-home"
            tool.write_text("#!/bin/sh\n", encoding="utf-8")
            tool.chmod(0o755)
            with mock.patch("keel.agent.Path.home", return_value=Path(tmp)):
                change = {"tools": [{"name": "only-in-home", "install": "put it on PATH"}]}
                lines = self.run_doctor(change=change)[1]
        self.assert_finding(lines, "FAIL", "do not find only-in-home", "put it on PATH")

    def test_doctor_finds_nothing_to_put_right(self):
        for auto in (True, False):
            with self.subTest(auto=auto):
                code, lines = self.run_doctor(auto=auto)
                self.assertEqual(code, 0, lines)
                self.assertEqual([x for x in lines if not x.startswith(("[OK]", "[CHECK]"))], [])
                self.assert_finding(lines, "CHECK", "read access to Checks")

    def test_what_must_be_fixed_comes_with_its_command_and_accept_auto_decides_its_level(self):
        off = {"allow_auto_merge": False, "allow_squash_merge": False}
        answers = github(off, rules=[])
        for auto, level, expected in ((True, "FAIL", 1), (False, "RECOMMENDED", 0)):
            with self.subTest(auto=auto):
                code, lines = self.run_doctor(answers, auto=auto)
                self.assertEqual(code, expected, lines)
                command = "`gh repo edit o/r --enable-auto-merge`"
                self.assert_finding(lines, level, "Allow auto-merge", command)
                command = "`gh repo edit o/r --enable-squash-merge`"
                self.assert_finding(lines, level, "Allow squash merging", command)
                line = self.assert_finding(lines, level, "do not require a pull request")
                body = ruleset_of(line)
                kinds = [x["type"] for x in body["rules"]]
                self.assertEqual(
                    kinds,
                    ["pull_request", "required_status_checks", "non_fast_forward", "deletion"],
                )
                required = body["rules"][1]["parameters"]["required_status_checks"]
                self.assertEqual(
                    required, [{"context": name, "integration_id": 7} for name in STATUSES]
                )
                self.assertEqual(body["bypass_actors"], [ADMIN])
                self.assert_finding(
                    lines, "RECOMMENDED", "do not stop force pushes and deletion", "above"
                )

    def test_secrets_and_actions_must_be_there_with_or_without_accept_auto(self):
        answers = github(secrets=named("KEEL_APP_ID"), actions={"enabled": False})
        code, lines = self.run_doctor(answers, auto=False)
        self.assertEqual(code, 1)
        self.assert_finding(
            lines,
            "FAIL",
            "the secret KEEL_APP_PRIVATE_KEY is missing",
            "`gh secret set KEEL_APP_PRIVATE_KEY -R o/r < key.pem`",
        )
        self.assert_finding(
            lines,
            "FAIL",
            "the secret CLAUDE_CODE_OAUTH_TOKEN is missing",
            "`gh secret set CLAUDE_CODE_OAUTH_TOKEN -R o/r`",
        )
        command = "`gh api -X PUT repos/o/r/actions/permissions -F enabled=true`"
        self.assert_finding(lines, "FAIL", "Actions are off", command)

    def test_a_secret_that_the_organization_shares_counts(self):
        answers = github(
            {"owner": {"type": "Organization"}},
            secrets=named("KEEL_APP_ID"),
            shared=named("KEEL_APP_PRIVATE_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
        )
        code, lines = self.run_doctor(answers)
        self.assertEqual(code, 0, lines)
        self.one(lines, "has the secrets KEEL_APP_ID, KEEL_APP_PRIVATE_KEY, CLAUDE_CODE_OAUTH")

    def test_limited_actions_are_said_with_what_keel_uses(self):
        for found in ({"allowed_actions": "selected"}, {"sha_pinning_required": True}):
            with self.subTest(found=found):
                code, lines = self.run_doctor(github(actions={"enabled": True, **found}))
                self.assertEqual(code, 0, lines)
                line = self.assert_finding(lines, "RECOMMENDED", "Keel uses `phuongnse/keel/*`")
                self.assertIn("actions/create-github-app-token", line)
                self.assertNotIn("gh api", line)

    def test_doctor_names_every_action_that_keel_uses(self):
        files = (
            ".github/workflows/pipeline.yml",
            ".github/workflows/pipeline-agent.yml",
            ".github/workflows/checks.yml",
            "item/action.yml",
            "cache/action.yml",
        )
        used = set()
        for name in files:
            text = (ROOT / name).read_text(encoding="utf-8")
            used |= set(re.findall(r"^ *(?:- )?uses: (?!\./)([^@\s]+)@", text, re.M))
        self.assertEqual(set(USED_ACTIONS), used)

    def test_doctor_does_not_guess_what_it_cannot_read(self):
        denied = GitHubError(403, "Resource not accessible")
        repo = {"allow_auto_merge": None, "delete_branch_on_merge": None}
        answers = github(repo, secrets=denied, actions=denied, ruleset={"name": "Keel"})
        code, lines = self.run_doctor(answers)
        self.assertEqual(code, 1)
        for level, what in (
            ("FAIL", "whether the repository allows auto-merge"),
            ("FAIL", "whether the secrets KEEL_APP_ID"),
            ("FAIL", "whether Actions are on"),
            ("RECOMMENDED", "whether GitHub deletes a branch"),
            ("RECOMMENDED", "who may pass the ruleset `Keel`"),
        ):
            self.assert_finding(lines, level, f"this login cannot see {what}", "look at")
        self.assertNotIn("is off", "".join(lines))
        self.assertNotIn("is missing", "".join(lines))

        code, lines = self.run_doctor(github(rules=denied, app=denied))
        self.assertEqual(code, 1)
        self.assert_finding(lines, "FAIL", "cannot see the rules of `main`")
        self.assert_finding(lines, "FAIL", "finds no App `keel-engine`", "hosts.github.app")

        # GitHub hides a private App, but not its bot.
        hidden = GitHubError(404, "Not Found")
        code, lines = self.run_doctor(github(app=hidden, bot={"login": "keel-engine[bot]"}))
        self.assertEqual(code, 0, lines)
        self.assert_finding(lines, "CHECK", "the App `keel-engine` exists", "private")
        self.assert_finding(lines, "OK", "from the App with the ID 7")

        code, lines = self.run_doctor({**github(), REPO: GitHubError(404, "Not Found")})
        self.assertEqual(code, 1)
        self.assert_finding(lines, "FAIL", "GitHub could not be asked", "GitHub API 404")

    def test_without_the_app_the_ruleset_leaves_its_id_open(self):
        answers = github(app=GitHubError(404, "Not Found"), rules=[rule("pull_request")])
        _, lines = self.run_doctor(answers)
        line = self.assert_finding(lines, "FAIL", "do not require keel/checks and keel/review")
        self.assertIn('"integration_id":<App ID>', line)

    def test_the_ruleset_holds_only_what_is_missing(self):
        partly = [rule("pull_request"), statuses(("keel/checks", 7), ("keel/review", None))]
        code, lines = self.run_doctor(github(rules=partly))
        self.assertEqual(code, 1)
        line = self.assert_finding(lines, "FAIL", "do not require keel/review from Keel's App")
        body = ruleset_of(line)
        self.assertEqual(body["name"], "Keel: require keel/review")  # `Keel` is taken
        self.assertEqual(
            [x["type"] for x in body["rules"]],
            ["required_status_checks", "non_fast_forward", "deletion"],
        )
        required = body["rules"][0]["parameters"]["required_status_checks"]
        self.assertEqual(required, [{"context": "keel/review", "integration_id": 7}])

        code, lines = self.run_doctor(github(rules=all_rules()[:2]))
        self.assertEqual(code, 0, lines)
        body = ruleset_of(self.assert_finding(lines, "RECOMMENDED", "do not stop force pushes"))
        self.assertEqual([x["type"] for x in body["rules"]], ["non_fast_forward", "deletion"])
        self.assertEqual(body["name"], "Keel: stop force pushes and deletion")

    def test_a_status_from_another_app_is_changed_where_it_is_required(self):
        code, lines = self.run_doctor(github(rules=all_rules(app=8)))
        self.assertEqual(code, 1)
        self.assert_finding(lines, "FAIL", "from another source than Keel's App", RULESET_LINK)
        self.assertNotIn("gh api", "".join(lines))

    def test_a_ruleset_that_takes_any_source_undoes_none_that_names_keels_app(self):
        anyone = statuses(*[(name, None) for name in STATUSES], ruleset=1)
        for rules in ([*all_rules(), anyone], [anyone, *all_rules()]):
            with self.subTest(first=rules[0]["type"]):
                code, lines = self.run_doctor(github(rules=rules))
                self.assertEqual(code, 0, lines)
                self.assert_finding(lines, "OK", "require keel/checks and keel/review from Keel's")
                self.assertEqual(gate_problem(AnsweringGitHub(github(rules=rules)), "main"), "")

    def test_a_ruleset_must_allow_the_merge_method(self):
        rules = [rule("pull_request", allowed_merge_methods=["merge"]), *all_rules()[1:]]
        code, lines = self.run_doctor(github(rules=rules))
        self.assertEqual(code, 1)
        self.assert_finding(lines, "FAIL", "do not allow the squash method", RULESET_LINK)

    def test_who_may_pass_a_ruleset(self):
        always = {**ADMIN, "bypass_mode": "always"}
        organization = {"actor_type": "OrganizationAdmin", "bypass_mode": "pull_request"}
        cases = {
            "only through a pull request": ([organization], "OK"),
            "may pass the ruleset `Keel` without a pull request": ([ADMIN, always], "RECOMMENDED"),
            "no administrator may pass": ([], "RECOMMENDED"),
        }
        for text, (actors, level) in cases.items():
            with self.subTest(text=text):
                code, lines = self.run_doctor(github(ruleset=ruleset(*actors)))
                self.assertEqual(code, 0, lines)
                line = self.assert_finding(lines, level, text)
                self.assertNotIn("gh api", line)

    def test_what_is_only_recommended(self):
        code, lines = self.run_doctor(
            github({"delete_branch_on_merge": False}), change={"setup": ["true"]}, ref="v0.0.1"
        )
        self.assertEqual(code, 0, lines)
        command = "`gh repo edit o/r --delete-branch-on-merge`"
        self.assert_finding(lines, "RECOMMENDED", "Automatically delete head branches", command)
        self.assert_finding(lines, "RECOMMENDED", "`setup` and no `hosts.github.cache`")
        self.assert_finding(lines, "RECOMMENDED", f"{WORKFLOW_PATH} names v0.0.1")

        _, lines = self.run_doctor(ref="a" * 40)
        self.assert_finding(lines, "RECOMMENDED", "names a commit of Keel")

    def test_command_parser_and_routing_trust(self):
        self.assertEqual(parse_command("/keel plan keep it tiny"), ("plan", "keep it tiny"))
        self.assertEqual(parse_command("/keel go"), ("go", ""))
        self.assertIsNone(parse_command("just a comment"))

        event = {
            "action": "created",
            "issue": {"number": 5},
            "comment": {"body": "/keel go", "user": {"type": "User"}},
        }
        self.assertEqual(
            route_event("issue_comment", event, {}, has_write_access=False)["action"], "skip"
        )
        routed = route_event("issue_comment", event, {}, has_write_access=True)
        self.assertEqual(routed["action"], "run")
        self.assertEqual(routed["command"], "go")
        self.assertEqual(routed["number"], 5)

        pr_event = {
            "action": "created",
            "issue": {"number": 12, "pull_request": {}},
            "comment": {"body": "/keel fix add docstring", "user": {"type": "User"}},
        }
        pr_routed = route_event(
            "issue_comment", pr_event, {}, has_write_access=True, pr_head="keel/issue-5"
        )
        self.assertEqual(pr_routed["number"], 5)
        self.assertEqual(pr_routed["branch"], "keel/issue-5")
        self.assertEqual(pr_routed["pr"], 12)

    def test_globs(self):
        self.assertTrue(compile_glob(".github/**"))
        self.assertTrue(unaffected([".github/workflows/ci.yml"], [".github/**"]))
        self.assertFalse(unaffected(["keel/cli.py"], [".github/**"]))
        with self.assertRaises(GlobError):
            compile_glob("/absolute")

    def test_run_stage_uses_real_spec_and_claude_runtime_contract(self):
        from keel.config import default_config

        plan = {
            "status": "ready",
            "summary": "Add multiply",
            "changes": ["Add multiply"],
            "assumptions": [],
            "questions": [],
            "mechanisms": [
                {"problem": "p", "today": "a.py", "action": "improve", "kind": "logic", "how": "h"}
            ],
            "implementation_notes": ["Edit calc.py"],
            "protected": [],
            "profile": "",
            "parts": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "out"
            res = run_stage(
                "plan",
                default_config(),
                {"title": "Add multiply", "body": "Do it"},
                root,
                out_dir,
                program=fake_claude(root, plan),
            )
            self.assertNotIn("error", res)
            self.assertEqual(res["result"]["summary"], "Add multiply")
            self.assertTrue((out_dir / "result.json").is_file())

            # With profiles in the settings, a plan without the reason for its profile fails.
            cfg = default_config()
            cfg["profiles"] = {"small": {"when": "Any change."}}
            cfg["default_profile"] = "small"
            res = run_stage("plan", cfg, {}, root, out_dir, program=fake_claude(root, plan))
            self.assertIn("profile_reason", res["error"])

    def test_the_kind_of_a_failure_says_where_it_came_from(self):
        wrong = stopped("error_max_structured_output_retries")
        answered = [said({"type": "text", "text": "hi"})]
        limit = "You've hit your session limit · resets 4:40am (UTC)"
        waiting = {"command": "sleep 9", "run_in_background": True}
        background = said({"type": "tool_use", "id": "2", "name": "Bash", "input": waiting})
        overloaded = {
            "type": "assistant",
            "api_error_status": 529,
            "request_id": "r",
            "message": {"model": "<synthetic>", "content": []},
        }
        cases = {
            "wrong form": ([*answered, *REJECTED, wrong], "", "unusable"),
            "typed before guessed": ([*answered, wrong], "Connection error", "unusable"),
            "background": ([background, *finished(None)], "", "unusable"),
            "turns": ([*answered, stopped("error_max_turns")], "", "fatal"),
            "execution": ([*answered, stopped("error_during_execution")], "", "fatal"),
            "api": ([*answered, overloaded, stopped("error_during_execution")], "", "transient"),
            "crash": (answered, "", "fatal"),
            "no start": ([], "", "transient"),
        }
        for name, (events, stderr, kind) in cases.items():
            with self.subTest(case=name):
                outcome = read(events, stderr)
                self.assertEqual(outcome.kind, kind)
                self.assertIsNone(outcome.limit)
        self.assertIn("result.testing is missing", read([*REJECTED, wrong]).error)
        self.assertIsNotNone(read([*answered, wrong], limit).limit)

    def run_attempts(self, stage, *attempts, room=None):
        """Run `stage` with an agent that plays `attempts`, one per run: the lines it prints and
        its stderr, or None for a run that takes too long. Returns the payload, the prompt and
        time limit of each run, and the run log."""
        runs, waiting = [], list(attempts)

        def play(argv, cwd, env, timeout, text="", on_line=lambda line: None):
            runs.append((text, timeout))
            attempt = waiting.pop(0)
            time.sleep(0.05)  # so that the next run has less time left, on Windows too
            if attempt is None:
                raise subprocess.TimeoutExpired(argv, timeout)
            events, stderr = attempt
            for event in events:
                on_line(json.dumps(event))
            return subprocess.CompletedProcess(argv, 0, "", stderr)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", tmp], check=True)
            identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
            commit = ["commit", "-q", "--allow-empty", "-m", "init"]
            subprocess.run(["git", "-C", tmp, *identity, *commit], check=True)
            with (
                mock.patch("keel.agent.run_program", play),
                contextlib.redirect_stdout(io.StringIO()) as log,
            ):
                payload = run_stage(stage, default_config(), {}, root, root / "out", room=room)
        return payload, runs, log.getvalue()

    def test_an_unusable_result_gets_exactly_one_more_run(self):
        review = {"verdict": "approve", "summary": "s", "findings": [], "mechanisms": []}
        review["mechanisms"] = [{"problem": "p", "solved_by": "a.py"}]
        good = (finished(review), "")
        wrong_form = (finished({"verdict": "maybe"}), "")
        nothing = (finished(None), "")
        usage = finished(None)[0]["modelUsage"]
        stop = {**stopped("error_max_structured_output_retries"), "modelUsage": usage}
        gave_up = ([*REJECTED, stop], "")
        cases = {
            "wrong form": (wrong_form, "failed schema validation"),
            "nothing": (nothing, "returned no structured output"),
            "the runtime gave up": (gave_up, "result.testing is missing"),
        }
        for name, (first, reason) in cases.items():
            with self.subTest(case=name):
                payload, runs, log = self.run_attempts("review", first, good)
                self.assertNotIn("error", payload)
                self.assertEqual(payload["result"], review)
                self.assertEqual(len(runs), 2)
                self.assertNotIn(reason, runs[0][0])
                self.assertIn(reason, runs[1][0])
                self.assertIn(reason, log)
                self.assertNotIn("still in this checkout", runs[1][0])  # a review changes none
                self.assertLess(runs[1][1], runs[0][1])
                self.assertEqual(payload["used"]["tokens"], dict.fromkeys(TOKENS, 2))

        with self.subTest(case="unusable twice"):
            payload, runs, _ = self.run_attempts("review", wrong_form, nothing)
            self.assertEqual((len(runs), payload["errorKind"]), (2, "unusable"))
            self.assertIn("no structured output", payload["error"])

    def test_a_result_that_cannot_be_kept_gets_one_more_run(self):
        def plan(length):
            mechanism = {"problem": "p", "today": "a.py", "action": "improve", "kind": "logic"}
            return {
                "status": "ready",
                "summary": "s",
                "changes": [],
                "assumptions": [],
                "questions": [],
                "mechanisms": [{**mechanism, "how": "h"}],
                "implementation_notes": [],
                "protected": [],
                "profile": "",
                "parts": [{"title": "t", "body": "x" * length, "needs": []}],
            }

        def review(length):
            finding = {"severity": "blocking", "title": "t", "location": "a", "body": "x" * length}
            return {
                "verdict": "request_changes",
                "summary": "s",
                "findings": [finding],
                "mechanisms": [{"problem": "p", "solved_by": "a.py"}],
            }

        cases = {
            "plan": (plan, 30_000, "whole result", "at most 28,000 fit"),
            "review": (review, 10_000, "`findings`", "at most 9,000 fit"),
        }
        for stage, (result, length, what, told) in cases.items():
            long, short = (finished(result(length)), ""), (finished(result(10)), "")
            with self.subTest(stage=stage):
                payload, runs, _ = self.run_attempts(stage, long, short, room=ROOM)
                self.assertEqual((len(runs), payload["result"]), (2, result(10)))
                self.assertIn(f"Your {what} must fit in", runs[0][0])
                self.assertNotIn(told, runs[0][0])
                self.assertIn(f"Keel cannot keep the {what} at this length", runs[1][0])
                self.assertIn(told, runs[1][0])
                payload, runs, _ = self.run_attempts(stage, long, long, room=ROOM)
                self.assertEqual((len(runs), payload["errorKind"]), (2, "unusable"))
                self.assertIn(told, payload["error"])
                # A host without such a limit takes the result as it is, and names none.
                payload, runs, _ = self.run_attempts(stage, long)
                self.assertEqual((len(runs), payload["result"]), (1, result(length)))
                self.assertNotIn("must fit in", runs[0][0])

    def test_a_text_too_long_for_the_model_is_named_and_not_waited_for(self):
        synthetic = {
            "type": "assistant",
            "api_error_status": 400,
            "message": {
                "model": "<synthetic>",
                "content": [{"type": "text", "text": "Prompt is too long"}],
            },
        }
        cases = {
            "its own message": ([synthetic, stopped("success")], ""),
            "a limit reached": ([{**stopped("success"), "result": "Context limit reached"}], ""),
            "no result": ([], "Error: prompt is too long"),
        }
        for name, (events, stderr) in cases.items():
            with self.subTest(case=name):
                outcome = read(events, stderr)
                self.assertEqual((outcome.kind, outcome.limit), ("fatal", None))
                self.assertIn("too long for its model", outcome.error)
        # What the model itself writes about a limit says nothing of one.
        answered = said({"type": "text", "text": "The context limit is what I fix."})
        other = read([answered, stopped("error_max_turns")])
        self.assertNotIn("too long for its model", other.error)

    def test_the_second_run_follows_the_rule_of_its_own_failure(self):
        nothing = (finished(None), "")
        limit = "You've hit your session limit · resets 4:40am (UTC)"
        outside = {
            "usage_limit": ([], limit),
            "transient": ([], "Connection error"),
            "fatal": None,  # a time-out
        }
        for kind, second in outside.items():
            with self.subTest(second=kind):
                payload, runs, _ = self.run_attempts("implement", nothing, second)
                self.assertEqual((len(runs), payload["errorKind"]), (2, kind))
                self.assertIn("still in this checkout", runs[1][0])
                # The run that reported its tokens still counts.
                self.assertEqual(payload["used"]["tokens"], dict.fromkeys(TOKENS, 1))
            with self.subTest(first=kind):
                payload, runs, _ = self.run_attempts("implement", second)
                self.assertEqual((len(runs), payload["errorKind"]), (1, kind))

    def test_the_models_are_those_that_did_the_agent_s_own_work(self):
        def by(model, **fields):
            return {"type": "assistant", "message": {"model": model, "content": []}, **fields}

        review = {"verdict": "approve", "summary": "s", "findings": []}
        review["mechanisms"] = [{"problem": "p", "solved_by": "a.py"}]
        # `modelUsage` counts the helpers too, so its names are not taken.
        usage = {"helper": {"outputTokens": 1}}
        end = {**finished(review)[0], "modelUsage": usage}
        events = [
            by("first-1"),
            by("helper", parent_tool_use_id="t"),
            by("<synthetic>"),
            by("vendor/second:2"),
            by("first-1", parent_tool_use_id=None),
            end,
        ]
        payload, _, _ = self.run_attempts("review", (events, ""))
        self.assertEqual(payload["used"]["models"], ["first-1", "vendor/second:2"])

        # A run that names none, or takes too long, leaves the name from the settings.
        for attempt in (([end], ""), None):
            payload, _, _ = self.run_attempts("review", attempt)
            self.assertEqual(payload["used"]["models"], [default_config()["model"]])

        # Both runs worked.
        unusable = ([by("a"), *finished(None)], "")
        payload, _, _ = self.run_attempts("review", unusable, ([by("b"), end], ""))
        self.assertEqual(payload["used"]["models"], ["a", "b"])

    def test_a_line_is_handed_over_while_the_program_still_runs(self):
        code = (
            "import pathlib, sys, time\n"
            "print(len(sys.stdin.read()), flush=True)\n"
            "while not pathlib.Path('seen').exists(): time.sleep(0.01)\n"
            "print('end')"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            argv, env = [sys.executable, "-c", code], dict(os.environ)
            # More than a pipe holds, so that writing it must not hold up the reading.
            done = run_program(
                argv, root, env, 30, "x" * 300_000, lambda line: (root / "seen").touch()
            )
        self.assertEqual((done.returncode, done.stdout), (0, "300000\nend\n"))

    def test_a_program_that_takes_too_long_is_stopped_and_its_lines_stay(self):
        # One that closes its output and goes on is waited for in another place.
        for close in ("", "os.close(1); "):
            with self.subTest(close=close):
                lines = []
                code = f"import os, time; print('hi', flush=True); {close}time.sleep(60)"
                argv, env = [sys.executable, "-c", code], dict(os.environ)
                started = time.monotonic()
                with self.assertRaises(subprocess.TimeoutExpired) as caught:
                    run_program(argv, Path.cwd(), env, 2, on_line=lines.append)
                self.assertEqual((lines, caught.exception.output), (["hi\n"], "hi\n"))
                self.assertLess(time.monotonic() - started, 30)

    def test_a_check_that_takes_too_long_keeps_what_it_said(self):
        found = run_command("echo FAIL: early; sleep 60", Path.cwd(), 0.1)
        self.assertEqual(found["exit_code"], 124)
        self.assertRegex(found["output"], r"\AFAIL: early\nTimed out after ")

    def test_a_cut_in_the_middle_keeps_both_ends_also_when_cut_again(self):
        text = "start" + "x" * 1000 + "end"
        self.assertEqual(clip_middle(text, len(text)), text)
        once = clip_middle(text, 200)
        for cut, limit in ((once, 200), (clip_middle(once, 100), 100)):
            self.assertEqual(len(cut), limit)
            self.assertTrue(cut.startswith("start") and cut.endswith("end"))
            self.assertEqual(cut.count("(truncated)"), 1)

    def test_a_program_that_prints_faster_than_keel_reads_is_stopped_in_time(self):
        code = "import time\nfor _ in range(5000): print('x')\ntime.sleep(60)"
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            run_program(
                [sys.executable, "-c", code],
                Path.cwd(),
                dict(os.environ),
                1,
                on_line=lambda line: time.sleep(0.01),  # 50 s for all lines
            )
        self.assertLess(time.monotonic() - started, 30)

    def test_the_page_of_a_run_says_how_it_went(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repo(root)
            page = root / "page.md"
            program = fake_claude(root, {"verdict": "maybe"})

            def stage(*args, **kwargs):
                return run_stage(*args, **kwargs, program=program)

            with (
                mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(page)}),
                mock.patch("keel.cli.run_stage", stage),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                # Only the job of an agent writes there, not a test or tool that runs a stage.
                stage("review", default_config(), {}, root, root / "out")
                self.assertFalse(page.exists())
                argv = ["--stage", "review", "--workdir", tmp, "--out", str(root / "out")]
                self.assertEqual(main(["agent", *argv, "--context", str(root / "none")]), 1)
            shown = page.read_text(encoding="utf-8")
        self.assertEqual(shown.count("### Keel review: Stopped"), 1)
        self.assertNotIn("schema validation", shown)  # the run log says why
        self.assertRegex(shown, r"- \*\*Time:\*\* 0 min \d+ s")

        models = {
            "a": {"inputTokens": 1, "cacheCreationInputTokens": 2, "outputTokens": 5},
            "b": {"inputTokens": 1000, "cacheReadInputTokens": 4, "outputTokens": 6},
        }
        reader = ClaudeReader()
        reader.events({"type": "result", "subtype": "success", "modelUsage": models})
        used = {"models": ["m"], "tokens": reader.outcome(0, "").tokens}
        shown = format_summary({"stage": "fix", "result": {"status": "blocked"}, "used": used})
        self.assertIn("### Keel fix: Blocked", shown)
        self.assertIn("- **Tokens:** 1,007 in (4 from the cache), 11 out", shown)
        self.assertIn("- **Model:** `m`\n", shown)

    def test_the_run_log_shows_the_work_but_no_secret_or_command(self):
        events = [
            Event("text", text="::error::I read sk-ant-abcdef123456"),
            Event("tool_call", name="Bash", input={}, command="make test"),
            Event("tool_result", text="boom", is_error=True),
        ]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            for event in events:
                print_event(event, Redactor({}))
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 9)
        tokens = set()
        for start, end in zip(lines[::3], lines[2::3], strict=True):
            self.assertTrue(start.startswith("::stop-commands::"))
            tokens.add(start.rsplit("::", 1)[1])
            self.assertEqual(end, f"::{start.rsplit('::', 1)[1]}::")
        self.assertEqual(len(tokens), 3)  # the agent may have read the earlier ones
        self.assertEqual(lines[4], "> Bash: make test")
        self.assertEqual(lines[7], "  failed: boom")
        self.assertNotIn("abcdef123456", out.getvalue())


class VersionTests(unittest.TestCase):
    def test_the_pipeline_says_when_the_project_works_with_another_version(self):
        for version, warned in ((__version__, False), ("0.0.1", True)):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                hosts = {"github": {"app": "keel-engine"}}
                cfg = {"version": 1, "keel": version, "hosts": hosts}
                (root / CONFIG_PATH).parent.mkdir()
                (root / CONFIG_PATH).write_text(json.dumps(cfg), encoding="utf-8")
                with (
                    mock.patch("keel.cli.Path.cwd", return_value=root),
                    mock.patch.dict(os.environ, GITHUB_EVENT_NAME="push", GITHUB_EVENT_PATH=""),
                    mock.patch.dict(os.environ, GITHUB_OUTPUT=""),
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()) as err,
                ):
                    self.assertEqual(main(["route"]), 0)
                self.assertEqual("0.0.1" in err.getvalue(), warned)


class ReadOnlyLaunchTests(unittest.TestCase):
    def test_who_only_reads_gets_nothing_of_the_person_it_runs_as(self):
        for stage, limited in (("plan", True), ("review", True), ("fix", False)):
            spec = Spec(stage=stage, model="m", effort=None, schema={})
            argv = ClaudeCode().launch({"provider": "anthropic"}, spec, {}).argv
            with self.subTest(stage=stage):
                self.assertEqual({"--restricted", "--strict-mcp-config"} <= set(argv), limited)
