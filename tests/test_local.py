"""The host on a person's own machine, with a real repository and a stand-in for the reviewer."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from keel import __version__
from keel.cli import main
from keel.gitutil import git
from keel.local import LocalError, LocalHost
from tests.fakes import fake_claude

PLAN = {
    "status": "ready",
    "summary": "s",
    "changes": [],
    "assumptions": [],
    "questions": [],
    "mechanisms": [
        {"problem": "Adding", "today": "none", "action": "new", "kind": "logic", "how": "h"}
    ],
    "implementation_notes": [],
    "protected": [],
    "profile": "",
    "parts": [],
}
DONE = {
    "status": "done",
    "summary": "s",
    "changes": [],
    "assumptions": [],
    "testing": "",
    "blocker": "",
    "protected": [],
}
REVIEW = {
    "verdict": "approve",
    "summary": "ok",
    "findings": [],
    "mechanisms": [{"problem": "Adding", "solved_by": "app.txt"}],
}


ROOT = Path(__file__).resolve().parent.parent


class OneHostTests(unittest.TestCase):
    def test_this_host_leans_on_no_other(self):
        """A host is one way to run the process. What two of them need belongs to neither."""
        code = "import sys, keel.local; print(*(m for m in sys.modules if m.startswith('keel.')))"
        done = subprocess.run(
            [sys.executable, "-c", code], cwd=ROOT, capture_output=True, encoding="utf-8"
        )
        loaded = set(done.stdout.split())
        self.assertIn("keel.local", loaded, done.stderr)
        others = {"context", "doctor", "github", "publish", "runner", "state", "sweep", "watch"}
        self.assertEqual({m for m in loaded if m.removeprefix("keel.") in others}, set())
        for file in ("keel/local.py", "skills/local-work/SKILL.md"):
            text = (ROOT / file).read_text(encoding="utf-8")
            self.assertEqual(re.findall(r"github|pull request|`/keel", text, re.I), [], file)


class SkillTests(unittest.TestCase):
    def test_every_skill_is_for_any_tool_and_says_when_to_use_it(self):
        for skill in (ROOT / "skills").glob("*/SKILL.md"):
            text = skill.read_text(encoding="utf-8")
            self.assertRegex(text, r"(?m)^description: .* Use (?:when|before) ")
            self.assertEqual(re.findall(r"plugin|base directory|Ask Claude", text, re.I), [], skill)
            self.assertTrue((skill.parent / "../../cli/keel").is_file())


class LocalTests(unittest.TestCase):
    def setUp(self):
        for name in ("repo", "aside"):
            folder = tempfile.TemporaryDirectory()
            self.addCleanup(folder.cleanup)
            setattr(self, name, Path(folder.name))
        git(self.repo, "init", "-q", "-b", "main")
        for key, value in (("name", "Test"), ("email", "t@example.com")):
            git(self.repo, "config", f"user.{key}", value)
        git(self.repo, "config", "core.autocrlf", "false")
        # Even with this, only the person accepts what is on their machine.
        config = {"version": 1, "accept": {"auto": True}, "protected_paths": ["rules/**"]}
        config["checks"] = [{"name": "test", "run": "! grep -q broken app.txt"}]
        self.write(".keel/config.json", json.dumps(config))
        self.write("app.txt", "old\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "start")
        self.reviewer()

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def reviewer(self, review=REVIEW, code=""):
        self.program = fake_claude(self.aside, review, code)

    def host(self):
        """A new one for each command, as on the command line."""
        return LocalHost(self.repo, program=self.program)

    def give(self, name, note="", title="", base="HEAD"):
        host = self.host()
        host.command(name, note, title, "the request", base)
        return host.told()

    def hand_in(self, result):
        file = self.aside / "result.json"
        file.write_text(json.dumps(result), encoding="utf-8")
        host = self.host()
        host.result(file)
        return host.told()

    def check(self):
        host = self.host()
        host.check()
        return host.told()

    def changed(self, text="new\n"):
        """An item whose change is made and waits for its check."""
        self.give("go", title="Change it")
        self.write("app.txt", text)
        return self.hand_in(DONE)

    def test_a_change_goes_through_the_whole_process(self):
        told = self.give("plan", title="Change it")
        self.assertEqual(told["state"], "planning")
        self.assertIn("the request", told["prompt"])
        told = self.hand_in(PLAN)
        self.assertEqual(told["state"], "needs_person", "something new needs a yes")
        self.assertIn("keel local go", told["step"])
        self.assertEqual(self.give("go")["state"], "working")
        self.write("app.txt", "new\n")
        self.write("more.txt", "more\n")
        self.assertEqual(self.hand_in(DONE)["state"], "checking")
        # The reviewer reads the project as it was, and gets the change as a diff.
        self.reviewer(code="assert open('app.txt').read() == 'old\\n'")
        before = git(self.repo, "status", "--porcelain")
        self.assertEqual(self.check()["state"], "ready")
        self.assertEqual(git(self.repo, "status", "--porcelain"), before)
        self.assertEqual(git(self.repo, "rev-list", "--count", "HEAD").strip(), "1")

    def test_the_reviewer_sees_new_files_and_what_is_committed_already(self):
        base = git(self.repo, "rev-parse", "HEAD").strip()
        self.write("app.txt", "committed\n")
        git(self.repo, "commit", "-q", "-a", "-m", "some of it")
        self.write("more.txt", "untracked\n")
        self.give("review", title="Look at it", base=base)
        seen = self.aside / "seen"
        program = Path(self.program).parent / "fake_claude.py"
        text = program.read_text(encoding="utf-8")
        read = f"open({str(seen)!r}, 'wb').write(sys.stdin.buffer.read())"
        program.write_text(text.replace("sys.stdin.buffer.read()", read), encoding="utf-8")
        self.assertEqual(self.check()["state"], "ready")
        prompt = seen.read_text(encoding="utf-8")
        self.assertIn("+committed", prompt)
        self.assertIn("+untracked", prompt)

    def test_a_failed_check_goes_back_to_the_agent_without_a_review(self):
        self.changed("broken\n")
        self.reviewer(code="raise SystemExit('nobody asked for a review')")
        told = self.check()
        self.assertEqual(told["state"], "fixing")
        self.assertIn("FAIL", told["prompt"])
        self.write("app.txt", "new\n")
        self.assertEqual(self.hand_in(DONE)["state"], "checking")

    def test_a_blocking_finding_goes_back_to_the_agent(self):
        self.changed()
        finding = {"severity": "blocking", "title": "Twice", "location": "a", "body": "b"}
        self.reviewer({**REVIEW, "verdict": "request_changes", "findings": [finding]})
        told = self.check()
        self.assertEqual((told["state"], told["lastFindings"]), ("fixing", [finding]))

    def test_a_weakness_from_before_is_told_apart_and_does_not_hold_the_change_back(self):
        self.changed()
        advice = {"severity": "suggestion", "title": "Shorter", "location": "a", "body": "b"}
        old = {**advice, "severity": "existing", "title": "Anyone reads it"}
        self.reviewer({**REVIEW, "findings": [advice, old]})
        told = self.check()
        self.assertEqual(told["state"], "ready")
        self.assertEqual(told["lastFindings"], [advice])
        self.assertEqual(told["weaknessesFromBefore"], [old])

    def test_a_remark_on_a_protected_file_does_not_stop_finished_work(self):
        self.give("go", title="Change it")
        self.write("app.txt", "new\n")
        told = self.hand_in({**DONE, "protected": ["rules/one.txt could go too"]})
        self.assertEqual(told["state"], "checking")

    def test_what_is_ready_names_the_protected_files(self):
        self.write("rules/one.txt", "weaker\n")
        self.give("review", title="Look at it")
        self.reviewer()
        told = self.check()
        self.assertEqual(told["state"], "ready")
        self.assertIn("rules/one.txt", told["reason"])

    def test_something_new_that_nobody_agreed_to_waits_for_the_person(self):
        self.changed()
        finding = {"severity": "consent", "title": "A cache", "location": "a", "body": "b"}
        self.reviewer({**REVIEW, "verdict": "request_changes", "findings": [finding]})
        told = self.check()
        self.assertEqual(told["state"], "needs_person")
        self.assertIn("A cache", told["reason"])
        self.assertIn("`keel local review` with your yes", told["step"])

    def test_a_later_review_is_told_of_the_earlier_ones_and_of_the_edits(self):
        self.changed("one\n")
        finding = {"severity": "blocking", "title": "Wrong", "location": "app.txt", "body": "b"}
        self.reviewer({**REVIEW, "verdict": "request_changes", "findings": [finding]})
        self.check()
        git(self.repo, "prune")  # as git does by itself to what nothing refers to, in time
        self.write("more.txt", "the fix\n")
        self.hand_in(DONE)
        seen = self.aside / "seen"
        self.reviewer()
        program = self.aside / "fake_claude.py"
        text = program.read_text(encoding="utf-8")
        read = f"open({str(seen)!r}, 'wb').write(sys.stdin.buffer.read())"
        program.write_text(text.replace("sys.stdin.buffer.read()", read), encoding="utf-8")
        self.assertEqual(self.check()["state"], "ready")
        prompt = seen.read_text(encoding="utf-8")
        self.assertIn("1. **[blocking]** `app.txt`: Wrong", prompt)
        since = prompt.split("## Changed since the last review")[1].split("## Standard")[0]
        self.assertIn("+the fix", since)
        self.assertNotIn("+one", since)

    def settings(self, **changes):
        file = self.repo / ".keel/config.json"
        config = {**json.loads(file.read_text(encoding="utf-8")), **changes}
        self.write(".keel/config.json", json.dumps(config))
        git(self.repo, "commit", "-q", "-a", "-m", "settings")

    def test_where_a_gate_judges_only_the_quick_checks_run_here(self):
        checks = [
            {"name": "quick", "run": "! grep -q broken app.txt"},
            {"name": "slow", "run": "exit 1", "slow": True},
        ]
        self.settings(accept={"gate": "github"}, checks=checks)
        self.reviewer(code="raise SystemExit('nobody asked for a review')")
        self.give("plan", "keep it small", title="Change it")
        self.hand_in(PLAN)
        self.give("go")
        self.write("app.txt", "broken\n")
        self.hand_in(DONE)
        self.assertEqual(self.check()["state"], "fixing")
        self.write("app.txt", "new\n")
        self.hand_in(DONE)
        with self.assertRaises(LocalError):
            self.host().hand_over()  # not tried yet
        told = self.check()
        self.assertIn("handover", told["next"])
        self.assertNotEqual(told["state"], "ready", "only the gate says so")
        self.write("app.txt", "newer\n")
        with self.assertRaises(LocalError):
            self.host().hand_over()  # something else was tried
        self.check()
        text = self.host().hand_over()
        for part in ("Change it", "the request", "keep it small", "Adding"):
            self.assertIn(part, text)
        self.assertEqual(self.host().told()["state"], "closed")
        self.assertEqual(self.give("plan", title="Another")["state"], "planning")

    def test_the_handover_says_what_was_decided_and_shows_each_problem_of_the_plan(self):
        self.settings(accept={"gate": "github"})
        improved = {**PLAN["mechanisms"][0], "problem": "Saying", "today": "app.txt"}
        improved.update(action="improve", how="first line\nsecond line")
        self.give("plan", title="Change it")
        self.hand_in({**PLAN, "mechanisms": [PLAN["mechanisms"][0], improved]})
        self.give("go", "Both were agreed.")
        self.write("app.txt", "new\n")
        self.hand_in(DONE)
        self.check()
        text = self.host().hand_over()
        self.assertIn("## Decided\n\n- Both were agreed.\n\n", text)
        first = "**Problem 1:** Adding\n\n- **Now:** none\n- **New:** h"
        second = "**Problem 2:** Saying\n\n- **Now:** app.txt\n"
        second += "- **Improve:** first line\n  second line"
        self.assertIn(f"\n\n{first}\n\n{second}", text)

    def test_a_person_can_have_an_early_review_before_the_gate(self):
        self.settings(accept={"gate": "github"})
        self.changed()
        host = self.host()
        host.check(review=True)
        self.assertEqual(host.told()["state"], "ready")
        self.assertIn("handover", host.told()["next"])
        self.assertIn("Change it", self.host().hand_over())

    def test_an_early_review_that_did_not_happen_says_so(self):
        self.settings(accept={"gate": "github"})
        self.changed()
        said = {"type": "result", "subtype": "success", "is_error": True}
        said["result"] = "Claude AI usage limit reached|4102444800"
        self.reviewer(code=f"print({json.dumps(said)!r}); raise SystemExit(1)")
        host = self.host()
        host.check(review=True)
        self.assertIn("limit", host.told()["reason"])

    def test_the_reviewer_is_found_where_its_installer_puts_it(self):
        self.changed()
        folder = self.aside / ".local" / "bin"
        folder.mkdir(parents=True)
        self.program = None
        program = folder / ("claude.cmd" if os.name == "nt" else "claude")
        program.write_text("", encoding="utf-8")
        program.chmod(0o755)
        bare = os.pathsep.join(
            p for p in os.environ["PATH"].split(os.pathsep) if not shutil.which("claude", path=p)
        )
        with (
            mock.patch.dict(os.environ, PATH=bare),
            mock.patch("keel.agent.Path.home", return_value=self.aside),
            mock.patch("keel.local.run_stage", return_value={"error": "-"}) as asked,
        ):
            self.check()
        self.assertTrue(asked.called)

    def test_a_review_that_cannot_get_all_edits_looks_at_everything(self):
        for size, narrowed in ((10, True), (250_000, False)):
            with self.subTest(size=size):
                self.changed(f"one {size}\n")
                finding = {"severity": "blocking", "title": "Wrong", "location": "a", "body": "b"}
                self.reviewer({**REVIEW, "verdict": "request_changes", "findings": [finding]})
                self.check()
                self.write("more.txt", "x" * size)
                self.hand_in(DONE)
                with mock.patch("keel.local.run_stage", return_value={"error": "-"}) as asked:
                    self.check()
                self.assertEqual(bool(asked.call_args.args[2]["since"]), narrowed)
                self.host().close()

    def test_the_person_hears_which_checks_need_another_system(self):
        checks = [
            {"name": "any", "run": "true"},
            {"name": "mac", "run": "exit 1", "systems": ["macos"]},
            {"name": "all", "run": "true", "systems": ["linux", "macos", "windows"]},
        ]
        self.settings(checks=checks)
        self.changed()
        with mock.patch("keel.checks.sys.platform", "linux"):
            told = self.check()
        self.assertEqual(told["state"], "ready")
        self.assertEqual([check["name"] for check in told["lastChecks"]], ["any", "all"])
        missing = ["mac (macos)", "all (macos)", "all (windows)"]
        self.assertEqual(told["notCheckedHere"], missing)

    def test_every_host_of_a_project_runs_one_version(self):
        self.settings(keel=__version__)
        self.host()
        self.settings(keel="0.0.1")
        with self.assertRaisesRegex(LocalError, "0.0.1"):
            self.host()

    def test_what_the_person_said_reaches_every_later_stage(self):
        self.give("plan", "keep it small", title="Change it")
        self.hand_in(PLAN)
        self.assertIn("keep it small", self.give("go")["prompt"])

    def test_a_missing_reviewer_is_noticed_before_the_checks(self):
        self.changed()
        self.program = "no-such-program"
        with self.assertRaisesRegex(LocalError, "not installed"):
            self.check()

    def test_a_reviewer_that_fails_approves_nothing(self):
        self.changed()
        self.reviewer({"verdict": "approve"})
        self.assertEqual(self.check()["state"], "needs_person")

    def test_only_what_was_looked_at_is_ready(self):
        self.changed()
        late = f"open({str(self.repo / 'app.txt')!r}, 'w').write('later')"
        self.reviewer(code=late)
        self.assertEqual(self.check()["state"], "checking")
        self.reviewer()
        self.assertEqual(self.check()["state"], "ready")

    def test_an_edit_after_the_approval_takes_it_back(self):
        self.changed()
        self.assertEqual(self.check()["state"], "ready")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "the same content")
        self.assertEqual(self.host().notice()["state"], "ready")
        self.write("app.txt", "newer\n")
        self.assertEqual(self.host().notice()["state"], "checking")
        self.assertEqual(self.check()["state"], "ready")

    def test_a_protected_path_edited_after_the_result_asks_a_person(self):
        for ready in (False, True):
            with self.subTest(ready=ready):
                self.changed(f"new {ready}\n")
                if ready:
                    self.check()
                self.write("rules/one.txt", f"weaker {ready}\n")
                told = self.check()
                self.assertEqual(told["state"], "needs_person")
                self.assertIn("rules/one.txt", told["reason"])
                self.host().close()

    def test_the_parts_of_a_split_are_not_lost(self):
        self.give("plan", title="Big")
        parts = [{"title": t, "body": f"Do {t}", "needs": []} for t in ("One", "Two")]
        mechanisms = [{**PLAN["mechanisms"][0], "action": "improve"}]
        self.hand_in({**PLAN, "mechanisms": mechanisms, "parts": parts})
        self.assertEqual(self.give("split")["parts"], parts)
        host = self.host()
        host.command("go", "", "One", "", "HEAD")
        self.assertIn("Do One", host.told()["prompt"])
        self.assertEqual(host.item["state"]["partOf"], "checkout")
        self.write("app.txt", "one\n")
        self.hand_in(DONE)
        self.assertEqual(self.check()["parts"], parts[1:])
        host = self.host()
        host.close()
        self.assertNotIn("parts", host.told())

    def test_a_split_keeps_the_parts_that_wait(self):
        mechanisms = [{**PLAN["mechanisms"][0], "action": "improve"}]

        def split(title, *names):
            self.give("plan", title=title)
            parts = [{"title": t, "body": f"Do {t}", "needs": []} for t in names]
            self.hand_in({**PLAN, "mechanisms": mechanisms, "parts": parts})
            return [part["title"] for part in self.give("split")["parts"]]

        split("Big", "One", "Two")
        self.assertEqual(split("One", "First", "Second"), ["First", "Second", "Two"])
        again = [part["title"] for part in self.give("split")["parts"]]
        self.assertEqual(again, ["First", "Second", "Two"])

    def test_what_the_person_decides_during_a_check_stands(self):
        keel = f"[sys.executable, {str(ROOT / 'cli' / 'keel')!r}, 'local', *args]"
        for args in (["close"], ["close", "plan --title Another"]):
            with self.subTest(args=args):
                self.changed(f"{args}\n")
                runs = [arg.split() for arg in args]
                self.reviewer(
                    code=f"import subprocess\nfor args in {runs!r}:\n"
                    f"    subprocess.run({keel}, cwd={str(self.repo)!r}, check=True, "
                    "stdout=subprocess.DEVNULL)"
                )
                with self.assertRaises(LocalError):
                    self.check()
                told = self.host().told()
                self.assertEqual(told["state"], "closed" if len(args) == 1 else "planning")
        self.assertEqual(told["title"], "Another")

    def test_protected_files_edited_while_it_waited_are_named(self):
        self.give("plan", title="Change it")
        self.hand_in(PLAN)
        self.write("rules/one.txt", "weaker\n")
        self.assertEqual(self.give("go")["onlyThePersonMayChange"], ["rules/one.txt"])

    def test_a_usage_limit_waits_and_goes_on(self):
        self.changed()
        said = {"type": "result", "subtype": "success", "is_error": True}
        said["result"] = "Claude AI usage limit reached|4102444800"
        self.reviewer(code=f"print({json.dumps(said)!r}); raise SystemExit(1)")
        told = self.check()
        self.assertEqual(told["state"], "checking")
        self.assertIn("2100-01-01", told["next"])
        self.reviewer()
        self.assertEqual(self.check()["state"], "ready")

    def test_a_file_that_git_would_not_show_is_reviewed(self):
        self.write(".gitattributes", "*.lock -diff\n")
        self.write("all.lock", "hidden\n")
        self.give("review", title="Look at it")
        read = "text = sys.stdin.buffer.read()"
        self.reviewer()
        program = self.aside / "fake_claude.py"
        text = program.read_text(encoding="utf-8")
        text = text.replace("sys.stdin.buffer.read()", f"{read}; assert b'+hidden' in text")
        program.write_text(text, encoding="utf-8")
        self.assertEqual(self.check()["state"], "ready")

    def test_the_command_line(self):
        def keel(*args):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.chdir(self.repo), mock.patch("sys.argv", ["keel"]):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = main(["local", *args])
            return code, json.loads(out.getvalue()) if not code else err.getvalue()

        self.assertIn("no item", keel("status")[1])
        code, told = keel("plan", "with care", "--title", "Change it", "--request", "all of it")
        self.assertEqual((code, told["title"], told["state"]), (0, "Change it", "planning"))
        self.assertIn("with care", told["prompt"])
        self.assertIn("all of it", told["prompt"])
        file = self.aside / "plan.json"
        file.write_text(json.dumps(PLAN), encoding="utf-8")
        self.assertEqual(keel("result", str(file))[1]["state"], "needs_person")
        self.assertEqual(keel("close")[1]["state"], "closed")
        self.assertEqual(keel("go", "--title", "x", "--base", "nowhere")[0], 2)

    def test_a_protected_path_is_noticed_though_the_agent_does_not_say_so(self):
        self.give("go", title="Change it")
        self.write("rules/one.txt", "weaker\n")
        told = self.hand_in(DONE)
        self.assertEqual(told["state"], "needs_person")
        self.assertIn("rules/one.txt", told["reason"])

    def test_what_does_not_fit_changes_nothing(self):
        with self.assertRaises(LocalError):
            self.give("go")  # there is no item
        self.give("plan", title="Change it")
        for wrong in (
            lambda: self.hand_in({"summary": "no more than this"}),
            lambda: self.give("plan", title="Another"),
            self.check,
        ):
            with self.assertRaises(LocalError):
                wrong()
            self.assertEqual(self.host().told()["state"], "planning")
        host = self.host()
        host.close()
        self.assertEqual(self.give("plan", title="Another")["title"], "Another")
