"""Run programs, and shell commands in bash, the same way on Linux, macOS and Windows."""

from __future__ import annotations

import os
import queue
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path


class ShellError(RuntimeError):
    """Raised when this machine has no bash that Keel can use."""


def find_bash() -> str:
    """The bash to run. On Windows a plain `bash` may start WSL, which is another system
    with other tools and paths, so Keel takes the one that Git for Windows ships."""
    if os.name != "nt":
        if not shutil.which("bash"):
            raise ShellError("bash is missing; install it")
        return "bash"
    with suppress(FileNotFoundError):
        exec_path = subprocess.run(
            ["git", "--exec-path"], encoding="utf-8", capture_output=True, check=False
        ).stdout.strip()
        for folder in Path(exec_path).parents:
            bash = folder / "bin" / "bash.exe"
            if bash.is_file():
                return str(bash)
    raise ShellError("bash is missing; install Git for Windows, which ships it")


def _stop(proc: subprocess.Popen) -> None:
    # Killing the program alone leaves its children running, and they hold the output open.
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False
        )
    else:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.kill()
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)


def run_program(
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    text: str = "",
    on_line: Callable[[str], None] = lambda line: None,
) -> subprocess.CompletedProcess:
    """Run a program with `text` as its input, and hand each line of its output to `on_line` as
    it comes. Raises TimeoutExpired after `timeout` seconds, with the output read until then."""
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,  # its own process group, which `_stop` kills; no-op on Windows
    )
    # Each pipe has its own thread: a program that waits for one of them would else never end.
    lines: queue.Queue[str | None] = queue.Queue()
    stdout, stderr = [], []

    def write() -> None:
        with suppress(OSError):  # the program need not read all of its input
            proc.stdin.write(text)
        with suppress(OSError):
            proc.stdin.close()

    def read() -> None:
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threads = [
        threading.Thread(target=target, daemon=True)
        for target in (write, read, lambda: stderr.extend(proc.stderr))
    ]
    for thread in threads:
        thread.start()
    end = time.monotonic() + timeout
    timed_out = False
    try:
        while True:
            # `get` only looks at its time limit while the queue is empty, and a program that
            # prints without a pause keeps it full.
            left = end - time.monotonic()
            if left <= 0:
                raise queue.Empty
            line = lines.get(timeout=left)
            if line is None:
                break
            stdout.append(line)
            on_line(line)
        proc.wait(timeout=max(0, end - time.monotonic()))
    except BaseException as exc:
        _stop(proc)
        # `wait` raises the second one, for a program that closed its output and goes on.
        if not isinstance(exc, (queue.Empty, subprocess.TimeoutExpired)):
            raise
        timed_out = True
    finally:
        # Once for each: a child that got away holds its pipe open, and the whole wait passes.
        for thread in threads:
            thread.join(timeout=5)
        if not any(thread.is_alive() for thread in threads):
            proc.stdout.close()
            proc.stderr.close()
    if timed_out:
        # Only what waits now: that child may print without end. None marks the end.
        stdout.extend(lines.get() or "" for _ in range(lines.qsize()))
        raise subprocess.TimeoutExpired(argv, timeout, "".join(stdout), "".join(stderr))
    return subprocess.CompletedProcess(argv, proc.returncode, "".join(stdout), "".join(stderr))


def run_bash(
    command: str, cwd: Path, env: dict[str, str], timeout: float
) -> subprocess.CompletedProcess:
    """Run `command` in strict mode. Raises TimeoutExpired after `timeout` seconds."""
    return run_program([find_bash(), "-euo", "pipefail", "-c", command], cwd, env, timeout)
