"""The hard rule "Runs everywhere" of AGENTS.md."""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from keel.agent import save_patch
from keel.checks import run_checks
from keel.cli import main
from keel.gitutil import git, names
from keel.program import ROOT, call_engine
from keel.publish import apply_and_commit
from keel.scaffold import init_repo


def _check(command, timeout_minutes=1):
    cfg = {"checks": [{"name": "c", "run": command, "timeout_minutes": timeout_minutes}]}
    return run_checks(cfg, Path.cwd())["checks"][0]


class PatchTests(unittest.TestCase):
    def test_patch_keeps_crlf_and_text_that_is_not_utf8(self):
        before = {"crlf.txt": b"one\r\ntwo\r\n", "latin.txt": b"caf\xe9\n", "lf.txt": b"a\n"}
        after = {"crlf.txt": b"one\r\n2\r\n", "latin.txt": b"th\xe9\n", "lf.txt": b"b\n"}
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as out:
            repo = Path(tmp)
            git(repo, "init", "-q", "-b", "main")
            for key, value in (
                ("user.email", "test@example.com"),
                ("user.name", "Test"),
                ("core.autocrlf", "false"),
            ):
                git(repo, "config", key, value)
            for name, data in before.items():
                (repo / name).write_bytes(data)
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "init")
            git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            for name, data in after.items():
                (repo / name).write_bytes(data)
            patch = Path(out) / "patch.diff"
            save_patch(repo, patch)
            git(repo, "reset", "-q", "--hard")
            res = apply_and_commit(patch, repo, "work", "main", "change", [])
            self.assertTrue(res["applied"], res)
            self.assertEqual({n: (repo / n).read_bytes() for n in after}, after)


class ShellTests(unittest.TestCase):
    def test_checks_run_on_this_system_in_strict_bash(self):
        res = _check("uname -s")
        self.assertTrue(res["passed"], res)
        if os.name == "nt":
            self.assertNotIn("Linux", res["output"])  # not WSL
        self.assertFalse(_check("false | true")["passed"])

    def test_check_output_is_utf8(self):
        self.assertEqual(_check("printf 'l\\303\\242u'")["output"], "l\u00e2u")

    def test_timeout_stops_the_whole_command(self):
        start = time.monotonic()
        self.assertEqual(_check("sleep 30; true", timeout_minutes=0.03)["exit_code"], 124)
        self.assertLess(time.monotonic() - start, 20)


class EncodingTests(unittest.TestCase):
    def test_keel_needs_nothing_but_the_standard_library(self):
        for path in (Path(__file__).resolve().parent.parent / "keel").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                found = [a.name for a in node.names] if isinstance(node, ast.Import) else []
                if isinstance(node, ast.ImportFrom) and not node.level:
                    found = [node.module]
                for name in found:
                    top = name.split(".")[0]
                    self.assertIn(top, {*sys.stdlib_module_names, "keel"}, path.name)

    def test_every_text_file_and_output_names_its_encoding(self):
        """Python's own default differs between systems."""
        listed = git(ROOT, "ls-files", "-co", "--exclude-standard", "-z", "*.py")
        for path in filter(Path.is_file, (ROOT / name for name in names(listed))):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.Call):
                    continue
                given = {k.arg for k in node.keywords}
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                is_file = name in ("read_text", "write_text") or (
                    name == "open"
                    and isinstance(node.func, ast.Name)
                    and not any("b" in str(getattr(a, "value", "")) for a in node.args[1:])
                )
                of = getattr(getattr(node.func, "value", None), "id", "")
                is_output = of == "subprocess" and given & {"text", "universal_newlines"}
                if is_file or is_output:
                    self.assertIn("encoding", given, f"{path.name}:{node.lineno}")

    def test_engine_takes_any_language(self):
        title = "S\u1eeda l\u1ed7i \U0001f41b"
        prompt = call_engine("prompt", {"stage": "plan", "context": {"title": title}})["prompt"]
        self.assertIn(title, prompt)

    def test_standalone_engine_reads_utf8(self):
        title = "S\u1eeda l\u1ed7i"
        request = json.dumps({"stage": "plan", "context": {"title": title}}, ensure_ascii=False)
        proc = subprocess.run(
            [sys.executable, "-P", str(ROOT / "cli" / "keel-engine"), "prompt"],
            input=request.encode(),
            capture_output=True,
            check=True,
        )
        self.assertIn(title, json.loads(proc.stdout)["prompt"])

    def test_status_prints_any_title(self):
        row = {"number": 1, "state": "new", "pr": None, "hold": False, "title": "S\u1eeda"}
        data = {
            "issues": [row],
            "needs_person": [],
            "autopilot": {"enabled": False, "max_parallel": 1},
            "next": [],
        }
        raw = io.BytesIO()
        out, err = io.TextIOWrapper(raw, "cp1252"), io.TextIOWrapper(io.BytesIO(), "cp1252")
        with (
            mock.patch("keel.cli.collect_status", return_value=data),
            mock.patch("keel.cli._local_gh"),
            mock.patch("sys.stdout", out),
            mock.patch("sys.stderr", err),
        ):
            self.assertEqual(main(["status"]), 0)
        out.flush()
        self.assertIn("S\u1eeda", raw.getvalue().decode("utf-8"))

    def test_init_writes_lf(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in init_repo(Path(tmp)):
                self.assertNotIn(b"\r", (Path(tmp) / name).read_bytes(), name)
