#!/usr/bin/env bash
# Lint as CI does: ruff at its pin, then actionlint when available.
set -euo pipefail
cd "$(dirname "$0")/.."
RUFF_VERSION=0.13.3
ACTIONLINT_VERSION=1.7.12
tools="${KEEL_LINT_CACHE:-$HOME/.cache/keel-lint}"
python=python3
venv_bin="$tools/venv/bin"
case "$(uname -s)" in
  MINGW* | MSYS*) # Git Bash on Windows, where `python3` may only open the Microsoft Store
    python=python
    venv_bin="$tools/venv/Scripts"
    ;;
esac
if [ -x "$venv_bin/ruff" ]; then
  ruff_bin="$venv_bin/ruff"
elif command -v ruff >/dev/null 2>&1; then
  ruff_bin="$(command -v ruff)"
else
  "$python" -m venv "$tools/venv"
  "$venv_bin/pip" install --quiet ruff=="$RUFF_VERSION"
  ruff_bin="$venv_bin/ruff"
fi
"$ruff_bin" check .
"$ruff_bin" format --check .
if [ -x "$tools/actionlint" ]; then
  "$tools/actionlint" -color
elif command -v actionlint >/dev/null 2>&1; then
  actionlint -color
elif [ "${CI:-}" = "true" ]; then
  bash <(curl -fsSL "https://raw.githubusercontent.com/rhysd/actionlint/v$ACTIONLINT_VERSION/scripts/download-actionlint.bash") "$ACTIONLINT_VERSION" "$tools" >/dev/null
  "$tools/actionlint" -color
else
  echo "actionlint not installed; skipping workflow check locally" >&2
fi
