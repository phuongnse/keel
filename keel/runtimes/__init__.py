"""Agent runtimes and model providers — the only place that lists them."""

from __future__ import annotations

import json
import os

from .base import reserved
from .claude_code import CREDENTIALS, ClaudeCode
from .providers import Anthropic

RUNTIMES = {runtime.name: runtime for runtime in (ClaudeCode(),)}
PROVIDERS = {provider.name: provider for provider in (Anthropic(),)}
DEFAULT_AGENT = {
    "runtime": ClaudeCode.name,
    "provider": Anthropic.name,
    "oauth_token_secret": CREDENTIALS[0],
}
NAMES_VAR = "KEEL_AGENT_SECRETS"
SLOT_VAR = "KEEL_AGENT_SECRET_%d"
SECRET_SLOTS = 8


def unpack_secrets(environ=os.environ):
    """Move numbered agent secret slots to their configured env names."""
    names = json.loads(environ.get(NAMES_VAR) or "[]")
    for index in range(1, SECRET_SLOTS + 1):
        value = environ.pop(SLOT_VAR % index, "")
        if value and index <= len(names) and not reserved(names[index - 1]):
            environ[names[index - 1]] = value


def secret_names(environ=os.environ):
    """Return every agent secret name this job may hold."""
    names = json.loads(environ.get(NAMES_VAR) or "[]")
    return {*CREDENTIALS, *names}
