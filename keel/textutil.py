"""Text safety helpers: untrusted wrapping, printing untrusted text in a run log, clipping, and
naming models.

A limit exists only because something outside sets it, such as the size of a comment on GitHub,
or to keep work or a log from having no end. Nothing that someone needs for the work is cut
without telling those who need to know.
"""

from __future__ import annotations

import json
import re
import secrets
from typing import Any

MARKER_OPEN = re.compile(r"<!--\s*keel:", re.I)
COMMENT_CLOSE = re.compile(r"--!?>")
LIMIT_COMMENT = 65_000
# The job of an agent says which models worked, so their number needs an end too.
MODELS_NAMED = 10
# What `clip_middle` puts where it cut. It names no number, which a second cut would make wrong.
CUT_MIDDLE = "\n… (truncated) …\n"


def clip(text: str, limit: int) -> str:
    """Shorten text to at most limit characters with a clear suffix."""
    text = text or ""
    if len(text) <= limit:
        return text
    if limit <= 16:
        return text[:limit]
    return text[: limit - 15].rstrip() + "\n… (truncated)"


def clip_start(text: str, limit: int) -> str:
    """Like `clip`, but keep the end: a failing command says what matters last."""
    text = text or ""
    if len(text) <= limit:
        return text
    return "(truncated) …\n" + text[len(text) - (limit - 14) :].lstrip()


def clip_middle(text: str, limit: int) -> str:
    """Like `clip`, but keep both ends: the output of a check may name what failed at its start
    and say how it ended at its end."""
    text = text or ""
    if len(text) <= limit:
        return text
    room = limit - len(CUT_MIDDLE)
    if room <= 0:
        return text[:limit]
    head = room // 2
    return text[:head] + CUT_MIDDLE + text[len(text) - (room - head) :]


def packed(value: Any) -> bytes:
    """`value` as a state document stores it."""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return text.encode("utf-8")


def too_long(value: Any, limit: int) -> str:
    """How much longer than `limit` bytes `value` is, or ""."""
    size = len(packed(value))
    return f"{size:,} bytes, and at most {limit:,} fit" if size > limit else ""


def single_line(text: str, limit: int = 200) -> str:
    """Collapse whitespace and stop markdown/HTML marker opening."""
    cleaned = " ".join((text or "").split())
    cleaned = MARKER_OPEN.sub("<!-- keel&#58;", cleaned)
    cleaned = COMMENT_CLOSE.sub("--&gt;", cleaned)
    return clip(cleaned, limit)


def model_names(models: object) -> list[str]:
    """How Keel names `models`: each once, in their order. The names may come from the job of an
    agent, so each stays on its line and inside its backticks."""
    found = {}
    for model in models if isinstance(models, list) else ():
        if isinstance(model, str):
            # `clip` puts the suffix of a long name on a line of its own.
            name = single_line(model.replace("`", "")).replace("\n", " ")
            if name:
                found[f"`{name}`"] = None
    return list(found)[:MODELS_NAMED] or ["an unknown model"]


def print_inert(text: str) -> None:
    """Print `text`, which an agent or the code under test chose, so that GitHub reads none of
    it as a workflow command. The token that ends this is new each time: what runs may find an
    earlier one in the log."""
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}\n{text}\n::{token}::", flush=True)


def untrusted(text: str) -> str:
    """Wrap outside text in <untrusted> tags, neutralizing any closing tag inside."""
    body = re.sub(r"</?\s*untrusted\s*>", "[untrusted-tag]", text or "", flags=re.I)
    return f"<untrusted>\n{body}\n</untrusted>"
