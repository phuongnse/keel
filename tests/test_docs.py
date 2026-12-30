"""The hard rule "Short and true" of AGENTS.md."""

from __future__ import annotations

import ast
import json
import re
import tomllib
import unittest
from pathlib import Path

import keel
from keel.config import default_config
from keel.gitutil import git, names
from keel.runner import STATUSES

ROOT = Path(__file__).resolve().parent.parent


def tracked_files():
    """The files of the repository, new ones that git does not ignore included."""
    listed = git(ROOT, "ls-files", "-co", "--exclude-standard", "-z")
    return [name for name in names(listed) if (ROOT / name).is_file()]


class CodeSyncedDocsTests(unittest.TestCase):
    def test_versions_match_single_source_of_truth(self):
        pyproj = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(pyproj["project"]["version"], keel.__version__)
        self.assertEqual(plugin["version"], keel.__version__)

    def test_workflows_match_python_and_runner_pins(self):
        expected_python = ".".join(str(p) for p in keel.PYTHON)
        for wf in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            text = wf.read_text(encoding="utf-8")
            with self.subTest(workflow=wf.name):
                for runner in re.findall(r"runs-on:\s*([^#\n]+)", text):
                    if wf.name == "ci.yml" and runner.strip() == "${{ matrix.os }}":
                        continue  # test_ci_covers_every_system checks the matrix
                    if (
                        wf.name in ("pipeline.yml", "checks.yml")
                        and runner.strip() == "${{ matrix.runner }}"
                    ):
                        continue  # `check_jobs` takes it from RUNNERS
                    self.assertEqual(runner.strip(), keel.RUNNER)
                for pyver in re.findall(r'python-version:\s*"([^"]+)"', text):
                    self.assertEqual(pyver, expected_python)

    def test_ci_covers_every_system(self):
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        systems = re.search(r"os: \[([^\]]+)\]", text).group(1).split(", ")
        self.assertEqual({s.split("-")[0] for s in systems}, {"ubuntu", "macos", "windows"})
        self.assertEqual(set(keel.RUNNERS), {"linux", "macos", "windows"})
        self.assertEqual(sorted(keel.RUNNERS.values()), sorted(systems))
        self.assertEqual(keel.RUNNERS["linux"], keel.RUNNER)

    def test_release_workflow_marks_alpha_and_rc_as_prerelease(self):
        text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn("--prerelease", text)
        self.assertIn("--latest=false", text)
        self.assertIn("alpha|rc", text)

    def test_every_file_has_one_job_in_the_agents_table(self):
        """The table is where a plan looks up what solves a problem today, so it must be true."""
        table = (ROOT / "AGENTS.md").read_text(encoding="utf-8").split("|---|---|\n")[1]
        rows = [line.split("|")[2] for line in table.split("\n\n")[0].splitlines()]
        jobs = [(row, re.findall(r"`([^`]+)`", row)) for row in rows]
        files = tracked_files()
        for file in files:
            found = [
                row
                for row, paths in jobs
                if any(
                    file == path or path.endswith("/") and file.startswith(path) for path in paths
                )
            ]
            with self.subTest(file=file):
                self.assertEqual(len(found), 1, f"rows of {file} in AGENTS.md: {found}")
        for _, paths in jobs:
            for path in paths:
                self.assertTrue(any(f.startswith(path) for f in files), f"AGENTS.md: {path}")

    def test_no_code_is_left_unused(self):
        """Every function, method, class and constant of `keel/` is named somewhere in `keel/`
        beside its own definition: code that only a test calls is unused too."""
        called_by_python = {"RUNNER", "PYTHON_IMAGE"}  # read by CI and the Dockerfile
        named: dict[str, int] = {}
        defined = []
        for path in (ROOT / "keel").rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                    defined.append((path.name, node.name))
                    continue
                name = getattr(node, "id", None) or getattr(node, "attr", None)
                if name and isinstance(node.ctx, ast.Load):
                    named[name] = named.get(name, 0) + 1
            defined += [
                (path.name, target.id)
                for node in tree.body
                if isinstance(node, ast.Assign)
                for target in node.targets
                if isinstance(target, ast.Name)
            ]
        unused = [
            f"{file}: {name}"
            for file, name in defined
            if name not in named and name not in called_by_python and not name.startswith("__")
        ]
        self.assertEqual(unused, [])

    def test_links_and_config_keys_exist(self):
        cfg = default_config()
        docs = [
            ROOT / "README.md",
            ROOT / "AGENTS.md",
            *(ROOT / "docs").glob("*.md"),
            *(ROOT / "skills").glob("*/SKILL.md"),
        ]
        for doc in docs:
            text = doc.read_text(encoding="utf-8")
            for link in re.findall(r"\]\(([^)#\s]+)", text):
                if "://" not in link:
                    self.assertTrue((doc.parent / link).exists(), f"{doc.name}: {link}")
            for path in re.findall(r"`((?:keel|cli|tests)/[\w./-]+)`", text):
                if path not in STATUSES:
                    self.assertTrue((ROOT / path).exists(), f"{doc.name}: {path}")
            for name in re.findall(r"`(\w+(?:\.\w+)+)[`:]", text):
                keys = name.split(".")
                found = cfg
                if isinstance(found.get(keys[0]), dict):
                    for key in keys:
                        self.assertIn(key, found, f"{doc.name}: {name}")
                        found = found[key]

    def test_an_agent_cannot_change_what_enforces_the_hard_rules(self):
        text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        text = text.split("## Hard Rules\n")[1].split("\n## ")[0]
        rules = re.findall(r"^(?:\d+\.|-) .*", text, re.M)
        named = set()
        for rule in rules:
            held_by = re.search(r"\(((?:`[^`]+`(?:, )?)+)\)\.$", rule)
            self.assertTrue(held_by, f"no test holds: {rule}")
            named |= set(re.findall(r"`([^`]+)`", held_by.group(1)))
        self.assertTrue(rules)
        own = json.loads((ROOT / ".keel/config.json").read_text(encoding="utf-8"))
        self.assertEqual(named, set(own["protected_paths"]))

    def test_this_repository_s_settings_repeat_no_default(self):
        own = json.loads((ROOT / ".keel/config.json").read_text(encoding="utf-8"))
        cfg = default_config()
        self.assertEqual([k for k in own if own[k] == cfg[k] and k != "version"], [])

    def test_this_repository_runs_the_workflow_that_init_writes(self):
        template = (ROOT / "keel/templates/workflow.yml").read_text(encoding="utf-8")
        own = (ROOT / ".github/workflows/keel.yml").read_text(encoding="utf-8")
        tag = re.search(r"keel_ref: (\S+)", own).group(1)
        self.assertEqual(own, template.replace("__KEEL_REF__", tag))

    def test_skills_exist_and_have_frontmatter(self):
        skills = sorted((ROOT / "skills").glob("*/SKILL.md"))
        names = ["github-request", "github-setup", "github-status", "local-work"]
        self.assertEqual([p.parent.name for p in skills], names)
        for skill in skills:
            text = skill.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\n"), skill)
            self.assertIn(f"name: {skill.parent.name}", text)
