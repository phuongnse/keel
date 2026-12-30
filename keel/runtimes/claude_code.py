"""Claude Code: `claude -p` with stream-json output and a JSON schema for the result."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .. import CLAUDE_CODE
from ..textutil import clip
from .base import Event, Launch, Outcome, Reader, Runtime

READ_ONLY_TOOLS = "Read,Grep,Glob"
CREDENTIALS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")
INSTALL_URL = "https://claude.ai/install.sh"


def anthropic(agent, spec, secrets):
    """Claude's own service. Claude Code reads the token or key from its own variable, so
    the agent's secret, whatever its name, is passed under that one."""
    env = {}
    for key, variable in zip(("oauth_token_secret", "api_key_secret"), CREDENTIALS, strict=True):
        if secrets.get(agent.get(key)):
            env[variable] = secrets[agent[key]]
    return Launch([], env=env)


# Claude Code says it stopped at a usage limit in plain text, for example `You've hit your
# session limit · resets 4:40am (UTC)`, and older versions as `Claude AI usage limit
# reached|1760000000`. Text that names a limit which resets: a credit balance that is too
# low never resets.
LIMIT = re.compile(
    r"usage limit|session limit|weekly limit|\d+-hour limit|limit reached"
    r"|(?:hit|reached) your [\w .-]{0,40}limit",
    re.I,
)
EPOCH = re.compile(r"limit reached\|(\d{9,11})\b", re.I)
# What Claude Code says when the service or the network failed for a while rather than the
# work: an overloaded or failing API, a rate limit that is not a usage limit, a lost
# connection. Another try later may pass. Read where a stop carries no API error status,
# such as an error on stderr alone.
TRANSIENT = re.compile(
    r"API Error: (?:5\d\d|429)\b|overloaded|internal server error|service unavailable"
    r"|bad gateway|gateway timeout|Connection error|ECONNRESET|ECONNREFUSED|ETIMEDOUT"
    r"|EAI_AGAIN|socket hang up|Request timed out|fetch failed",
    re.I,
)
# What Claude Code says when the text for the agent is more than its model takes.
TOO_LONG = re.compile(r"prompt is too long|context limit", re.I)
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
RESET = re.compile(
    r"\breset(?:s)?\s+(?:at\s+|on\s+)?"
    r"(?:(?P<month>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2}),?\s+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[ap]\.?m\.?)?"
    r"(?:\s*\((?P<zone>[^)]{1,40})\))?",
    re.I,
)


def _zone(name):
    try:
        return ZoneInfo(name.strip()) if name else UTC
    except (ZoneInfoNotFoundError, ValueError):
        return UTC


def reset_time(text, now):
    """The UTC time at which the limit in `text` resets, or None when it gives none."""
    epoch = EPOCH.search(text)
    if epoch:
        return datetime.fromtimestamp(int(epoch.group(1)), UTC)
    match = RESET.search(text)
    if not match:
        return None
    hour, minute = int(match["hour"]), int(match["minute"] or 0)
    ampm = (match["ampm"] or "").lower().replace(".", "")
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59 or (not ampm and not match["minute"]):
        return None
    zone = _zone(match["zone"])
    local = now.astimezone(zone)
    if match["month"]:
        month = match["month"][:3].lower()
        if month not in MONTHS:
            return None
        try:
            when = local.replace(
                month=MONTHS.index(month) + 1,
                day=int(match["day"]),
                hour=hour,
                minute=minute,
                second=0,
                microsecond=0,
            )
        except ValueError:
            return None
        if when < local - timedelta(days=1):
            when = when.replace(year=when.year + 1)
    else:
        when = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if when <= local:
            when += timedelta(days=1)
    return when.astimezone(UTC)


def limit_reached(texts, now=None, resets_at=None):
    """When one of `texts` says the agent hit a usage limit: the line that says so and when
    the limit resets (UTC), or None for the reset when no text says. Otherwise None.

    `resets_at` is a reset time in Unix seconds that the CLI reported in its event stream;
    it wins over the text."""
    now = now or datetime.now(UTC)
    for text in texts:
        # The CLI's message is short and says it first; longer text is something else.
        text = str(text or "").strip()
        line = text.splitlines()[0][:300] if text else ""
        if not LIMIT.search(line) or len(text) > 1000:
            continue
        when = None
        if isinstance(resets_at, (int, float)) and resets_at > 0:
            when = datetime.fromtimestamp(resets_at, UTC)
        when = when or reset_time(text, now)
        if when is not None and when <= now - timedelta(hours=1):
            when = None
        return {"message": line, "reset": when}
    return None


