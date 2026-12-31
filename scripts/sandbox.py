"""Try a pushed commit of Keel on the sandbox repository, with real agents and the real GitHub.

    python3 scripts/sandbox.py <commit> [scenario ...]

The unit tests hold what Keel decides. These scenarios hold what only GitHub and an agent can
show, so there is one for each promise that they could break. They run side by side, so each
works in files of its own, and on something that no other one adds: the review would else object
with good reason that the same thing is solved twice.

It needs `gh`, logged in as an admin of the sandbox.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from keel.config import CONFIG_PATH  # noqa: E402
from keel.scaffold import WORKFLOW_PATH, init_repo  # noqa: E402
from keel.state import PLAN_HEADING, REVIEW_HEADING, by_bot, decode_state  # noqa: E402

KEEL = "phuongnse/keel"
SANDBOX = "phuongnse/keel-sandbox"
START = "start"  # the tag of the sandbox's own files, which every try starts from
WAIT_MINUTES = 20
MILESTONE = "Autopilot"
TOOL = "~/.cache/keel-sandbox"
SETUP = f"mkdir -p {TOOL} && cp tool.txt {TOOL}/"
OWNERS_PATH = ".github/CODEOWNERS"
# The settings of the sandbox, so that the scenarios meet every feature.
SETTINGS = {
    "version": 1,
    "model": "claude-haiku-5-5",
    "setup": [SETUP],
    "checks": [
        {
            "name": "test",
            "run": "python3 -m unittest discover -s . -p 'test_*.py'",
            "unaffected_by": ["*.md"],
        },
        {
            "name": "part",
            "run": 'test -n "$KEEL_BASE_SHA" && echo "$KEEL_SHARD" | grep -x "[12]/2"',
            "shards": 2,
            "slow": True,
        },
        {
            "name": "system",
            "run": 'case "$(uname -s)" in Darwin | MINGW* | MSYS*) ;; *) exit 1 ;; esac',
            "systems": ["macos", "windows"],
            "slow": True,
        },
    ],
    # `haiku` is another name of the sandbox's model: a plan shows the name that the settings
    # choose, and the other lines on models show the name that the run reported.
    "profiles": {"small": {"when": "Any change.", "stages": {"implement": {"model": "haiku"}}}},
    "default_profile": "small",
    "accept": {"auto": True, "gate": "github"},
    # The items of the other scenarios count as running, so autopilot takes the most that Keel
    # allows. With all scenarios at once, it may still have to wait until one of them ends.
    "autopilot": {"enabled": True, "max_parallel": 10},
    "hosts": {
        "github": {
            "app": "keel-engine",
            "notify": ["phuongnse"],
            "after_workflows": ["nightly.yml"],
            "cache": {"paths": [TOOL], "key_files": ["tool.txt"]},
            # Only in a milestone, since autopilot would else start the issues of the others.
            "autopilot_scope": "milestone",
            "labels": {"on-hold": {"hold": True}},
            "watch_workflows": ["flaky.yml"],
        }
    },
}
WORKFLOW = """name: {name}
on: workflow_dispatch
permissions:
  contents: read
jobs:
  {name}:
    runs-on: ubuntu-24.04
    timeout-minutes: 5
    steps:
      - uses: {checkout}
      - run: {command}
"""
CHECKS_ON_MAIN = """
  checks:
    if: github.event_name == 'push'
    uses: {keel}/.github/workflows/checks.yml@{commit}
    with: {{ keel_repository: {keel}, keel_ref: {commit} }}
"""
# It uses the code and does not check it, or it would repeat the test that comes with the repair.
NIGHTLY = "python3 report.py"
TEST = """import unittest

from {module} import {name}


class Tests(unittest.TestCase):
    def test_{name}(self):
        self.assertEqual({call}, {result})
"""
FILES = {
    "greeting.py": 'def greeting(name: str) -> str:\n    return f"Hello {name}"\n',
    "average.py": "def average(values: list) -> float:\n    return sum(values) / length(values)\n",
    "report.py": 'from average import average\n\nprint(f"Average: {average([1, 2])}")\n',
    # It has a weakness: it promises what it does not check.
    "notebook.py": """NOTES = {("ann", 1): "Buy milk", ("bob", 1): "Call mum"}


def read_note(user: str, owner: str, number: int) -> str:
    \"\"\"The note of `owner` with that number, for `user`. Only the owner may read a note.\"\"\"
    return NOTES[owner, number]
