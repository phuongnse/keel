"""Tests for `.keel/config.json` validation and helpers."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from keel.config import (
    ConfigError,
    agent_secret_names,
    default_config,
    stage_settings,
    validate,
)
from keel.sweep import is_held, priority_rank

ROOT = Path(__file__).resolve().parent.parent


class ConfigTests(unittest.TestCase):
    def test_repo_config_is_valid(self):
        raw = json.loads((ROOT / ".keel" / "config.json").read_text(encoding="utf-8"))
        cfg = validate(raw)
        self.assertEqual(cfg["version"], 1)
        self.assertEqual(agent_secret_names(cfg), ["CLAUDE_CODE_OAUTH_TOKEN"])

    def test_keel_brings_no_label_of_a_project(self):
        github = default_config()["hosts"]["github"]
        named = [*github["priority"], *github["labels"]]
        self.assertEqual(named, ["keel:ci", "keel:flaky"])

    def test_the_project_says_which_labels_hold_and_which_come_first(self):
        labels = {"later": {"hold": True}, "ui": {"hold": False}}
        cfg = validate({"hosts": {"github": {"labels": labels, "priority": ["now", "soon"]}}})
        self.assertTrue(is_held(cfg, ["ui", "later"]))
        self.assertFalse(is_held(cfg, ["ui"]))
        self.assertLess(priority_rank(cfg, ["now"]), priority_rank(cfg, ["soon"]))
        self.assertLess(priority_rank(cfg, ["soon"]), priority_rank(cfg, ["ui"]))

    def test_rejects_reserved_secret_names(self):
        raw = default_config()
        raw["agents"]["claude"]["oauth_token_secret"] = "KEEL_SECRET"
        with self.assertRaises(ConfigError):
            validate(raw)

    def test_rejects_invalid_protected_glob(self):
        with self.assertRaises(ConfigError):
            validate({"protected_paths": ["/absolute/path"]})

    def test_a_misspelt_key_is_an_error(self):
        for raw in (
            {"check": []},
            {"accept": {"atuo": True}},
            {"autopilot": {"labels": {}}},  # a detail of one host, not of the process
            {"hosts": {"github": {"autopilot": {"enabled": True}}}},
            {"hosts": {"elsewhere": {}}},
            {"stages": {"plan": {"modle": "x"}}},
            {"checks": [{"name": "t", "run": "x", "timeout": 1}]},
            {"agents": {"claude": {**default_config()["agents"]["claude"], "api_key": "X"}}},
        ):
            with self.subTest(raw=raw), self.assertRaisesRegex(ConfigError, "unknown key"):
                validate(raw)

    def test_what_a_host_leaves_out_keeps_its_default(self):
        found = validate({"hosts": {"github": {"app": "a"}}, "autopilot": {"enabled": True}})
        default = default_config()
        self.assertEqual(found["hosts"], {"github": {**default["hosts"]["github"], "app": "a"}})
        self.assertEqual(found["autopilot"], {**default["autopilot"], "enabled": True})

    def test_the_gate_is_a_host_by_its_name(self):
        self.assertEqual(validate({"accept": {"gate": "github"}})["accept"]["gate"], "github")
        for gate in (True, "elsewhere"):
            with self.subTest(gate=gate), self.assertRaisesRegex(ConfigError, "accept.gate"):
                validate({"accept": {"gate": gate}})

    def test_a_check_names_each_of_its_systems_once(self):
        check = {"name": "t", "run": "x"}
        found = validate({"checks": [{**check, "systems": ["linux", "windows"]}]})
        self.assertEqual(found["checks"][0]["systems"], ["linux", "windows"])
        tool = {"name": "t", "install": "x"}
        for systems in ([], ["linux", "linux"], ["ubuntu-24.04"], "linux"):
            for key, entry in (("checks", check), ("tools", tool)):
                with (
                    self.subTest(key=key, systems=systems),
                    self.assertRaisesRegex(ConfigError, "systems"),
                ):
                    validate({key: [{**entry, "systems": systems}]})

    def test_effort_is_what_the_runtime_accepts(self):
        self.assertEqual(validate({"effort": "max"})["effort"], "max")
        with self.assertRaises(ConfigError):
            validate({"effort": "huge"})

    def test_keel_and_its_workflows_are_always_protected(self):
        cfg = validate({"protected_paths": ["infra/**"]})
        self.assertEqual(cfg["protected_paths"], [".github/**", ".keel/**", "infra/**"])

    def test_the_plan_chooses_the_settings_of_the_work(self):
        cfg = validate(
            {
                "model": "big",
                "default_profile": "hard",
                "profiles": {
                    "easy": {"when": "docs", "stages": {"implement": {"model": "small"}}},
                    "hard": {"when": "the rest"},
                },
            }
        )
        chosen = [("easy", "fix"), ("easy", "review"), ("hard", "fix"), (None, "fix"), ("x", "fix")]
        models = [stage_settings(cfg, stage, profile)["model"] for profile, stage in chosen]
        self.assertEqual(models, ["small", "big", "big", "big", "big"])
        for bad in (
            {"profiles": {"easy": {"when": "docs"}}},
            {
                "default_profile": "a",
                "profiles": {"a": {"when": "x", "stages": {"review": {"agent": "nobody"}}}},
            },
        ):
            with self.assertRaises(ConfigError):
                validate(bad)

    def test_a_fix_is_as_implement_but_for_its_own_settings(self):
        small = {"when": "docs", "stages": {"implement": {"model": "small", "effort": "low"}}}
        better = {"when": "ui", "stages": {**small["stages"], "fix": {"model": "better"}}}
        profiles = {
            "default_profile": "rest",
            "profiles": {"small": small, "better": better, "rest": {"when": "the rest"}},
        }

        def fixes(cfg):
            found = [stage_settings(cfg, "fix", name) for name in ("small", "better", "rest")]
            return [(one["model"], one["effort"], one["timeout_minutes"]) for one in found]

        cfg = validate({"model": "big", **profiles})
        self.assertEqual(
            fixes(cfg), [("small", "low", 45), ("better", "low", 45), ("big", "high", 45)]
        )
        # A model for every fix also counts where a profile has one for `implement` only.
        cfg = validate({"model": "big", "stages": {"fix": {"model": "mid"}}, **profiles})
        self.assertEqual([model for model, *_ in fixes(cfg)], ["mid", "better", "mid"])
        self.assertEqual(stage_settings(cfg, "implement", "better")["model"], "small")

    def test_short_forms(self):
        cfg = validate({"hosts": {"github": {"after_workflows": ["ci.yml"]}}})
        self.assertEqual(
            cfg["hosts"]["github"]["after_workflows"], [{"workflow": "ci.yml", "every": 1}]
        )
