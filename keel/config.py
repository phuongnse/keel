"""Configuration loading and validation for `.keel/config.json`."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

from .globs import GlobError, compile_globs
from .runtimes import DEFAULT_AGENT, PROVIDERS, RUNTIMES
from .runtimes.base import AgentConfigError

CONFIG_PATH = ".keel/config.json"
STAGE_NAMES = ("plan", "implement", "fix", "review")
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,49}")
WORKFLOW = re.compile(r"[\w.-]+\.ya?ml")
DEFAULT_PRIORITY = ["keel:ci", "urgent", "bug", "keel:flaky"]
# An agent that could change these could change the pipeline that checks it.
ALWAYS_PROTECTED = [".github/**", ".keel/**"]


class ConfigError(ValueError):
    """Raised when `.keel/config.json` is invalid."""


def default_config() -> dict:
    return {
        "version": 1,
        "agents": {"claude": copy.deepcopy(DEFAULT_AGENT)},
        "model": "claude-opus-5-6",
        "effort": "high",
        "setup": [],
        # What `setup` downloads, restored before it (see `cache/action.yml`).
        "cache": {"paths": [], "key_files": []},
        "checks": [],
        "stages": {
            "plan": {"timeout_minutes": 20},
            "implement": {"timeout_minutes": 45},
            "fix": {},  # what it leaves out is as in `implement`
            "review": {"timeout_minutes": 20},
        },
        # Other settings for some issues, such as a cheaper model for easy ones. The plan
        # chooses the profile whose `when` fits; `default_profile` is for work without one.
        "profiles": {},
        "default_profile": None,
        "fix": {"max_auto_rounds": 2},
        "accept": {"auto": False, "method": "squash", "after_workflows": []},
        "conflicts": {"auto_resolve": True, "max_rounds": 4},
        "retry": {"wait_minutes": [15, 30, 60]},
        "usage_limit": {"resume": True, "wait_minutes": 30},
        "autopilot": {
            "enabled": False,
            "scope": None,
            "max_parallel": 2,
            "priority": list(DEFAULT_PRIORITY),
            "labels": {
                "on-hold": {"hold": True},
                "hand-made": {"hold": True},
            },
            "watch_workflows": [],
        },
        "protected_paths": list(ALWAYS_PROTECTED),
        "notify": [],
        "github_app": {"slug": None},
    }


# -- checks of one value: each takes the value and where it stands, and returns it ---------


def _text(value, where):
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where} must be a non-empty string")
    return value


def _bool(value, where):
    if not isinstance(value, bool):
        raise ConfigError(f"{where} must be true or false")
    return value


def _optional_text(value, where):
    return value if value is None else _text(value, where)


def _any(value, where):
    return value


def _int(minimum, maximum):
    def check(value, where):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{where} must be an integer")
        if not minimum <= value <= maximum:
            raise ConfigError(f"{where} must be from {minimum} to {maximum}")
        return value

    return check


def _one_of(*allowed):
    def check(value, where):
        if value not in allowed:
            raise ConfigError(f"{where} must be one of {', '.join(map(json.dumps, allowed))}")
        return value

    return check


def _matching(pattern, what):
    def check(value, where):
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise ConfigError(f"{where} must be {what}")
        return value

    return check


def _list(check):
    def check_all(value, where):
        if not isinstance(value, list):
            raise ConfigError(f"{where} must be a list")
        return [check(item, f"{where}[{index}]") for index, item in enumerate(value)]

    return check_all


def _map(check):
    def check_all(value, where):
        if not isinstance(value, dict):
            raise ConfigError(f"{where} must be an object")
        return {_text(key, where): check(item, f"{where}.{key}") for key, item in value.items()}

    return check_all


def _object(fields, required=()):
    def check(value, where):
        if not isinstance(value, dict):
            raise ConfigError(f"{where or 'the configuration'} must be an object")
        at = f"{where}." if where else ""
        # A misspelt key must not leave its setting at the default without a word.
        for key in value:
            if key not in fields:
                raise ConfigError(f"unknown key: {at}{key} (known: {', '.join(sorted(fields))})")
        for key in required:
            if key not in value:
                raise ConfigError(f"{at}{key} is required")
        return {key: fields[key](item, f"{at}{key}") for key, item in value.items()}

    return check


def _globs(value, where):
    patterns = _list(_text)(value, where)
    try:
        compile_globs(patterns)
    except GlobError as exc:
        raise ConfigError(f"{where}: {exc}") from exc
    return patterns


def _agent(value, where):
    base = {"runtime": _one_of(*RUNTIMES), "provider": _one_of(*PROVIDERS)}
    named = value.get("provider") if isinstance(value, dict) else None
    provider = PROVIDERS.get(named) if isinstance(named, str) else None
    fields = provider.fields if provider else {}
    agent = _object({**base, **dict.fromkeys(fields, _any)}, base)(value, where)
    try:
        for key, field in fields.items():
            if key in agent:
                field.check(agent[key], f"{where}.{key}")
            elif field.required:
                raise ConfigError(f"{where}.{key} is required")
        provider.check(agent, where)
    except AgentConfigError as exc:
        raise ConfigError(str(exc)) from exc
    return agent


def _checks(value, where):
    fields = {
        "name": _matching(NAME, "a short lowercase identifier"),
        "run": _text,
        "timeout_minutes": _int(1, 120),
        "unaffected_by": _globs,
        # Checks of one group share a job; other groups run beside it.
        "group": _matching(NAME, "a short lowercase identifier"),
        # Run the command in this many jobs, each with KEEL_SHARD=<k>/<n>.
        "shards": _int(2, 20),
        # Left to the pipeline: the agent does not run it.
        "slow": _bool,
    }
    checks = _list(_object(fields, ("name", "run")))(value, where)
    names = [check["name"] for check in checks]
    for index, check in enumerate(checks):
        if check["name"] in names[:index]:
            raise ConfigError(f"duplicate check name: {check['name']}")
        if "shards" in check and "group" in check:
            raise ConfigError(f"{where}[{index}] has shards, which run in jobs of their own")
    return [{"timeout_minutes": 15, **check} for check in checks]


def _after_workflow(value, where):
    if isinstance(value, str):
        value = {"workflow": value}
    fields = {"workflow": _workflow, "every": _int(1, 1000)}
    return {"every": 1, **_object(fields, ("workflow",))(value, where)}


_workflow = _matching(WORKFLOW, "the name of a workflow file")
_stage = _object({"agent": _text, "model": _text, "effort": _any, "timeout_minutes": _int(1, 180)})
_profile = _object(
    # The plan chooses the profile, so it is too late for the plan's own settings.
    {"when": _text, "stages": _object(dict.fromkeys(("implement", "fix", "review"), _stage))},
    ("when",),
)
_fields = _object(
    {
        "version": _one_of(1),
        "agents": _map(_agent),
        "model": _text,
        "effort": _any,
        "setup": _list(_text),
        "cache": _object({"paths": _list(_text), "key_files": _globs}, ("paths", "key_files")),
        "checks": _checks,
        "stages": _object(dict.fromkeys(STAGE_NAMES, _stage)),
        "profiles": _map(_profile),
        "default_profile": _optional_text,
        "fix": _object({"max_auto_rounds": _int(0, 10)}),
        "accept": _object(
            {
                "auto": _bool,
                "method": _one_of("squash", "merge", "rebase"),
                "after_workflows": _list(_after_workflow),
            }
        ),
        "conflicts": _object({"auto_resolve": _bool, "max_rounds": _int(0, 10)}),
        "retry": _object({"wait_minutes": _list(_int(1, 1440))}),
        "usage_limit": _object({"resume": _bool, "wait_minutes": _int(1, 1440)}),
        "autopilot": _object(
            {
                "enabled": _bool,
                "scope": _one_of(None, "milestone"),
                "max_parallel": _int(1, 10),
                "priority": _list(_text),
                "labels": _map(_object({"hold": _bool})),
                "watch_workflows": _list(_workflow),
            }
        ),
        "protected_paths": _globs,
        "notify": _list(_text),
        "github_app": _object({"slug": _optional_text}),
    }
)


def validate(raw: object) -> dict:
    """Validate and fill defaults for a parsed `.keel/config.json`."""
    found = _fields(raw, "")
    cfg = default_config()
    sections = ("cache", "fix", "accept", "conflicts", "retry", "usage_limit")
    for key, value in found.items():
        if key in (*sections, "autopilot", "github_app"):
            cfg[key].update(value)
        elif key == "stages":
            for name, stage in value.items():
                cfg["stages"][name].update(stage)
        else:
            cfg[key] = value
    cfg["protected_paths"] = list(dict.fromkeys([*ALWAYS_PROTECTED, *cfg["protected_paths"]]))
    if not cfg["agents"]:
        raise ConfigError("agents must name at least one agent")
    if cfg["profiles"] and cfg["default_profile"] not in cfg["profiles"]:
        raise ConfigError("default_profile must name one of profiles")
    for profile in (None, *cfg["profiles"]):
        for name in STAGE_NAMES:
            where = f"profiles.{profile}.stages.{name}" if profile else f"stages.{name}"
            try:
                settings = stage_settings(cfg, name, profile)
                RUNTIMES[settings["agent"]["runtime"]].validate(settings, where)
            except KeyError as exc:
                raise ConfigError(f"{where}.agent names no entry of agents: {exc}") from exc
            except AgentConfigError as exc:
                raise ConfigError(str(exc)) from exc
    return cfg


def load(root: Path | str) -> dict:
    path = Path(root) / CONFIG_PATH
    if not path.is_file():
        raise ConfigError(f"missing {CONFIG_PATH}")
    return validate(json.loads(path.read_text(encoding="utf-8")))


def profile_name(cfg: dict, planned: str | None) -> str | None:
    """The profile that applies: the one of the plan, or the default when there is no such one."""
    return planned if planned in cfg["profiles"] else cfg["default_profile"]


def stage_settings(cfg: dict, stage: str, profile: str | None = None) -> dict:
    """The agent, model, effort and time-out of a stage. A fix is more of `implement`, so it
    starts from all settings of that, also from those of the profile."""
    chosen = cfg["profiles"].get(profile_name(cfg, profile), {})
    spec = {
        "model": cfg["model"],
        "effort": cfg["effort"],
        "agent": next(iter(cfg["agents"])),
    }
    for name in ("implement", "fix") if stage == "fix" else (stage,):
        spec.update(cfg["stages"][name])
        spec.update(chosen.get("stages", {}).get(name, {}))
    return {**spec, "agent": cfg["agents"][spec["agent"]]}


def agent_secret_names(cfg: dict, stages: tuple[str, ...] = STAGE_NAMES) -> list[str]:
    """The names of the secrets that these stages may need, whatever the profile."""
    found: dict[str, None] = {}
    for stage in stages:
        for profile in (None, *cfg["profiles"]):
            agent = stage_settings(cfg, stage, profile)["agent"]
            for key, field in PROVIDERS[agent["provider"]].fields.items():
                if field.kind == "secret" and key in agent:
                    found[agent[key]] = None
    return list(found)


def app_login(cfg: dict) -> str | None:
    slug = cfg["github_app"].get("slug")
    return f"{slug}[bot]" if slug else None


def is_held(cfg: dict, labels: list[str]) -> bool:
    label_rules = cfg["autopilot"]["labels"]
    return any(label_rules.get(lbl, {}).get("hold") for lbl in labels)


def priority_rank(cfg: dict, labels: list[str]) -> int:
    prio = cfg["autopilot"]["priority"]
    ranks = [prio.index(lbl) for lbl in labels if lbl in prio]
    return min(ranks) if ranks else len(prio)
