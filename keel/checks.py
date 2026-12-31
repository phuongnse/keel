"""Run project `setup` and `checks` commands safely and collect structured results."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import RUNNERS
from .globs import unaffected
from .redact import Redactor
from .runtimes import secret_names
from .shell import ShellError, run_bash

# The job of the checks that name no `group`.
DEFAULT_GROUP = "checks"


def _shards(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """The checks, each with its `group`, and each shard as a check of its own."""
    found = []
    for check in cfg.get("checks") or []:
        count = check.get("shards", 0)
        for k in range(1, count + 1):
            name = f"{check['name']}-{k}"
            found.append({**check, "name": name, "group": name, "shard": f"{k}/{count}"})
        if not count:
            found.append({"group": DEFAULT_GROUP, **check})
    return found


def _on(name: str, system: str) -> str:
    """`name` as it runs on `system`. Linux is where a check runs that names no system, so only
    the others show."""
    return name if system == "linux" else f"{name} ({system})"


def expand(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """The checks as they run: each shard, and each of its `systems`, is a check of its own."""
    found = []
    for check in _shards(cfg):
        for system in check.get("systems", ["linux"]):
            names = {key: _on(check[key], system) for key in ("name", "group")}
            found.append({**check, **names, "system": system})
    return found


def check_jobs(cfg: dict[str, Any]) -> dict[str, str]:
    """The jobs that run the checks: each group with its runner. Without any check, one job still
    runs `setup`."""
    found = {check["group"]: RUNNERS[check["system"]] for check in expand(cfg)}
    return found or {DEFAULT_GROUP: RUNNERS["linux"]}


def this_system() -> str:
    """The system of this machine, as `systems` names it."""
    return {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")


def _runs_here(check: dict[str, Any]) -> bool:
    """Whether a check can run on this machine. One that names no system runs on any."""
    return "systems" not in check or check["system"] == this_system()


def left_out(cfg: dict[str, Any]) -> list[str]:
    """The checks that need another system than this machine has."""
    return [check["name"] for check in expand(cfg) if not _runs_here(check)]


def _said(stdout: str | None, stderr: str | None) -> str:
    """All that a command said, without secrets."""
    combined = (stdout or "") + ("\n" + stderr if stderr else "")
    return Redactor()(combined.strip())


def run_command(
    command: str, cwd: Path, timeout_minutes: int, extra: dict[str, str] | None = None
) -> dict[str, Any]:
    """The result of one of the project's own commands, which gets none of Keel's secrets."""
    hidden = secret_names()
    env = {k: v for k, v in os.environ.items() if not k.startswith("KEEL_") and k not in hidden}
    try:
        proc = run_bash(command, cwd, {**env, **(extra or {})}, timeout_minutes * 60)
        return {
            "passed": proc.returncode == 0,
            "exit_code": proc.returncode,
            "output": _said(proc.stdout, proc.stderr),
        }
    except ShellError as exc:
        return {"passed": False, "exit_code": 127, "output": str(exc)}
    except subprocess.TimeoutExpired as exc:
        ended = f"Timed out after {timeout_minutes} minute(s)."
        output = f"{_said(exc.output, exc.stderr)}\n{ended}".lstrip()
        return {"passed": False, "exit_code": 124, "output": output}


def run_setup(cfg: dict[str, Any], cwd: Path, group: str = DEFAULT_GROUP) -> dict[str, Any]:
    """The result of `setup` in the job of `group`, in the shape of a check."""
    systems = {check["group"]: check["system"] for check in expand(cfg)}
    name = _on("setup", systems.get(group, "linux"))
    for cmd in cfg.get("setup") or []:
        res = run_command(cmd, cwd, 15)
        if not res["passed"]:
            return {"name": name, "run": cmd, **res}
    return {"name": name, "passed": True}


def run_checks(
    cfg: dict[str, Any],
    cwd: Path,
    changed_files: list[str] | None = None,
    group: str | None = None,
    base_sha: str = "",
    slow: bool = True,
) -> dict[str, Any]:
    """Run the checks of `group`, or all that this machine can run, but those whose
    `unaffected_by` covers every changed file, and the slow ones only with `slow`."""
    results = []
    for check in expand(cfg):
        wanted = check["group"] == group if group else _runs_here(check)
        if not wanted or check.get("slow") and not slow:
            continue
        patterns = check.get("unaffected_by")
        if patterns and changed_files and unaffected(changed_files, patterns):
            results.append({"name": check["name"], "passed": True, "skipped": True})
            continue
        extra = {"KEEL_SHARD": check.get("shard", ""), "KEEL_BASE_SHA": base_sha}
        extra = {name: value for name, value in extra.items() if value}
        res = run_command(check["run"], cwd, check.get("timeout_minutes", 15), extra)
        results.append({"name": check["name"], "run": check["run"], **res})
    return {"passed": all(res["passed"] for res in results), "checks": results}


def read_results(cfg: dict[str, Any], folder: Path) -> dict[str, Any]:
    """The results that the jobs of all groups left in `folder`, as one. A job that left none
    failed: its checks did not pass, and `error` names it, since nobody knows what it looked at."""
    found: dict[str, dict[str, Any]] = {}
    versions, lost = set(), []
    for group in check_jobs(cfg):
        path = folder / f"{group}.json"
        if path.is_file():
            payload = json.loads(path.read_text(encoding="utf-8"))
            results = payload["checks"]
            versions.add(payload.get("version"))
        else:
            lost.append(f"`{group}`")
            ended = "The job of these checks ended without a result; see the run log."
            results = [{"name": group, "passed": False, "output": ended}]
            versions.add(None)
        for res in results:
            # Every job runs `setup`, so it can fail in each of them on one system.
            found.setdefault(res["name"], res)
    checks = list(found.values())
    # The one version that every job looked at.
    version = versions.pop() if len(versions) == 1 else None
    return {
        "passed": all(res["passed"] for res in checks),
        "checks": checks,
        "version": version,
        **({"error": f"No result came from the job {', '.join(lost)}"} if lost else {}),
    }
