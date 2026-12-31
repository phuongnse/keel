"""Keel: a minimal workflow engine from request to accepted change with coding agents."""

__version__ = "0.1.0-alpha.2"

# Single source of truth for every pin Keel installs.
PYTHON = (3, 12)
PYTHON_IMAGE = (
    "python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
)
RUNNER = "ubuntu-24.04"
# What the pipeline runs a check on, for each system that a check can name.
RUNNERS = {"linux": RUNNER, "macos": "macos-15", "windows": "windows-2025"}
CLAUDE_CODE = "2.1.355"


def python_supported(version_info):
    return tuple(version_info[:2]) >= PYTHON


def python_error(version_info):
    found = ".".join(str(part) for part in version_info[:3])
    wanted = ".".join(str(part) for part in PYTHON)
    return f"Keel {__version__} requires Python {wanted} or newer; this is Python {found}."
