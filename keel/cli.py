"""CLI entrypoints for the commands of a person and for pipeline jobs."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

from . import __version__, python_error, python_supported
from .agent import format_summary, install_runtime, run_stage
from .checks import (
    DEFAULT_GROUP,
    check_jobs,
    read_results,
    run_checks,
    run_setup,
)
from .config import ConfigError, agent_secret_names, load, wrong_version
from .context import build_context
from .doctor import FAIL, doctor
from .engine.decide import ACTIVE
from .github import GitHub, app_login
from .gitutil import GitError, changed_paths, git, has_ref
from .local import LOCAL_COMMANDS, LocalError, LocalHost
from .runner import (
    cache_key,
    parse_command,
    parse_issue_from_branch,
    publish_stage,
    report_round,
    route_event,
    run_sweep,
    start_command,
)
from .scaffold import init_repo
from .state import ROOM
from .status import collect_status
from .textutil import print_inert


def _gh() -> GitHub:
    return GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])


def _local_gh() -> GitHub:
    """A client for a person's machine: the repository and the login that `gh` uses, unless
    the environment names them."""

    def ask(*args: str) -> str:
        try:
            proc = subprocess.run(
                ["gh", *args], encoding="utf-8", stdout=subprocess.PIPE, check=True
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ConfigError(
                "install the GitHub CLI and run `gh auth login`, or set GITHUB_REPOSITORY and "
                f"GITHUB_TOKEN ({exc})"
            ) from exc
        return proc.stdout.strip()

    repository = os.environ.get("GITHUB_REPOSITORY") or ask(
        "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"
    )
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ask("auth", "token")
    return GitHub(repository, token)


def _read_json(path: str | None) -> dict:
    if not path or not Path(path).is_file():
        return {}
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write_outputs(values: dict[str, object]) -> bool:
    """Set the step's outputs, when it runs in GitHub Actions. Each value sits between random
    delimiters: a note may hold line breaks, and none may set another output."""
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return False
    with open(path, "a", encoding="utf-8") as fh:
        for name, value in values.items():
            mark = f"keel_{secrets.token_hex(16)}"
            fh.write(f"{name}<<{mark}\n{value}\n{mark}\n")
    return True


def _may_command(event: dict) -> bool:
    """Whether a comment is a command by a person who can write here. An association such as
    MEMBER does not say that its holder can."""
    comment = event.get("comment") or {}
    user = comment.get("user") or {}
    return bool(
        user.get("type") != "Bot"
        and user.get("login")
        and parse_command(comment.get("body") or "")
        and _gh().can_write(user["login"])
    )


def _pull_number(event: dict) -> int | None:
    """The pull request that an event is about, whether a comment or a dispatch names it."""
    issue = event.get("issue") or {}
    if "pull_request" in issue:
        return issue["number"]
    number = (event.get("inputs") or {}).get("number")
    if number and "pull_request" in _gh().issue(int(number)):
        return int(number)
    return None


def _pull_branch(number: int) -> str | None:
    """The head branch of a pull request, or None when it is in a fork, where Keel can
    neither push nor trust the name."""
    head = _gh().pull(number).get("head") or {}
    repository = (head.get("repo") or {}).get("full_name") or ""
    same = repository.lower() == os.environ["GITHUB_REPOSITORY"].lower()
    return head.get("ref") if same else None


def _cmd_init(args: argparse.Namespace) -> int:
    written = init_repo(Path.cwd(), ref=args.ref, force=args.force)
    if written:
        for path in written:
            print(f"wrote {path}")
    else:
        print("already initialized (use --force to overwrite)")
    return 0


def _cmd_doctor(_args: argparse.Namespace) -> int:
    findings = doctor(Path.cwd(), _local_gh)
    for level, message in findings:
        print(f"[{level}] {message}")
    return 1 if any(level == FAIL for level, _ in findings) else 0


def _cmd_status(args: argparse.Namespace) -> int:
    data = collect_status(_local_gh(), load(Path.cwd()))
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    print(f"Open issues tracked: {len(data['issues'])}")
    for row in data["issues"]:
        extra = f" pr=#{row['pr']}" if row["pr"] else ""
        hold = " [hold]" if row["hold"] else ""
        print(f"  #{row['number']} [{row['state']}]{extra}{hold} {row['title']}")
    if data["needs_person"]:
        print("\nNeeds a person:")
        for np in data["needs_person"]:
            print(f"  #{np['number']}: {np.get('reason', '')} -> {np.get('step', '')}")
    ap = data["autopilot"]
    state = "enabled" if ap["enabled"] else "disabled"
    print(f"\nAutopilot: {state} (max_parallel={ap['max_parallel']})")
    for step in data["next"]:
        what = step.get("command") or step["event"]["type"]
        print(f"  next sweep: {what} #{step['number']} ({step['reason']})")
    return 0


def _cmd_local(args: argparse.Namespace) -> int:
    host = LocalHost(Path.cwd())
    if args.command == "result":
        host.result(Path(args.text))
    elif args.command == "check":
        host.check(review=args.review)
    elif args.command == "handover":
        print(host.hand_over())
        return 0
    elif args.command == "close":
        host.close()
    elif args.command == "status":
        host.notice()
    else:
        host.command(args.command, args.text, args.title, args.request, args.base)
    print(json.dumps(host.told(), indent=2, ensure_ascii=False))
    return 0


def _cmd_item(_args: argparse.Namespace) -> int:
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    event = _read_json(event_path)
    if "comment" in event and not _may_command(event):
        # Its run does nothing, so it must not replace one that waits for the item: GitHub
        # keeps only the latest waiting run of a concurrency group.
        _write_outputs({"item": f"comment-{event['comment']['id']}"})
        return 0
    number = ""
    if "issue" in event:
        number = str(event["issue"].get("number", ""))
    elif "pull_request" in event:
        number = str(event["pull_request"].get("number", ""))
    elif "inputs" in event and event["inputs"].get("number"):
        number = str(event["inputs"]["number"])
    pull = _pull_number(event)
    if pull:
        # An issue and its Keel pull request are one item, so that their runs never overlap.
        number = str(parse_issue_from_branch(_pull_branch(pull)) or pull)
    if not _write_outputs({"item": number}):
        print(number)
    return 0


def _cmd_route(_args: argparse.Namespace) -> int:
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    event = _read_json(os.environ.get("GITHUB_EVENT_PATH"))
    cfg = load(Path.cwd())
    if not app_login(cfg):
        raise ConfigError(
            "hosts.github.app is not set, so Keel cannot tell its own comments from another app's"
        )
    if wrong_version(cfg):
        print(f"::warning::{wrong_version(cfg)}", file=sys.stderr)
    has_write = event_name == "issue_comment" and _may_command(event)
    pr_head, pull = None, None
    if has_write or event_name == "workflow_dispatch":
        pull = _pull_number(event)
        pr_head = _pull_branch(pull) if pull else None
    if pull and not pr_head:
        result = {"action": "skip", "reason": "the pull request comes from a fork"}
    else:
        result = route_event(event_name, event, cfg, has_write_access=has_write, pr_head=pr_head)
    cmd = result.get("command", "")
    agent_stage = (cmd,) if cmd in ("plan", "fix") else ("implement",)
    print(json.dumps(result))
    _write_outputs(
        {
            "action": result.get("action", "skip"),
            "command": cmd,
            "number": result.get("number") or "",
            "branch": result.get("branch") or "",
            "comment_id": result.get("comment_id") or "",
            "note": result.get("note", ""),
            "auto": str(bool(result.get("auto"))).lower(),
            "agent_env_names": json.dumps(agent_secret_names(cfg, agent_stage)),
            "check_jobs": json.dumps(
                [{"group": group, "runner": runner} for group, runner in check_jobs(cfg).items()]
            ),
            "review_env_names": json.dumps(agent_secret_names(cfg, ("review",))),
        }
    )
    return 0


def _cmd_start(args: argparse.Namespace) -> int:
    cfg = load(Path.cwd())
    gh = _gh()
    comment_id = int(args.comment_id) if args.comment_id else None
    auto = args.auto == "true"
    # This run may have waited in the queue, so its own clock does not say when a person asked.
    event = _read_json(os.environ.get("GITHUB_EVENT_PATH"))
    given = (event.get("comment") or {}).get("created_at")
    if not given and not auto:
        given = gh.run(int(os.environ["GITHUB_RUN_ID"]))["created_at"]
    decision = start_command(
        gh,
        cfg,
        args.issue,
        args.command,
        note=args.note,
        comment_id=comment_id,
        run_url=args.run_url or None,
        branch=args.branch,
        auto=auto,
        given=given,
    )
    # A command that the item no longer waits for runs nothing.
    doc = decision["state"]
    active = doc["state"] in ACTIVE
    _write_outputs({"proceed": str(active).lower(), "version": doc.get("version") or ""})
    print(json.dumps(decision, indent=2))
    return 0


def _cmd_context(args: argparse.Namespace) -> int:
    cfg = load(Path(args.workdir))
    checks_payload = read_results(cfg, Path(args.checks)) if args.checks else None
    ctx = build_context(
        _gh(), cfg, args.issue, args.stage, note=args.note, checks_payload=checks_payload
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(ctx, indent=2), encoding="utf-8")
    return 0


def _cmd_install_runtime(args: argparse.Namespace) -> int:
    cfg = load(Path(args.workdir))
    bin_dir = install_runtime(args.stage, cfg)
    gh_path = os.environ.get("GITHUB_PATH")
    if gh_path:
        with open(gh_path, "a", encoding="utf-8") as fh:
            fh.write(f"{bin_dir}\n")
    print(f"installed runtime into {bin_dir}")
    return 0


def _cmd_agent(args: argparse.Namespace) -> int:
    cfg = load(Path(args.workdir))
    ctx = _read_json(args.context)
    ctx.setdefault("checks", cfg.get("checks") or [])
    ctx.setdefault("protected_paths", cfg.get("protected_paths") or [])
    payload = run_stage(
        args.stage,
        cfg,
        ctx,
        Path(args.workdir),
        Path(args.out),
        branch=args.branch,
        base=args.base,
        room=ROOM,
    )
    print(json.dumps(payload, indent=2))
    page = os.environ.get("GITHUB_STEP_SUMMARY")
    if page:
        with open(page, "a", encoding="utf-8") as fh:
            fh.write(format_summary(payload))
    return 0 if "error" not in payload else 1


def _cmd_publish(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir) if args.workdir else None
    cfg = load(workdir or Path.cwd())
    agent_payload = _read_json(args.result)
    patch = Path(args.patch) if args.patch else None
    res = publish_stage(
        _gh(),
        cfg,
        args.issue,
        agent_payload,
        patch_file=patch,
        workdir=workdir,
        base=args.base,
        workflow=args.workflow,
        ref=args.ref,
        push=args.push,
        token=os.environ.get("GITHUB_TOKEN"),
        branch=args.branch,
    )
    # Only a round that has something to check goes on to the checks and the review.
    doc = res["state"]
    proceed = str(doc["state"] == "checking").lower()
    _write_outputs({"proceed": proceed, "version": doc.get("version") or ""})
    print(json.dumps(res, indent=2))
    return 0


def _print_check(check: dict) -> None:
    """Show in the run log how a check ended and all that it said."""
    ended = "passed" if check["passed"] else f"failed (exit {check.get('exit_code', '?')})"
    if check.get("skipped"):
        ended = "skipped"
    said = check.get("output")
    print_inert(f"{check['name']}: {ended}" + (f"\n{said}" if said else ""))


def _cmd_verify(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir)
    cfg = load(workdir)
    setup_res = run_setup(cfg, workdir, args.group)
    if not setup_res["passed"]:
        payload = {"passed": False, "checks": [setup_res]}
    else:
        changed, fork = None, ""
        if args.base and has_ref(workdir, f"refs/remotes/origin/{args.base}"):
            fork = git(workdir, "merge-base", "HEAD", f"origin/{args.base}").strip()
            changed = sorted(changed_paths(workdir, fork, "HEAD"))
        payload = run_checks(cfg, workdir, changed, group=args.group, base_sha=fork)
    payload["version"] = git(workdir, "rev-parse", "HEAD").strip()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{args.group}.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    # The failed ones last: who reads the end of a log, as `watch` does, finds them there.
    for check in sorted(payload["checks"], key=lambda check: not check["passed"]):
        _print_check(check)
    return 0 if payload["passed"] else 1


def _cmd_cache(args: argparse.Namespace) -> int:
    cfg = load(Path(args.workdir))
    key = cache_key(cfg, Path(args.workdir))
    paths = cfg["hosts"]["github"]["cache"]["paths"] if key else []
    found = {"key": key, "paths": "\n".join(paths)}
    if not _write_outputs(found):
        print(json.dumps(found, indent=2))
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    cfg = load(Path.cwd())
    checks_payload = read_results(cfg, Path(args.checks))
    review_payload = _read_json(args.review) if args.review else None
    decision = report_round(
        _gh(),
        cfg,
        args.issue,
        checks_payload,
        review_payload=review_payload,
        workflow=args.workflow,
        ref=args.ref,
        failed_job=args.failed_job or None,
    )
    print(json.dumps(decision, indent=2))
    return 0


def _cmd_sweep(args: argparse.Namespace) -> int:
    cfg = load(Path.cwd())
    planned = run_sweep(_gh(), cfg, workflow=args.workflow, ref=args.ref)
    print(json.dumps({"dispatched": planned}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="keel", description="Keel CLI")
    parser.add_argument("--version", action="version", version=f"keel {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize .keel/config.json and workflow")
    p_init.add_argument("--ref", default=None, help="Keel workflow ref/tag")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing files")
    p_init.set_defaults(func=_cmd_init)

    p_doc = sub.add_parser("doctor", help="Say what GitHub, the repository or this machine lacks")
    p_doc.set_defaults(func=_cmd_doctor)

    p_status = sub.add_parser("status", help="Show current Keel status")
    p_status.add_argument("--json", action="store_true", help="Output JSON")
    p_status.set_defaults(func=_cmd_status)

    p_local = sub.add_parser("local", help="Take a change on this machine through the process")
    p_local.add_argument(
        "command", choices=(*LOCAL_COMMANDS, "result", "check", "handover", "status", "close")
    )
    p_local.add_argument("text", nargs="?", default="", help="A note, or the file of a result")
    p_local.add_argument("--title", default="", help="Start a new item")
    p_local.add_argument("--request", default="", help="What the new item asks for, in full")
    p_local.add_argument("--base", default="HEAD", help="The commit that the change starts from")
    p_local.add_argument("--review", action="store_true", help="Review here though a gate does")
    p_local.set_defaults(func=_cmd_local)

    p_item = sub.add_parser("item", help="Output the concurrency item id for a GitHub event")
    p_item.set_defaults(func=_cmd_item)

    p_route = sub.add_parser("route", help="Route a GitHub event (pipeline job)")
    p_route.set_defaults(func=_cmd_route)

    p_start = sub.add_parser("start", help="Record command start in Keel state and react")
    p_start.add_argument("--issue", required=True, type=int)
    p_start.add_argument(
        "--command", required=True, choices=("plan", "go", "fix", "review", "split")
    )
    p_start.add_argument("--note", default="")
    p_start.add_argument("--comment-id", default="")
    p_start.add_argument("--run-url", default="")
    p_start.add_argument("--branch", default="")
    p_start.add_argument("--auto", default="false")
    p_start.set_defaults(func=_cmd_start)

    p_ctx = sub.add_parser("context", help="Fetch prompt context JSON from GitHub API")
    p_ctx.add_argument("--issue", required=True, type=int)
    p_ctx.add_argument("--stage", required=True, choices=("plan", "implement", "fix", "review"))
    p_ctx.add_argument("--workdir", default=".")
    p_ctx.add_argument("--note", default="")
    p_ctx.add_argument("--checks", default=None)
    p_ctx.add_argument("--out", required=True)
    p_ctx.set_defaults(func=_cmd_context)

    p_inst = sub.add_parser("install-runtime", help="Install pinned agent CLI for a stage")
    p_inst.add_argument("--stage", required=True, choices=("plan", "implement", "fix", "review"))
    p_inst.add_argument("--workdir", default=".")
    p_inst.set_defaults(func=_cmd_install_runtime)

    p_agent = sub.add_parser("agent", help="Run an agent stage (plan/implement/fix/review)")
    p_agent.add_argument("--stage", required=True, choices=("plan", "implement", "fix", "review"))
    p_agent.add_argument("--context", required=True)
    p_agent.add_argument("--workdir", default=".")
    p_agent.add_argument("--out", required=True)
    p_agent.add_argument("--branch", default="", help="Branch with the work so far")
    p_agent.add_argument("--base", default="", help="Branch to merge when it conflicts")
    p_agent.set_defaults(func=_cmd_agent)

    p_pub = sub.add_parser("publish", help="Publish plan or apply patch and open PR")
    p_pub.add_argument("--issue", required=True, type=int)
    p_pub.add_argument("--result", required=True)
    p_pub.add_argument("--patch", default=None)
    p_pub.add_argument("--workdir", default=None)
    p_pub.add_argument("--base", default="main")
    p_pub.add_argument("--workflow", default="keel.yml")
    p_pub.add_argument("--ref", default="main")
    p_pub.add_argument("--push", action="store_true", help="Push committed branch to origin")
    p_pub.add_argument("--branch", default="", help="Branch to commit to")
    p_pub.set_defaults(func=_cmd_publish)

    p_ver = sub.add_parser("verify", help="Run setup and project checks")
    p_ver.add_argument("--workdir", default=".")
    p_ver.add_argument("--base", default="", help="Skip checks this branch's changes cannot affect")
    p_ver.add_argument("--group", default=DEFAULT_GROUP, help="The checks to run")
    p_ver.add_argument("--out", required=True)
    p_ver.set_defaults(func=_cmd_verify)

    p_cache = sub.add_parser("cache", help="Output the key and the paths of `cache`")
    p_cache.add_argument("--workdir", default=".")
    p_cache.set_defaults(func=_cmd_cache)

    p_rep = sub.add_parser("report", help="Post review/statuses and apply engine decision")
    p_rep.add_argument("--issue", required=True, type=int)
    p_rep.add_argument("--checks", required=True)
    p_rep.add_argument("--review", default=None)
    p_rep.add_argument("--workflow", default="keel.yml")
    p_rep.add_argument("--ref", default="main")
    p_rep.add_argument("--failed-job", default="")
    p_rep.set_defaults(func=_cmd_report)

    p_sweep = sub.add_parser("sweep", help="Run the thin sweep (pipeline job)")
    p_sweep.add_argument("--workflow", default="keel.yml")
    p_sweep.add_argument("--ref", default="main")
    p_sweep.set_defaults(func=_cmd_sweep)
    return parser


def main(argv: list[str] | None = None) -> int:
    if not python_supported(sys.version_info):
        print(python_error(sys.version_info), file=sys.stderr)
        return 2
    for stream in (sys.stdout, sys.stderr):
        # Windows may default to a code page that cannot print every issue title.
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ConfigError, LocalError, GitError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
