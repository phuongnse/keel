---
name: setup
description: Set up Keel in the current GitHub repository — choose setup/check commands, write .keel/config.json and .github/workflows/keel.yml, and verify secrets. Use when asked to install, configure, or repair Keel for a repository.
---

# Set up Keel

Run the CLI shipped with this plugin as `python3 <base directory of this skill>/../../cli/keel` (Python 3.12+, stdlib only, on Windows use `python`). Show the user planned changes before modifying repository files or GitHub settings.

1. **Prerequisites:** Confirm git repo with a GitHub `origin` and `gh auth status` succeeding.
2. **Detect `setup` and `checks`:** Read manifests (`package.json`, `pyproject.toml`, `go.mod`, `Makefile`, CI workflows) and propose non-interactive `setup` and `checks` commands (no secrets needed).
3. **Choose GitHub App & agent secrets:**
   - GitHub App: an existing one or a new one, named in `github_app.slug`
   - Agent credential: `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) or `ANTHROPIC_API_KEY` (`api_key_secret`)
   - `protected_paths`: propose paths that only a person should change, beside the two that Keel always protects.
4. **Initialize:** Run `keel init` (or write `.keel/config.json` and `.github/workflows/keel.yml`), then run `keel doctor` and go through its findings with the user until nothing is marked `FAIL`. They agree before you run a command that changes GitHub.
5. **Offer the rest:** Show the table under *What it can do besides* in Keel's `README.md`, and propose only what this repository needs, such as `cache` for a slow `setup` or `group` for slow checks. Turn a rule in its docs into a check, not into text for the review.
6. **Confirm behavior:** Default to `autopilot.enabled: false` until the first manual `/keel plan` and `/keel go` succeed, then enable `autopilot` and `accept.auto` as desired, and run `keel doctor` again after turning on `accept.auto`.
