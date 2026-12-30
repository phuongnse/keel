---
name: github-setup
description: Set up Keel in the current GitHub repository — choose setup/check commands, write .keel/config.json and .github/workflows/keel.yml, and verify secrets. Use when asked to install, configure, or repair Keel for a repository.
---

# Set up Keel on GitHub

`keel` is a program: when this machine has none, run `python3 ../../cli/keel` instead, a path that starts at the folder of this file (Python 3.12+, on Windows `python`). Show the user planned changes before modifying repository files or GitHub settings.

1. **Prerequisites:** Confirm git repo with a GitHub `origin` and `gh auth status` succeeding.
2. **Detect `setup` and `checks`:** Read manifests (`package.json`, `pyproject.toml`, `go.mod`, `Makefile`, CI workflows) and propose non-interactive `setup` and `checks` commands (no secrets needed). List in `tools` what they need on a machine and do not install themselves, so that `keel doctor` can name what a new machine lacks.
3. **Choose GitHub App & agent secrets:**
   - GitHub App: an existing one or a new one, named in `hosts.github.app`
   - Agent credential: `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) or `ANTHROPIC_API_KEY` (`api_key_secret`)
   - `protected_paths`: propose paths that only a person should change, beside the two that Keel always protects.
4. **Initialize:** Run `keel init` (or write `.keel/config.json` and `.github/workflows/keel.yml`), then run `keel doctor` and go through its findings with the user until nothing is marked `FAIL`. What is marked `CHECK` it cannot see: settle each with the user, and never report it as done unseen. They agree before you run a command that changes GitHub. Both files must then get onto the default branch, since GitHub answers a comment only with the workflow that is there: offer to commit them and open a pull request.
5. **One standard on every host:** `keel init` writes `keel`, the version that sessions on a person's machine must have too, and `accept.gate`, which leaves the full checks and the review to the pipeline.
6. **Offer the rest:** Read Keel's [settings](../../docs/settings.md), and propose only what this repository needs, such as `cache` for a slow `setup`, `group` for slow checks, or `systems` when it must work on more than Linux. Where CI repeats these checks, propose that it calls Keel's `checks.yml` on the default branch instead of a list of its own. Turn a rule in its docs into a check, not into text for the review.
7. **Confirm behavior:** Default to `autopilot.enabled: false` until the first manual `/keel plan` and `/keel go` succeed, then enable `autopilot` and `accept.auto` as desired. Propose a description for each label and open milestone that has none, since `github-request` chooses by it. Ask which labels of the project hold an issue (`hosts.github.labels`; the settings page says what that stops), and with autopilot also which come first (`hosts.github.priority`: a list there replaces the default, so it names `keel:ci` and `keel:flaky` too). Create the ones that do not exist yet, each with a description, after the user agreed. Run `keel doctor` again after a change of these labels, and after turning on `accept.auto`.
