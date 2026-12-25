"""Stand-ins that several test modules share."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def fake_claude(root: Path, output: dict, code: str = "") -> str:
    """A program that runs the Python `code` in its working directory, then answers `output`
    as Claude Code does."""
    event = json.dumps({"type": "result", "subtype": "success", "structured_output": output})
    script = root / "fake_claude.py"
    script.write_text(
        f"import sys\nsys.stdin.buffer.read()\n{code}\nprint({event!r})\n", encoding="utf-8"
    )
    if os.name == "nt":
        program = root / "fake_claude.cmd"
        program.write_text(f'@"{sys.executable}" "{script}"\n', encoding="utf-8")
    else:
        program = root / "fake_claude.sh"
        program.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}"\n', encoding="utf-8")
        program.chmod(0o755)
    return str(program)
