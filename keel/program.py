"""Run Keel's pure engine as an isolated subprocess with no secrets or tokens in its env."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


class EngineError(RuntimeError):
    """Raised when `keel-engine` fails or returns invalid JSON."""


def _clean_env() -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(ROOT),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PYTHONUTF8": "1",
    }
    if "SYSTEMROOT" in os.environ:  # Windows needs it to start some system libraries.
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return env


def call_engine(call: str, payload: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
    """Call `keel.engine <call>` with isolated env (`-P` keeps CWD off `sys.path`)."""
    if call not in ("step", "prompt"):
        raise ValueError(f"unknown engine call: {call}")
    proc = subprocess.run(
        [sys.executable, "-P", "-m", "keel.engine", call],
        input=json.dumps(payload),
        encoding="utf-8",
        capture_output=True,
        env=_clean_env(),
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise EngineError(f"keel-engine {call} exited {proc.returncode}: {proc.stderr.strip()}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise EngineError(f"keel-engine {call} returned invalid JSON: {exc}") from exc
