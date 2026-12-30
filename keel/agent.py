"""Run one agent session via the configured Runtime, validate output, and capture a git patch."""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from .checks import run_setup
from .config import stage_settings
from .engine.prompts import output_schema, reviewed_before
from .gitutil import GitError, git, has_ref, is_ancestor, merge_tree, names
from .program import call_engine
from .redact import Redactor
from .runtimes import RUNTIMES, unpack_secrets
from .runtimes.base import Event, Spec
from .schema import problems
from .shell import run_program
from .textutil import clip, model_names, too_long

# The most characters of one command or error that the run log shows.
LOG_LIMIT = 500
# The stages whose results Keel keeps in the state: the field that keeps it, what of the result
# goes there (None is all of it), and how an agent is told of that.
KEPT = {
    "plan": ("plan", None, "whole result"),
    "review": ("lastFindings", "findings", "`findings`"),
}


def install_runtime(stage: str, cfg: dict[str, Any]) -> Path:
    """Install the pinned CLI runtime for `stage` and return its bin directory."""
    settings = stage_settings(cfg, stage)
    runtime = RUNTIMES[settings["agent"]["runtime"]]
    commands, bin_dir = runtime.install()
    for cmd in commands:
        subprocess.run(cmd, check=True)
    return bin_dir


def program_path() -> str:
    """The PATH with the folder where the agents' own installers put them."""
    path, local_bin = os.environ.get("PATH", ""), str(Path.home() / ".local" / "bin")
    return path if local_bin in path.split(os.pathsep) else f"{local_bin}{os.pathsep}{path}"


def checkout_work(workdir: Path, branch: str) -> None:
    """Check out the work so far, when `branch` exists."""
    if branch and has_ref(workdir, f"refs/remotes/origin/{branch}"):
        git(workdir, "checkout", "-q", "-B", branch, f"refs/remotes/origin/{branch}")


def prepare_project(cfg: dict[str, Any], workdir: Path) -> str:
    """Run `setup`, so that the agent can run the checks, and keep what it leaves behind out
    of the patch. Returns what to tell the agent when it failed, which may be what it has to
    fix."""
    if not cfg.get("setup"):
        return ""
    res = run_setup(cfg, workdir)
    git(workdir, "reset", "-q", "--hard")
    left = names(git(workdir, "ls-files", "-o", "--directory", "--exclude-standard", "-z"))
    exclude = workdir / git(workdir, "rev-parse", "--git-path", "info/exclude").strip()
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with open(exclude, "a", encoding="utf-8", newline="\n") as fh:
        for name in left:
            fh.write("\n/" + re.sub(r"([\\*?\[ ])", r"\\\1", name))
        fh.write("\n")
    if res["passed"]:
        return ""
    return f"The project's setup failed (`{res['run']}`):\n{res['output']}"


def start_merge(workdir: Path, base: str) -> tuple[str | None, list[str]]:
    """If the checkout conflicts with `base`, start to merge `base`, which leaves conflict
    markers for the agent to resolve. Returns the merged commit and the conflicted files, or
    (None, [])."""
    if not base or not has_ref(workdir, f"refs/remotes/origin/{base}"):
        return None, []
    theirs = git(workdir, "rev-parse", f"refs/remotes/origin/{base}").strip()
    _, conflicted = merge_tree(workdir, "HEAD", theirs)
    if not conflicted:
        return None, []
    identity = ("-c", "user.name=keel", "-c", "user.email=keel@localhost")
    git(workdir, *identity, "merge", "--no-commit", "--no-ff", theirs, ok=(0, 1))
    return theirs, conflicted


def merged_by_agent(workdir: Path, base: str, since: str) -> str | None:
    """The commit of `base` that the agent brought in after `since`, by a merge or a rebase that
    is done or in progress. Without it, all that `base` brought would count as the agent's work."""
    theirs = f"refs/remotes/origin/{base}"
    if not base or not has_ref(workdir, theirs):
        return None
    in_progress = git(workdir, "rev-parse", "-q", "--verify", "MERGE_HEAD", ok=(0, 1)).strip()
    for head in filter(None, (in_progress, "HEAD")):
        found = git(workdir, "merge-base", head, theirs, ok=(0, 1)).strip()
        if found and not is_ancestor(workdir, found, since):
            return found
    return None


