"""Run project `setup` and `checks` commands safely and collect structured results."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from .gitutil import git, names
from .globs import unaffected
from .redact import Redactor
from .runtimes import secret_names
from .shell import ShellError, run_bash
from .textutil import clip_start, neutralize_workflow_commands

OUTPUT_LIMIT = 8000
# The job of the checks that name no `group`.
DEFAULT_GROUP = "checks"


def expand(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """The checks as they run: each with its `group`, and each shard as a check of its own."""
    found = []
    for check in cfg.get("checks") or []:
        count = check.get("shards", 0)
        for k in range(1, count + 1):
            name = f"{check['name']}-{k}"
            found.append({**check, "name": name, "group": name, "shard": f"{k}/{count}"})
        if not count:
            found.append({"group": DEFAULT_GROUP, **check})
    return found


def check_groups(cfg: dict[str, Any]) -> list[str]:
    """The jobs that run the checks. Without any check, one job still runs `setup`."""
    return list(dict.fromkeys(check["group"] for check in expand(cfg))) or [DEFAULT_GROUP]


def cache_key(cfg: dict[str, Any], workdir: Path) -> str:
    """A key that changes with the content of `cache.key_files`, or "" without a cache."""
    patterns = cfg["cache"]["key_files"]
    if not patterns or not cfg["cache"]["paths"]:
        return ""
    digest = hashlib.sha256()
    for name in sorted(names(git(workdir, "ls-files", "-z"))):
        path = workdir / name
        if path.is_file() and unaffected([name], patterns):
            digest.update(f"{name}\0{path.stat().st_size}\0".encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:32]


def _run_cmd(
    command: str, cwd: Path, timeout_minutes: int, redactor: Redactor, extra: dict[str, str]
) -> dict[str, Any]:
    hidden = secret_names()
    env = {k: v for k, v in os.environ.items() if not k.startswith("KEEL_") and k not in hidden}
    try:
        proc = run_bash(command, cwd, {**env, **extra}, timeout_minutes * 60)
        combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        return {
            "passed": proc.returncode == 0,
            "exit_code": proc.returncode,
            "output": neutralize_workflow_commands(
                clip_start(redactor(combined.strip()), OUTPUT_LIMIT)
            ),
        }
    except ShellError as exc:
        return {"passed": False, "exit_code": 127, "output": str(exc)}
    except subprocess.TimeoutExpired:
        return {
            "passed": False,
            "exit_code": 124,
            "output": f"Timed out after {timeout_minutes} minute(s).",
        }


def run_setup(cfg: dict[str, Any], cwd: Path) -> dict[str, Any]:
    """The result of `setup`, in the shape of a check."""
    for cmd in cfg.get("setup") or []:
        res = _run_cmd(cmd, cwd, 15, Redactor(), {})
        if not res["passed"]:
            return {"name": "setup", "run": cmd, **res}
    return {"name": "setup", "passed": True}


def run_checks(
    cfg: dict[str, Any],
    cwd: Path,
    changed_files: list[str] | None = None,
    group: str | None = None,
    base_sha: str = "",
) -> dict[str, Any]:
    """Run the checks of `group`, or all of them, but those whose `unaffected_by` covers
    every changed file."""
    results = []
    for check in expand(cfg):
        if group and check["group"] != group:
            continue
        patterns = check.get("unaffected_by")
        if patterns and changed_files and unaffected(changed_files, patterns):
            results.append({"name": check["name"], "passed": True, "skipped": True})
            continue
        extra = {"KEEL_SHARD": check.get("shard", ""), "KEEL_BASE_SHA": base_sha}
        extra = {name: value for name, value in extra.items() if value}
        res = _run_cmd(check["run"], cwd, check.get("timeout_minutes", 15), Redactor(), extra)
        results.append({"name": check["name"], "run": check["run"], **res})
    return {"passed": all(res["passed"] for res in results), "checks": results}


def read_results(cfg: dict[str, Any], folder: Path) -> dict[str, Any]:
    """The results that the jobs of all groups left in `folder`, as one. A job that left none
    failed: its checks did not pass."""
    found: dict[str, dict[str, Any]] = {}
    versions = set()
    for group in check_groups(cfg):
        path = folder / f"{group}.json"
        if path.is_file():
            payload = json.loads(path.read_text(encoding="utf-8"))
            results = payload["checks"]
            versions.add(payload.get("version"))
        else:
            lost = "The job of these checks ended without a result; see the run log."
            results = [{"name": group, "passed": False, "output": lost}]
            versions.add(None)
        for res in results:
            # Every job runs `setup`, so it can fail in each of them.
            found.setdefault(res["name"], res)
    checks = list(found.values())
    # The one version that every job looked at.
    version = versions.pop() if len(versions) == 1 else None
    return {
        "passed": all(res["passed"] for res in checks),
        "checks": checks,
        "version": version,
    }