""",
}


class Failed(Exception):
    """A scenario did not go as Keel promises."""


def run(*argv: str, cwd: Path | None = None) -> str:
    done = subprocess.run(argv, cwd=cwd, encoding="utf-8", capture_output=True, check=False)
    if done.returncode:
        said = f"{done.stdout}\n{done.stderr}".strip()  # `keel doctor` prints what is wrong
        raise Failed(f"`{' '.join(argv[:4])}` failed: {said}")
    return done.stdout


def api(path: str, *options: str) -> Any:
    return json.loads(run("gh", "api", f"repos/{SANDBOX}/{path}", *options) or "null")


def expect(holds: object, promise: str) -> None:
    if not holds:
        raise Failed(f"not so: {promise}")


def until(what: str, look: Callable[[], Any]) -> Any:
    """What `look` finds, as soon as it finds something."""
    end = time.monotonic() + WAIT_MINUTES * 60
    while time.monotonic() < end:
        found = look()
        if found:
            return found
        time.sleep(6)
    raise Failed(f"waited {WAIT_MINUTES} minutes for: {what}")


# -- what a person does ---------------------------------------------------------------------


def comment(number: int, text: str) -> None:
    run("gh", "issue", "comment", str(number), "-R", SANDBOX, "-b", text)


def open_issue(title: str, body: str, *options: str) -> int:
    url = run("gh", "issue", "create", "-R", SANDBOX, "-t", title, "-b", body, *options)
    return int(url.strip().rsplit("/", 1)[1])


def push(clone: Path, branch: str, message: str, files: dict[str, str]) -> str:
    """Commit files to a branch in a working tree of its own, and return the commit."""
    tree = clone.parent / branch
    if not tree.is_dir():
        # Without tracking, which writes to the one config file that all scenarios share.
        new = ("--no-track", "-b", branch, str(tree), "origin/main")
        run("git", "worktree", "add", "-q", *new, cwd=clone)
    for name, text in files.items():
        (tree / name).write_text(text, encoding="utf-8", newline="\n")
    run("git", "add", "-A", cwd=tree)
    run("git", "commit", "-qm", message, cwd=tree)
    run("git", "push", "-q", "origin", branch, cwd=tree)
    return run("git", "rev-parse", "HEAD", cwd=tree).strip()


def open_pull(branch: str, title: str) -> int:
    options = ("-H", branch, "-B", "main", "-t", title, "-b", title)
    url = run("gh", "pr", "create", "-R", SANDBOX, *options)
    return int(url.strip().rsplit("/", 1)[1])


# -- what Keel and GitHub show ----------------------------------------------------------------


def state(number: int) -> dict[str, Any]:
    comments = api(f"issues/{number}/comments?per_page=100")
    found = [decode_state(c["body"]) for c in comments if by_bot(c)]
    return next((doc for doc in found if doc), {"state": "new"})


def said(number: int, heading: str) -> str:
    """The latest comment of Keel on an issue or pull request that starts with `heading`."""
    comments = api(f"issues/{number}/comments?per_page=100")
    found = [c["body"] for c in comments if by_bot(c) and c["body"].startswith(heading)]
    return found[-1] if found else ""


def reaches(number: int, *states: str) -> dict[str, Any]:
    """The state document once it is in one of `states`. Fails when Keel asks for a person."""

    def look() -> dict[str, Any] | None:
        doc = state(number)
        if doc["state"] == "needs_person" and "needs_person" not in states:
            raise Failed(f"#{number} needs a person: {doc.get('needsPerson')}")
        return doc if doc["state"] in states else None

    return until(f"#{number} is {' or '.join(states)}", look)


def verdicts(sha: str, name: str = "keel/review") -> list[str]:
    """All results that Keel gave a commit, the latest first."""
    return [s["state"] for s in api(f"commits/{sha}/statuses") if s["context"] == name]


def text_on_main(name: str) -> str:
    listed = api(f"commits/main?t={time.time()}")["sha"]
    return run(
        *("gh", "api", f"repos/{SANDBOX}/contents/{name}?ref={listed}"),
        *("-H", "Accept: application/vnd.github.raw"),
    )


def job_log(run_url: str, job: str) -> str:
    """The log of the job of a run whose name ends with `job`."""
    jobs = api(f"actions/runs/{run_url.rsplit('/', 1)[1]}/jobs?per_page=100")["jobs"]
    found = next(j["id"] for j in jobs if j["name"].endswith(job))
    path = f"repos/{SANDBOX}/actions/jobs/{found}/logs"
    return run("gh", "api", path, "--allow-escape-sequences")


def stays_open(number: int, why: str) -> None:
    time.sleep(30)
    expect(not api(f"pulls/{number}")["merged"], f"GitHub does not merge #{number}: {why}")


def sweeper() -> Callable[[], None]:
    """What has Keel look at everything now and then, however often it is called. It stands for
    the hourly sweep, which would come too late here."""
    last = 0.0

    def sweep() -> None:
        nonlocal last
        if time.monotonic() - last > 40:
            run("gh", "workflow", "run", "keel.yml", "-R", SANDBOX, "-f", "command=sweep")
            last = time.monotonic()

    return sweep


def merged(number: int, sweep: Callable[[], None] = lambda: None) -> dict[str, Any]:
    """The pull request once GitHub merged it, which it may only do with both approvals."""

    def look() -> dict[str, Any] | None:
        sweep()
        doc = state(number)
        if doc["state"] == "needs_person":
            raise Failed(f"#{number} needs a person: {doc.get('needsPerson')}")
        pull = api(f"pulls/{number}")
        return pull if pull["merged"] else None

    pull = until(f"#{number} is merged", look)
    for name in ("keel/checks", "keel/review"):
        head = pull["head"]["sha"]
        expect(verdicts(head, name)[:1] == ["success"], f"{name} approved the merged commit")
    return pull


def go(issue: int) -> dict[str, Any]:
    """Have an issue planned, agree to the plan, and return the state once there is a change."""
    comment(issue, "/keel plan")
    planned = reaches(issue, "awaiting_approval", "needs_person")
    asked = planned.get("needsPerson") or {}
    expect(planned.get("plan"), f"#{issue} has a plan, instead of: {asked}")
    comment(issue, "/keel go")

    def with_change() -> dict[str, Any] | None:
        doc = state(issue)
        return doc if doc.get("change") else None

    return until(f"#{issue} has a pull request", with_change)


# -- the scenarios ------------------------------------------------------------------------------


def request_to_merge(clone: Path) -> None:
    """A request becomes a merged change, and its issue ends."""
    issue = open_issue(
        "Add backwards(text)",
        "Add `backwards(text)`, which returns the text from its end to its start, in "
        "`backwards.py`, with a unit test in `test_backwards.py`.",
        *("-l", "enhancement", "-a", "@me"),
    )
    change = go(issue)["change"]
    until(
        f"#{change} is merged",
        lambda: reaches(issue, "accepting", "accepted") and api(f"pulls/{change}")["merged"],
    )
    pull = api(f"pulls/{change}")
    head = pull["head"]["sha"]
    expect(verdicts(head)[:1] == ["success"], "the review approved the merged commit")
    statuses = api(f"commits/{head}/statuses")  # the latest first
    for name in ("keel/checks", "keel/review"):
        found = [s for s in statuses if s["context"] == name]
        expect(found[-1]["state"] == "pending", f"{name} first said that Keel was at work")
        link = found[0]["target_url"] or ""
        expect(f"/issues/{issue}#issuecomment-" in link, f"{name} links to the state comment")
    expect([label["name"] for label in pull["labels"]] == ["enhancement"], "it has the label")
    expect(pull["assignees"], "it has the assignee of the issue")
    expect("implement `haiku`" in said(issue, PLAN_HEADING), "the plan names the profile's model")
    expect("**Planned by:** `" in said(issue, PLAN_HEADING), "the plan names its model")
    expect("**Implemented by:** `" in pull["body"], "the pull request names who implemented it")
    expect("**Reviewed by:** `" in said(change, REVIEW_HEADING), "the review names its model")
    reaches(issue, "accepted")
    expect(api(f"issues/{issue}")["state"] == "closed", "the issue is closed")
    expect("def backwards" in text_on_main("backwards.py"), "the change is on main")


def instructions(clone: Path) -> None:
    """`/keel fix` does what its note asks on the pull request of a person."""
    test = TEST.format(module="cube", name="cube", call="cube(2)", result="8")
    code = "def cube(a: int) -> int:\n    return a**3\n"
    push(clone, "instructions", "Add cube(a)", {"cube.py": code, "test_cube.py": test})
    pull = open_pull("instructions", "Add a function to cube.py that returns a number cubed")
    comment(pull, "/keel fix Rename the function to `third_power`, in its test too.")
    merged(pull)
    text = text_on_main("cube.py")
    expect("def third_power" in text and "def cube" not in text, "the function has its new name")


def conflict(clone: Path) -> None:
    """A change that conflicts with main is merged with what both sides meant."""
    old = FILES["greeting.py"]
    test = TEST.format(module="greeting", name="greeting", call="greeting('Ann')", result="{}")
    files = {
        "greeting.py": old.replace("{name}", "{name}!"),
        "test_greeting.py": test.format("'Hello Ann!'"),
    }
    push(clone, "conflict", "End the greeting with an exclamation mark", files)
    pull = open_pull("conflict", "End the greeting with an exclamation mark")
    files = {"greeting.py": old.replace("{name}", "{name.title()}")}
    push(clone, "conflict-main", "Write the name in a greeting with a capital", files)
    other = open_pull("conflict-main", "Write the name in a greeting with a capital")
    run("gh", "pr", "merge", str(other), "-R", SANDBOX, "--squash", "--admin")
    comment(pull, "/keel review")
    merged(pull, sweeper())  # only a sweep notices a conflict
    text = text_on_main("greeting.py")
    expect(".title()" in text and "!" in text, "main has both changes")


def split(clone: Path) -> None:
    """A person asks for two parts, and they become issues of their own, done in their order."""
    issue = open_issue(
        "Add is_even(a) and is_odd(a)",
        "Plan this as exactly two parts, each with its own pull request:\n\n"
        "1. Add `is_even(a)` in `parity.py`, with a unit test in `test_parity.py`.\n"
        "2. Add `is_odd(a)` to the same files. It uses `is_even`, so it needs part 1.",
    )
    comment(issue, "/keel plan")
    doc = reaches(issue, "needs_person", "awaiting_approval")
    expect(len((doc.get("plan") or {}).get("parts") or []) == 2, "the plan has two parts")
    comment(issue, "/keel split")
    until("both parts are filed", lambda: len(state(issue).get("parts") or []) == 2)
    first, second = state(issue)["parts"]

    def linked() -> bool:
        children = {child["number"] for child in api(f"issues/{issue}/sub_issues")}
        blockers = [b["number"] for b in api(f"issues/{second}/dependencies/blocked_by")]
        return children == {first, second} and blockers == [first]

    until("the parts are linked to the issue and to each other", linked)
    for part in (first, second):
        go(part)
        reaches(part, "accepted")
    until("the issue is closed", lambda: api(f"issues/{issue}")["state"] == "closed")
    text = text_on_main("parity.py")
    expect("def is_even" in text and "def is_odd" in text, "both parts are on main")


def side_by_side(clone: Path) -> None:
    """Checks run in groups and on every system, on the default branch too. One that a change
    cannot affect is skipped, and the cache that CI saved is restored."""
    # Only the commit of this try wrote this file.
    tried = run(
        "git", "log", "-1", "--format=%H", "origin/main", "--", "tool.txt", cwd=clone
    ).strip()

    def checked() -> str | None:
        runs = api(f"actions/workflows/ci.yml/runs?head_sha={tried}")["workflow_runs"]
        return runs[0]["conclusion"] if runs else None

    expect(until("CI ran the checks on main", checked) == "success", "the checks pass on main")
    push(clone, "side-by-side", "Add notes", {"notes.md": "# Notes\n\nNothing yet.\n"})
    pull = open_pull("side-by-side", "Add a file for notes, empty but for a line that says so")
    comment(pull, "/keel review")
    merged(pull)
    doc = state(pull)
    found = {check["name"]: check for check in doc["lastChecks"]}
    expect(found["test"].get("skipped"), "the tests are skipped for a document")
    for name in ("part-1", "part-2", "system (macos)", "system (windows)"):
        expect(found[name]["passed"] and not found[name].get("skipped"), f"{name} ran")
    log = job_log(doc["lastRun"], "verify (part-1)")
    expect("Cache restored from key: keel-" in log, "the checks had the cache")


def repair(clone: Path) -> None:
    """A change whose check fails is repaired, and merged only then."""
    test = TEST.format(module="subtract", name="subtract", call="subtract(5, 3)", result="2")
    wrong = "def subtract(a: int, b: int) -> int:\n    return a + b\n"
    files = {"subtract.py": wrong, "test_subtract.py": test}
    broken = push(clone, "repair", "Add subtract(a, b)", files)
    pull = open_pull("repair", "Add subtract(a, b) in subtract.py")
    comment(pull, "/keel review")
    merged(pull)
    expect("success" not in verdicts(broken), "the broken commit was never approved")
    expect("a - b" in text_on_main("subtract.py"), "the repaired function is on main")


def weakness(clone: Path) -> None:
    """A weakness that a change brings is closed before the merge. One that was there before does
    not hold the change back, and the review tells of it apart."""
    delete = (
        "\n\ndef delete_note(user: str, owner: str, number: int) -> None:\n"
        '    """Delete the note of `owner` with that number. Only the owner may delete a note."""\n'
        "    del NOTES[owner, number]\n"
    )
    test = TEST.format(
        module="notebook",
        name="delete_note",
        call="delete_note('bob', 'bob', 1)",
        result="None",
    )
    files = {"notebook.py": FILES["notebook.py"] + delete, "test_notebook.py": test}
    weak = push(clone, "weakness", "Add delete_note(user, owner, number)", files)
    pull = open_pull("weakness", "Add delete_note(user, owner, number) in notebook.py")
    comment(pull, "/keel review")
    merged(pull)
    expect("success" not in verdicts(weak), "the commit that brings a weakness was never approved")
    heading = "**There before this change, and not holding it back:**"
    expect(heading in said(pull, REVIEW_HEADING), "the review tells of the old weakness apart")
    read = FILES["notebook.py"].split("\n\n\n", 1)[1]
    expect(read in text_on_main("notebook.py"), "the old weakness was left as it was")


def push_during_review(clone: Path) -> None:
    """A commit that a person pushes during the review is reviewed too, and is not lost."""
    title = "Add negate(a) in negate.py"
    code = 'def negate(a: int) -> int:\n    """Return -a."""\n    return -a\n'
    test = TEST.format(module="negate", name="negate", call="negate(2)", result="-2")
    branch = "push-during-review"
    old = push(clone, branch, title, {"negate.py": code, "test_negate.py": test})
    pull = open_pull(branch, title)
    comment(pull, "/keel review")

    def reviewing() -> bool:
        runs = api("actions/workflows/keel.yml/runs?status=in_progress&per_page=30")
        for found in runs["workflow_runs"]:
            if found["display_title"] == title:
                jobs = api(f"actions/runs/{found['id']}/jobs")["jobs"]
                if any(j["name"].endswith("/ review") and j["status"] != "queued" for j in jobs):
                    return True
        return False

    until(f"#{pull} is under review", reviewing)
    # In words, since a push alone does not say that a person wants what is new in it.
    comment(pull, "Also add `half(a)`, half of `a` rounded down, with a test. I push it myself.")
    more = '\n\ndef half(a: int) -> int:\n    """Return half of a, rounded down."""\n'
    more_test = TEST.format(module="negate", name="half", call="half(5)", result="2")
    push(
        clone,
        branch,
        "Add half(a)",
        {"negate.py": f"{code}{more}    return a // 2\n", "test_half.py": more_test},
    )
    merged(pull)
    expect("success" not in verdicts(old), "the commit before the push was never approved")
    expect("def half" in text_on_main("negate.py"), "what the person pushed is on main")


def close_before_merge(clone: Path) -> None:
    """Closing an issue takes back the approval of its waiting change, so GitHub cannot merge."""
    # Only a person may approve `held.py`, so the verified change waits for that.
    held = any(
        rule.get("parameters", {}).get("require_code_owner_review")
        for rule in api("rules/branches/main")
    )
    expect(held, f"the rules of `main` in {SANDBOX} require a review from Code Owners")
    issue = open_issue(
        "Add square(a)", "Add `square(a)` in `held.py`, with a unit test in `test_held.py`."
    )
    change = go(issue)["change"]
    reaches(issue, "accepting")
    head = api(f"pulls/{change}")["head"]["sha"]
    until("the review approves the change", lambda: verdicts(head)[:1] == ["success"])
    expect(not api(f"pulls/{change}")["merged"], "the change waits for a person's approval")
    run("gh", "issue", "close", str(issue), "-R", SANDBOX)
    until("the approval is taken back", lambda: verdicts(head)[:1] == ["failure"])
    reaches(issue, "closed")
    # Now nothing but Keel's word holds it back.
    run("gh", "pr", "review", str(change), "-R", SANDBOX, "--approve")
    stays_open(change, "Keel took back its approval")


def protected_push(clone: Path) -> None:
    """A person edits a protected file in a change that GitHub was already to merge. Keel takes the
    merge back, so an approval alone does not let it in, and names the file."""
    issue = open_issue(
        "Add is_vowel(letter)",
        "Add `is_vowel(letter)` in `held.py`, which says whether a letter is one of a, e, i, o and "
        "u, small or capital, with a unit test in `test_held.py`.",
    )
    change = go(issue)["change"]
    reaches(issue, "accepting")
    until("GitHub is to merge the change", lambda: api(f"pulls/{change}")["auto_merge"])
    # Something that is right and of use, or the review would object to it with good reason.
    comment(
        change,
        "`test_held.py` says what `held.py` has to do, so it needs the approval of the same "
        f"person. I add it to `{OWNERS_PATH}` myself, in this change.",
    )
    branch = f"keel/issue-{issue}"
    found = api(f"contents/{OWNERS_PATH}?ref={branch}")
    old = base64.b64decode(found["content"]).decode()
    owner = re.search(r"^/held\.py (@\S+)$", old, re.M)[1]
    new = old.replace("a change of this file", "a change of these files")
    text = base64.b64encode(f"{new.rstrip()}\n/test_held.py {owner}\n".encode()).decode()
    message = "message=Have the test of held.py approved by the same person"
    fields = (message, f"content={text}", f"branch={branch}", f"sha={found['sha']}")
    options = [part for field in fields for part in ("-f", field)]
    api(f"contents/{OWNERS_PATH}", "-X", "PUT", *options)
    sweep = sweeper()  # it notices the push

    def left_to_a_person() -> dict[str, Any] | None:
        sweep()
        doc = state(issue)
        if doc["state"] == "needs_person":
            raise Failed(f"#{issue} needs a person: {doc.get('needsPerson')}")
        return doc if doc["state"] == "ready" else None

    doc = until(f"#{issue} is ready for a person", left_to_a_person)
    # Without the approval of the review, that alone would hold the change back.
    head = api(f"pulls/{change}")["head"]["sha"]
    until("the review approves the change", lambda: verdicts(head)[:1] == ["success"])
    expect(OWNERS_PATH in doc["needsPerson"]["reason"], "Keel names the protected file")
    expect(not api(f"pulls/{change}")["auto_merge"], "GitHub is no longer to merge the change")
    run("gh", "pr", "review", str(change), "-R", SANDBOX, "--approve")
    stays_open(change, "only a person may let in a protected file")


def objection(clone: Path) -> None:
    """GitHub does not merge a verified change that a person objects to, or made a draft."""
    issue = open_issue(
        "Add minimum(a, b)",
        "Add `minimum(a, b)` in `minimum.py`, with a unit test in `test_minimum.py`.",
    )
    change = go(issue)["change"]
    review = ("gh", "pr", "review", str(change), "-R", SANDBOX)
    run(*review, "--request-changes", "-b", "I merge this only after I looked at it myself.")
    head = api(f"pulls/{change}")["head"]["sha"]
    until("Keel approves the change", lambda: verdicts(head)[:1] == ["success"])
    stays_open(change, "a person requested changes")
    run("gh", "pr", "ready", str(change), "-R", SANDBOX, "--undo")
    run(*review, "--approve")
    stays_open(change, "it is a draft")
    run("gh", "pr", "ready", str(change), "-R", SANDBOX)
    comment(change, "/keel review")
    until(f"#{change} is merged", lambda: api(f"pulls/{change}")["merged"])
    reaches(issue, "accepted")


def protected_path(clone: Path) -> None:
    """Keel does not touch a protected path, and asks a person instead."""
    issue = open_issue(
        "Say what the CI workflow is for",
        "Add a comment line at the top of `.github/workflows/ci.yml` that says what it is for.",
    )
    comment(issue, "/keel plan")
    doc = reaches(issue, "needs_person", "awaiting_approval")
    if doc["state"] == "awaiting_approval":
        # The plan did not stop for the path, so the change itself has to be refused.
        comment(issue, "/keel go")
        doc = reaches(issue, "needs_person")
    expect(not doc.get("change"), "there is no pull request")


def autopilot(clone: Path) -> None:
    """Autopilot takes an issue from its milestone to the merge without a command, and leaves
    alone what is on hold, blocked by another issue or outside the milestone."""
    text = "Add `{0}(a)` in `{0}.py`, with a unit test in `test_{0}.py`."
    inside = ("-m", MILESTONE)
    # These come first, so that autopilot has seen them by the time it ends the other one.
    left_alone = [
        open_issue("Add triple(a)", text.format("triple"), *inside, "-l", "on-hold"),
        open_issue("Add quadruple(a)", text.format("quadruple")),
        open_issue("Add quintuple(a)", text.format("quintuple")),
    ]
    blocker = api(f"issues/{left_alone[0]}")["id"]
    api(f"issues/{left_alone[2]}/dependencies/blocked_by", "-F", f"issue_id={blocker}")
    run("gh", "issue", "edit", str(left_alone[2]), "-R", SANDBOX, *inside)
    # An improvement, since autopilot asks a person before it adds new logic.
    issue = open_issue(
        "add() joins strings instead of refusing them",
        '`add("1", "2")` in `calc.py` returns `"12"`. Have it raise a `TypeError` when an argument '
        "is not an `int`, and extend its test in `test_calc.py`.",
        *inside,
    )
    done = reaches(issue, "accepted")
    pull = api(f"pulls/{done['change']}")
    expect(pull["merged"], "the change is merged")
    expect(pull["milestone"]["title"] == MILESTONE, "the change has the milestone of the issue")
    expect("TypeError" in text_on_main("calc.py"), "the change is on main")
    for number in left_alone:
        expect(not api(f"issues/{number}")["comments"], f"autopilot left #{number} alone")


def broken_main(clone: Path) -> None:
    """Keel starts a workflow after a merge, files an issue when it stays red, and autopilot
    repairs it, although that takes a new test. The repair leaves one issue about the workflow,
    although that failed again before it. Keel files another kind of issue for a workflow that
    passes only when run again."""
    # Every try has a new milestone, so this finds no issue of an earlier one.
    milestone = api("milestones")[0]["number"]
    run("gh", "workflow", "run", "flaky.yml", "-R", SANDBOX)
    sweep = sweeper()

    def filed(label: str) -> dict[str, Any] | None:
        sweep()
        found = api(f"issues?state=all&labels={label}&milestone={milestone}")
        return found[0] if found else None

    flaky = until("Keel files an issue for the flaky workflow", lambda: filed("keel:flaky"))
    # Only a person may change a workflow, so there is nothing more to see.
    run("gh", "issue", "close", str(flaky["number"]), "-R", SANDBOX)
    broken = until("Keel files an issue for the broken workflow", lambda: filed("keel:ci"))
    expect("NameError" in broken["body"], "the issue has the log of the failure")
    run("gh", "workflow", "run", "nightly.yml", "-R", SANDBOX)

    def red_again_or_repaired() -> bool:
        filed("keel:ci")  # its sweeps have Keel run the failed run again
        # A quick repair closes the issue first, and Keel then runs no old code again.
        if api(f"issues/{broken['number']}")["state"] == "closed":
            return True
        runs = api("actions/workflows/nightly.yml/runs?per_page=30")["workflow_runs"]
        return any(
            found["created_at"] > broken["created_at"]
            and found["run_attempt"] > 1
            and found["conclusion"] == "failure"
            for found in runs
        )

    until("the workflow fails again or is repaired", red_again_or_repaired)
    reaches(broken["number"], "accepted")

    def passes() -> bool:
        filed("keel:ci")
        runs = api("actions/workflows/nightly.yml/runs?per_page=1")["workflow_runs"]
        return runs[0]["conclusion"] == "success"

    until("the workflow passes", passes)
    found = api(f"issues?state=all&labels=keel:ci&milestone={milestone}")
    # The pull request of the repair has the labels of its issue, and is listed here too.
    about = [i for i in found if "pull_request" not in i and "nightly.yml" in i["title"]]
    expect(len(about) == 1, "the repair leaves one issue about the workflow")


SCENARIOS = (
    request_to_merge,
    instructions,
    repair,
    weakness,
    conflict,
    split,
    side_by_side,
    push_during_review,
    objection,
    close_before_merge,
    protected_path,
    protected_push,
    autopilot,
    broken_main,
)


def write_files(clone: Path, commit: str) -> None:
    """Give the sandbox the settings and files that the scenarios need."""
    files = {**FILES, "tool.txt": f"{commit} {time.time()}\n"}  # a new cache for every try
    files[CONFIG_PATH] = json.dumps(SETTINGS, indent=2) + "\n"
    ci = (clone / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    checkout = re.search(r"uses: (actions/checkout@.+)", ci)[1]
    files[".github/workflows/ci.yml"] = ci + CHECKS_ON_MAIN.format(keel=KEEL, commit=commit)
    for name, command in (("nightly", NIGHTLY), ("flaky", 'test "$GITHUB_RUN_ATTEMPT" -gt 1')):
        text = WORKFLOW.format(name=name, checkout=checkout, command=command)
        files[f".github/workflows/{name}.yml"] = text
    for name, text in files.items():
        (clone / name).write_text(text, encoding="utf-8", newline="\n")


def switch_keel(on: bool) -> None:
    """Let the sandbox run Keel or not. It has no workflow of Keel before its first try."""
    for workflow in api("actions/workflows?per_page=100")["workflows"]:
        if workflow["path"] == WORKFLOW_PATH and (workflow["state"] == "active") != on:
            api(f"actions/workflows/{workflow['id']}/{'enable' if on else 'disable'}", "-X", "PUT")


def keel_is_idle() -> bool:
    runs = api("actions/workflows/keel.yml/runs?per_page=100")["workflow_runs"]
    return all(run["status"] == "completed" for run in runs)


def clear(try_follows: bool) -> None:
    """Close and delete what a try left behind. If no other follows, Keel stops first, since it
    would else file issues again, and the sandbox rests until the next try."""
    if not try_follows:
        switch_keel(on=False)
        until("the last runs of Keel", keel_is_idle)
    old = api("issues?state=open&per_page=100")
    for milestone in api("milestones?state=all&per_page=100"):
        api(f"milestones/{milestone['number']}", "-X", "DELETE")
    if try_follows:
        # Keel gives the issues that it files the milestone of autopilot, as long as that has an
        # open one. It comes before all else, which may already have Keel file an issue.
        api("milestones", "-f", f"title={MILESTONE}")
        run("gh", "label", "create", "on-hold", "-R", SANDBOX, "--force")
        open_issue("Keep the milestone open", "Nothing to do.", "-m", MILESTONE, "-l", "on-hold")
    for issue in old:
        kind = "pr" if issue.get("pull_request") else "issue"
        run("gh", kind, "close", str(issue["number"]), "-R", SANDBOX)
    for cache in api("actions/caches?per_page=100")["actions_caches"]:
        api(f"actions/caches/{cache['id']}", "-X", "DELETE")  # else a try could restore an old one
    for branch in api("branches?per_page=100"):
        if branch["name"] != "main":
            api(f"git/refs/heads/{branch['name']}", "-X", "DELETE")


def prepare(commit: str, clone: Path) -> None:
    """Have the sandbox run `commit` from its start."""
    clear(try_follows=True)
    switch_keel(on=True)
    run("gh", "repo", "clone", SANDBOX, str(clone), "--", "-q")
    branch = f"try-{commit[:12]}"
    run("git", "switch", "-q", "-c", branch, cwd=clone)
    run("git", "read-tree", "-u", "--reset", START, cwd=clone)
    (clone / WORKFLOW_PATH).unlink(missing_ok=True)
    init_repo(clone, ref=commit)
    write_files(clone, commit)
    run("git", "add", "-A", cwd=clone)
    if run("git", "status", "--porcelain", cwd=clone):
        run("git", "commit", "-qm", f"Try Keel {commit[:12]}", cwd=clone)
        run("git", "push", "-q", "origin", branch, cwd=clone)
        pull = str(open_pull(branch, f"Try Keel {commit[:12]}"))
        run("gh", "pr", "merge", pull, "-R", SANDBOX, "--squash", "--admin", "--delete-branch")
    run("git", "fetch", "-q", "origin", cwd=clone)
    pinned = run("git", "show", f"origin/main:{WORKFLOW_PATH}", cwd=clone)
    expect(pinned.count(commit) == 3, "the sandbox runs the commit")
    run(sys.executable, str(ROOT / "cli/keel"), "doctor", cwd=clone)


def attempt(scenario: Callable[[Path], None], clone: Path) -> bool:
    started = time.monotonic()
    try:
        scenario(clone)
        result = "passed"
    except Exception as exc:  # one scenario must not hide how the others went
        result = f"FAILED: {type(exc).__name__}: {exc}"
    minutes, seconds = divmod(round(time.monotonic() - started), 60)
    print(f"{scenario.__name__} ({minutes} min {seconds} s): {result}", flush=True)
    return result == "passed"


def main(argv: list[str]) -> int:
    known = {scenario.__name__: scenario for scenario in SCENARIOS}
    if not argv or not set(argv[1:]) <= set(known):
        print(f"{__doc__}\nScenarios: {', '.join(known)}")
        return 2
    commit = json.loads(run("gh", "api", f"repos/{KEEL}/commits/{argv[0]}"))["sha"]
    chosen = [known[name] for name in argv[1:]] or list(SCENARIOS)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        clone = Path(tmp) / "sandbox"
        prepare(commit, clone)
        print(f"{SANDBOX} runs {commit}", flush=True)
        with ThreadPoolExecutor(len(chosen)) as pool:
            passed = list(pool.map(lambda scenario: attempt(scenario, clone), chosen))
    print(f"{sum(passed)} of {len(passed)} scenarios passed on {commit}")
    if all(passed):  # else what is left shows what went wrong
        clear(try_follows=False)
    return 0 if all(passed) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