def unresolved(workdir: Path, files: list[str]) -> list[str]:
    """Those of `files` that still hold a conflict marker."""
    found = []
    for name in files:
        path = workdir / name
        if path.is_file() and any(
            line.startswith(b"<<<<<<< ") for line in path.read_bytes().splitlines()
        ):
            found.append(name)
    return found


def why_unusable(
    stage: str,
    output: Any,
    schema: dict[str, Any],
    workdir: Path,
    conflicted: list[str],
    room: dict[str, int],
) -> str:
    """Why the result of an agent that ended cannot be used, or "". A new check goes here and
    only gives a reason: `run_stage` decides what follows."""
    if output is None:
        return "Agent returned no structured output"
    found = problems(output, schema)
    if found:
        return "Agent output failed schema validation: " + "; ".join(found)
    field, key, what = KEPT.get(stage, ("", "", ""))
    if field in room:
        long = too_long(output[key] if key else output, room[field])
        if long:
            return f"Keel cannot keep the {what} at this length: {long}"
    left = unresolved(workdir, conflicted)
    if left and output.get("status") == "done":
        return f"Agent left conflict markers in {', '.join(left)}"
    return ""


def _noted(context: dict[str, Any], text: str) -> dict[str, Any]:
    """`context` with `text` added to what the agent is told in its note."""
    return {**context, "note": f"{context.get('note') or ''}\n\n{text}".strip()}


def save_patch(workdir: Path, patch_file: Path, since: str = "HEAD") -> None:
    """Stage every change and save what changed from `since` as a patch. As bytes:
    decoding would change CRLF line ends and text that is not UTF-8, and the patch would no
    longer apply."""
    git(workdir, "add", "-A")
    patch_file.write_bytes(git(workdir, "diff", "--cached", "--binary", since, binary=True))


def print_event(event: Event, redactor: Redactor) -> None:
    """Show in the run log what the agent said or did. The agent chooses the text, so GitHub
    must not read any of it as a workflow command. The token that ends this is new for each
    event: the agent still runs, and may find an earlier one in the log."""
    if event.kind == "text":
        shown = event.text
    elif event.kind == "tool_call":
        what = event.command or json.dumps(event.input, ensure_ascii=False)
        shown = f"> {event.name}: {clip(what, LOG_LIMIT)}"
    elif event.kind == "tool_result" and event.is_error:
        shown = f"  failed: {clip(event.text, LOG_LIMIT)}"
    else:
        return
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}\n{redactor(shown)}\n::{token}::", flush=True)


def format_summary(payload: dict[str, Any]) -> str:
    """What the page of a run shows of an agent: how it ended and what it used. Why it stopped
    is in the run log."""
    used = payload["used"]
    result = "Stopped" if "error" in payload else "Done"
    if (payload.get("result") or {}).get("status") == "blocked":
        result = "Blocked"
    lines = [f"### Keel {payload['stage']}: {result}", ""]
    lines.append(f"- **Model:** {', '.join(model_names(used['models']))}")
    if "seconds" in used:
        minutes, seconds = divmod(round(used["seconds"]), 60)
        lines.append(f"- **Time:** {minutes} min {seconds} s")
    if used.get("tokens"):
        count = used["tokens"]
        lines.append(
            f"- **Tokens:** {count['input']:,} in ({count['cached']:,} from the cache), "
            f"{count['output']:,} out"
        )
    return "\n".join(lines) + "\n"


