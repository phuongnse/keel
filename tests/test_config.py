"""Tests for `.keel/config.json` validation and helpers."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from keel.config import (
    ConfigError,
    agent_secret_names,
    default_config,
    is_held,
    priority_rank,
    stage_settings,
    validate,
)

ROOT = Path(__file__).resolve().parent.parent


class ConfigTests(unittest.TestCase):
    def test_repo_config_is_valid(self):
        raw = json.loads((ROOT / ".keel" / "config.json").read_text(encoding="utf-8"))
        cfg = validate(raw)
        self.assertEqual(cfg["version"], 1)
        self.assertEqual(agent_secret_names(cfg), ["CLAUDE_CODE_OAUTH_TOKEN"])
        self.assertTrue(is_held(cfg, ["on-hold"]))
        self.assertTrue(is_held(cfg, ["hand-made"]))
        self.assertFalse(is_held(cfg, ["bug"]))
        self.assertLess(priority_rank(cfg, ["keel:ci"]), priority_rank(cfg, ["urgent"]))
        self.assertLess(priority_rank(cfg, ["urgent"]), priority_rank(cfg, ["bug"]))
        self.assertLess(priority_rank(cfg, ["bug"]), priority_rank(cfg, ["enhancement"]))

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
            {"stages": {"plan": {"modle": "x"}}},
            {"checks": [{"name": "t", "run": "x", "timeout": 1}]},
            {"agents": {"claude": {**default_config()["agents"]["claude"], "api_key": "X"}}},
        ):
            with self.subTest(raw=raw), self.assertRaisesRegex(ConfigError, "unknown key"):
                validate(raw)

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
        cfg = validate({"accept": {"after_workflows": ["ci.yml"]}})
        self.assertEqual(cfg["accept"]["after_workflows"], [{"workflow": "ci.yml", "every": 1}])