def result_text(content):
    """The text of a tool result's content."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, dict):
                parts.append(f"[{item.get('type', 'content')}]")
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return "" if content is None else json.dumps(content, ensure_ascii=False)


def _text_of(event):
    """The text of a message that Claude Code wrote itself, such as an API or usage limit
    error, or "". The model's own words are left out: they may mention limits."""
    message = event.get("message") if event.get("type") == "assistant" else None
    if not isinstance(message, dict) or message.get("model") != "<synthetic>":
        return ""
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    texts = [b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(str(t) for t in texts if t)


def _rejected_until(event):
    """The reset time (Unix seconds) of a rate limit event that rejected the request."""
    info = event.get("rate_limit_info") if event.get("type") == "rate_limit_event" else None
    if not isinstance(info, dict) or info.get("status") != "rejected":
        return None
    value = info.get("resetsAt", info.get("resets_at"))
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _api_error(event):
    """What Claude Code reports of the API error in its own message `event`, or None: the
    HTTP status, whether the API's `request-id` came with it, and the error's typed kind
    (`api_error`), which Claude Code gives only to causes that another try cannot fix, such
    as usage credits that are off, an organization's policy or a PDF over the API's limit."""
    status = event.get("api_error_status") if event.get("type") == "assistant" else None
    if not isinstance(status, int) or isinstance(status, bool):
        return None
    return status, bool(event.get("request_id")), event.get("api_error")


def _passing(api_error, texts):
    """Whether an API error is one that another try later may pass: the API overloaded or
    failing, a 403 that never reached the API, because something in front of it turned the
    runner away, such as Cloudflare's challenge page for its IP address, or a 429 that says
    it is a rate limit. The API sends a request id with each answer, its own refusals of a
    key included. A 429 that is not a usage limit can still be one that no wait clears, such
    as an organization's policy that turned the service off, so its text decides."""
    status, reached, kind = api_error
    if kind:
        return False
    if status == 429:
        return bool(TRANSIENT.search(texts))
    return status >= 500 or (status == 403 and not reached)


# The tool through which Claude Code takes the result that `--json-schema` asks for.
RESULT_TOOL = "StructuredOutput"
# The subtype with which Claude Code stops after the result failed the schema several times.
WRONG_FORM = "error_max_structured_output_retries"


def _tokens(result):
    """The tokens of a run. Claude counts what it wrote to and read from its cache apart."""
    models = list((result.get("modelUsage") or {}).values())
    if not models:
        return None

    def count(*keys):
        return sum(model.get(key) or 0 for model in models for key in keys)

    cached = count("cacheReadInputTokens")
    return {
        "input": count("inputTokens", "cacheCreationInputTokens") + cached,
        "cached": cached,
        "output": count("outputTokens"),
    }


class ClaudeReader(Reader):
    def __init__(self):
        self.result = None
        self.last_text = ""
        self.resets_at = None
        # The input of each `StructuredOutput` call, by id, until its tool result arrives.
        self._submitting = {}
        # The last result `StructuredOutput` accepted. The `result` event usually carries it
        # as `structured_output`, but not always when the model kept talking afterwards.
        self.submitted = None
        # What Claude Code last said was wrong with a result that it did not accept.
        self.rejected = ""
        # Commands started with `run_in_background`: a headless run cannot wait for them.
        self.background = 0
        # Whether the model wrote anything, rather than Claude Code alone.
        self.answered = False
        # The models of the agent's own messages (`Outcome.models`).
        self.models = []
        # The status of the last API error and whether it reached the API (`_api_error`),
        # until the model answers again.
        self.api_error = None

    def events(self, raw):
        if raw.get("type") == "result":
            self.result = raw
        self.last_text = _text_of(raw) or self.last_text
        self.api_error = _api_error(raw) or self.api_error
        self.resets_at = _rejected_until(raw) or self.resets_at
        message = raw.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return []
        found = []
        if raw.get("type") == "assistant":
            if message.get("model") != "<synthetic>":
                self.answered, self.api_error = True, None
                model = message.get("model")
                # Claude Code sets `parent_tool_use_id` on the messages of a subagent. The
                # result's `modelUsage` does not tell its models from the agent's own.
                if isinstance(model, str) and model and not raw.get("parent_tool_use_id"):
                    if model not in self.models:
                        self.models.append(model)
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and str(block.get("text", "")).strip():
                    found.append(Event("text", text=str(block["text"])))
                elif block.get("type") == "tool_use":
                    data = block.get("input") or {}
                    name = block.get("name") or "tool"
                    if name == RESULT_TOOL:
                        self._submitting[block.get("id")] = data
                    if isinstance(data, dict) and data.get("run_in_background"):
                        self.background += 1
                    command = data.get("command") if isinstance(data, dict) else None
                    found.append(
                        Event(
                            "tool_call",
                            name=name,
                            input=data,
                            command=str(command) if name == "Bash" and command else None,
                        )
                    )
        elif raw.get("type") == "user":
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    data = self._submitting.pop(block.get("tool_use_id"), None)
                    if data is not None and block.get("is_error"):
                        self.rejected = result_text(block.get("content"))
                    elif data is not None:
                        self.submitted = data
                    found.append(
                        Event(
                            "tool_result",
                            text=result_text(block.get("content")),
                            is_error=bool(block.get("is_error")),
                        )
                    )
        return found

    def outcome(self, returncode, stderr):
        event = self.result or {}
        outcome = Outcome(tokens=_tokens(event), models=self.models)
        unusable = event.get("subtype") == WRONG_FORM
        if not self.result:
            outcome.error = (
                f"exited with code {returncode} without a result. {stderr.strip()[-1500:]}"
            ).strip()
        elif event.get("is_error") or event.get("subtype") != "success":
            outcome.error = f"stopped ({event.get('subtype')}). {event.get('result') or ''}"
            if event.get("subtype") == WRONG_FORM:
                outcome.error += clip(self.rejected, 1500)
        else:
            outcome.output = event.get("structured_output")
            if outcome.output is None:
                outcome.output = self.submitted
            if outcome.output is None and self.background:
                unusable = True
                outcome.error = (
                    "ended its turn after starting commands in the background, which a "
                    "Keel run cannot wait for, and returned no structured result."
                )
        # Only what Claude Code says about a failed run, never the model's own text.
        said = event.get("result") if event.get("is_error") else None
        texts = " ".join(str(text) for text in (said, stderr, self.last_text) if text)
        # Before the usage limit, whose words such a message may use: no wait makes text shorter.
        if outcome.error and TOO_LONG.search(texts):
            outcome.error = (
                "stopped, since the text for it is too long for its model. Shorten the request or "
                f"its discussion, or choose a model that takes more. The run {outcome.error}"
            )
            return outcome
        outcome.limit = limit_reached((said, stderr, self.last_text), resets_at=self.resets_at)
        if outcome.error and not outcome.limit:
            if self.api_error:
                outcome.kind = "transient" if _passing(self.api_error, texts) else "fatal"
            elif unusable:
                # What Claude Code typed counts before the guess from its texts.
                outcome.kind = "unusable"
            # A CLI that exited before the model answered never got to the work.
            elif TRANSIENT.search(texts) or (not self.result and not self.answered):
                outcome.kind = "transient"
        return outcome


class ClaudeCode(Runtime):
    name = "claude-code"
    label = "Claude"
    version = CLAUDE_CODE
    program = "claude"
    efforts = ("low", "medium", "high", "xhigh", "max")
    providers = {"anthropic": anthropic}

    def install(self):
        script = f'curl -fsSL {INSTALL_URL} | bash -s -- "$0"'
        return [["bash", "-o", "pipefail", "-c", script, self.version]], Path.home() / ".local/bin"

    def launch(self, agent, spec, secrets, program=None):
        cmd = [
            program or self.program,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
            "--model",
            spec.model,
            "--json-schema",
            json.dumps(spec.schema),
        ]
        if spec.effort:
            cmd += ["--effort", spec.effort]
        if spec.access == "read":
            # It may run as a person on their own machine, so it gets no settings,
            # servers or connectors of theirs, and no file outside the checkout.
            cmd += ["--tools", READ_ONLY_TOOLS, "--restricted", "--strict-mcp-config"]
        else:
            # The job runs on a disposable runner without any GitHub write token.
            cmd += ["--permission-mode", "bypassPermissions"]
        connection = self.connect(agent, spec, secrets)
        # Nothing wakes a headless session once its turn ends, so a command left running in
        # the background would end the run without a result: run everything in the foreground.
        env = {**connection.env, "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}
        return Launch(cmd + connection.argv, env)

    def reader(self):
        return ClaudeReader()