def run_stage(
    stage: str,
    cfg: dict[str, Any],
    context: dict[str, Any],
    workdir: Path,
    out_dir: Path,
    program: str | None = None,
    branch: str = "",
    base: str = "",
    room: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Build prompt via isolated engine, launch runtime, validate JSON result, save patch. `room`
    has the bytes that the host can keep of each field of the state, when it has such a limit."""
    unpack_secrets(os.environ)
    redactor = Redactor(os.environ)
    out_dir.mkdir(parents=True, exist_ok=True)

    settings = stage_settings(cfg, stage, context.get("profile"))
    agent_cfg = settings["agent"]
    used: dict[str, Any] = {"models": []}

    def finish(payload: dict[str, Any]) -> dict[str, Any]:
        # The name from the settings only when no run said which model worked.
        used["models"] = used["models"] or [settings["model"]]
        payload = {"stage": stage, **payload, "used": used}
        (out_dir / "result.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return payload

    runtime = RUNTIMES[agent_cfg["runtime"]]
    schema = output_schema(stage, bool(cfg["profiles"]), reviewed_before(context))
    read_only = stage in ("plan", "review")
    since, merged, conflicted = "HEAD", None, []
    if not read_only:
        try:
            checkout_work(workdir, branch)
            trouble = prepare_project(cfg, workdir)
            if trouble:
                context = _noted(context, trouble)
            merged, conflicted = start_merge(workdir, base)
            # The agent may commit by itself, so the patch starts from here, not from HEAD.
            since = git(workdir, "rev-parse", "HEAD").strip()
        except GitError as exc:
            return finish({"error": redactor(str(exc)), "errorKind": "fatal"})
    if merged:
        listed = "\n".join(f"- {name}" for name in conflicted)
        context = _noted(
            context,
            f"A merge of `{base}` is in progress in this checkout. Resolve the conflicts in these "
            "files, keeping what both sides meant, and leave no conflict marker. Do not abort the "
            f"merge.\n{listed}",
        )
    room = room or {}
    field, _, what = KEPT.get(stage, ("", "", ""))
    if field in room:
        context = {**context, "limit": {"what": what, "bytes": room[field]}}

    spec = Spec(
        stage=stage,
        model=settings["model"],
        effort=settings["effort"],
        schema=schema,
    )
    keys = {k: v for k, v in os.environ.items() if k in agent_cfg.values()}
    launch = runtime.launch(agent_cfg, spec, keys, program=program)

    base_env = {k: v for k, v in os.environ.items() if k not in keys}
    env = {**base_env, **launch.env}
    if program is None:
        env["PATH"] = program_path()

    started = time.monotonic()
    limit = settings["timeout_minutes"] * 60

    def attempt(context: dict[str, Any]) -> dict[str, Any]:
        """One run of the agent: its `result`, or why there is none and what kind of failure
        that is."""
        prompt_text = call_engine("prompt", {"stage": stage, "context": context})["prompt"]
        reader = runtime.reader()

        def show(line: str) -> None:
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                return
            for event in reader.events(raw) if isinstance(raw, dict) else ():
                print_event(event, redactor)

        proc = None
        with suppress(subprocess.TimeoutExpired):
            left = limit - (time.monotonic() - started)
            proc = run_program(launch.argv, workdir, env, left, prompt_text, show)
        used["seconds"] = time.monotonic() - started
        if proc is None:
            message = f"Agent timed out after {settings['timeout_minutes']}m"
            return {"error": message, "errorKind": "fatal"}
        outcome = reader.outcome(proc.returncode, proc.stderr)
        if outcome.tokens:
            before = used.get("tokens") or {}
            used["tokens"] = {k: n + before.get(k, 0) for k, n in outcome.tokens.items()}
        for model in map(redactor, outcome.models):
            if model not in used["models"]:
                used["models"].append(model)

        if outcome.limit:
            reset = outcome.limit.get("reset")
            return {
                "error": redactor(outcome.limit.get("message") or "Usage limit reached"),
                "errorKind": "usage_limit",
                "resetAt": reset.isoformat() if reset else None,
            }
        if outcome.error:
            error = redactor(f"{runtime.label} {outcome.error}")
            return {"error": error, "errorKind": outcome.kind}
        reason = why_unusable(stage, outcome.output, schema, workdir, conflicted, room)
        if reason:
            return {"error": redactor(reason), "errorKind": "unusable"}
        return {"result": outcome.output}

    payload = attempt(context)
    if payload.get("errorKind") == "unusable":
        # Waiting does not help here, and neither do more tries: the agent runs exactly once
        # more, told why. The engine asks a person when that result cannot be used either.
        reason = payload["error"]
        print_event(Event("text", text=f"Keel runs the agent once more: {reason}"), redactor)
        again = f"An earlier run of this stage ended, but its result could not be used: {reason}"
        if not read_only:
            again += (
                "\nIts work is still in this checkout, maybe committed. Check it and go on from "
                "there instead of starting over. Your result must describe the work of both runs, "
                "since only its summary tells people what changed."
            )
        payload = attempt(_noted(context, again))
    if "error" in payload:
        return finish(payload)

    payload = {"result": redactor.data(payload["result"])}
    if not read_only:
        merged = merged or merged_by_agent(workdir, base, since)
    if merged:
        payload["mergedBase"] = merged
    if stage == "review":
        payload["diffComplete"] = context.get("diff_complete") is True
        payload["version"] = context.get("version")
    payload = finish(payload)

    if not read_only:
        save_patch(workdir, out_dir / "patch.diff", since)

    return payload
