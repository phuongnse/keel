"""What Keel needs from an agent runtime and a model provider.

A runtime is a CLI agent that Keel starts as a process, such as Claude Code. A provider
is where the runtime's model is served and how it authenticates. An agent pairs one of
each. Keel's own code only uses these types; everything specific to one CLI lives in
that runtime's module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# What a stage may affect. Every runtime supports every level, in its own way.
ACCESS = {
    "plan": "read",
    "review": "read",
    "implement": "write",  # anything on the disposable runner
    "fix": "write",
}
SECRET_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
# A configuration names its agents' secrets freely, except names with these prefixes: they
# belong to GitHub and to Keel itself, such as KEEL_APP_ID and the pipeline's slots.
RESERVED_PREFIXES = ("GITHUB_", "KEEL_")


def reserved(name):
    return name.startswith(RESERVED_PREFIXES)


class AgentConfigError(ValueError):
    """An agent setting that the runtime or provider cannot honour."""


@dataclass(frozen=True)
class Spec:
    """What a stage needs from the runtime, never how the CLI spells it."""

    stage: str
    model: str
    effort: str | None
    schema: dict

    @property
    def access(self):
        return ACCESS[self.stage]


@dataclass(frozen=True)
class Launch:
    """How to start the CLI. `env` is added to an environment without any agent secret."""

    argv: list[str]
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Event:
    """One thing to show in the log: `text` is the agent's own words, beside its `tool_call`
    and `tool_result`."""

    kind: str
    name: str = ""
    input: Any = None
    text: str = ""
    is_error: bool | None = False
    # The shell command of a tool call.
    command: str | None = None


@dataclass
class Outcome:
    """The end of a run as the CLI reported it. Keel validates `output` itself.

    `error` is what the CLI said about a failure, phrased to follow the runtime's label:
    "exited with code 1 without a result." It is never the model's own text. An `output` of
    None without an `error` means that the agent handed in nothing."""

    output: Any = None
    error: str | None = None
    # {"message": the line that says so, "reset": UTC datetime or None} when the CLI said it
    # stopped at a usage limit that resets. The run then pauses instead of failing.
    limit: dict | None = None
    # What kind of failure `error` is: "transient" came from the service or the network, so
    # that time helps; "unusable" means that the agent ended but its result cannot be used;
    # "fatal" is anything else. `limit` wins over it.
    kind: str = "fatal"
    # {"input", "cached", "output"} over every model of the run, or None when the CLI did not
    # say. `cached` is part of `input`.
    tokens: dict[str, int] | None = None
    # The models that did the agent's own work, as the CLI named them, in the order in which
    # they first worked, without those of helpers; empty when it did not say.
    models: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Field:
    """A provider setting. A `secret` field holds the name of a secret, never its value."""

    kind: str  # "str" or "secret"
    required: bool = True

    def check(self, value, where):
        if self.kind == "str":
            if not isinstance(value, str) or not value.strip():
                raise AgentConfigError(f"{where} must be a non-empty string")
            return
        if not isinstance(value, str) or not SECRET_NAME.match(value):
            raise AgentConfigError(
                f"{where} must be the name of a repository secret. Put the key in a "
                "repository secret; the config holds only its name"
            )
        if reserved(value):
            raise AgentConfigError(
                f"{where}: names that start with {' or '.join(RESERVED_PREFIXES)} are "
                "reserved for GitHub and Keel; Keel never passes them to agents"
            )


class Provider:
    """Where a model is served. Subclasses set `name` and `fields`."""

    name = ""
    fields: dict[str, Field] = {}

    def check(self, agent, where):
        """Raise AgentConfigError for settings that do not fit together."""


class Reader:
    """Reads one run's output: an event for the log per line, then the outcome."""

    def events(self, raw):
        """The events to show for one parsed line of output."""
        raise NotImplementedError

    def outcome(self, returncode, stderr):
        raise NotImplementedError


class Runtime:
    """A CLI agent. Subclasses set the attributes and implement the methods."""

    name = ""
    label = ""  # how logs and comments name it: "Claude did not finish …"
    version = ""  # pinned in keel/__init__.py
    program = ""  # the executable, found on PATH
    efforts: tuple[str, ...] = ()
    # Provider name -> function(agent, spec, secrets) returning the Launch parts for it.
    providers: dict = {}

    def install(self):
        """Commands that install the pinned version, and the directory to add to PATH."""
        raise NotImplementedError

    def validate(self, settings, where):
        """Raise AgentConfigError for a stage setting this runtime cannot honour."""
        effort = settings.get("effort")
        if effort is not None and effort not in self.efforts:
            raise AgentConfigError(
                f"{where}.effort must be one of {', '.join(self.efforts)} or null for {self.label}"
            )

    def launch(self, agent, spec, secrets, program=None):
        raise NotImplementedError

    def connect(self, agent, spec, secrets):
        """The provider's part of the launch."""
        return self.providers[agent["provider"]](agent, spec, secrets)

    def reader(self):
        raise NotImplementedError
