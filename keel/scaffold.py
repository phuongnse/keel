"""`keel init` for setting up Keel in a GitHub repository."""

from __future__ import annotations

import json
from pathlib import Path

from . import __version__
from .config import CONFIG_PATH

WORKFLOW_PATH = ".github/workflows/keel.yml"
TEMPLATE_PATH = Path(__file__).parent / "templates" / "workflow.yml"


def init_repo(root: Path, ref: str | None = None, force: bool = False) -> list[str]:
    """Write `.keel/config.json` and `.github/workflows/keel.yml`."""
    written: list[str] = []
    cfg_file = root / CONFIG_PATH
    if force or not cfg_file.exists():
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        # Only what a repository has to choose: `keel/config.py` holds every default.
        chosen = {"version": 1, "setup": [], "checks": [], "github_app": {"slug": None}}
        text = json.dumps(chosen, indent=2) + "\n"
        cfg_file.write_text(text, encoding="utf-8", newline="\n")
        written.append(CONFIG_PATH)

    wf_file = root / WORKFLOW_PATH
    if force or not wf_file.exists():
        wf_file.parent.mkdir(parents=True, exist_ok=True)
        tag = ref or f"v{__version__}"
        text = TEMPLATE_PATH.read_text(encoding="utf-8").replace("__KEEL_REF__", tag)
        wf_file.write_text(text, encoding="utf-8", newline="\n")
        written.append(WORKFLOW_PATH)
    return written
