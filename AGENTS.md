# Working on Keel

Keel is a minimal workflow engine that carries work from request to accepted change with coding agents. Standard library only (Python 3.12+).

## Verify

```sh
python3 -m unittest discover -s tests -t .
scripts/lint.sh  # on Windows, from Git Bash
claude plugin validate --strict .
```

## How Keel Works

Pipeline flow:

`route` → `agent` (`plan`/`implement`/`fix`) → `publish` → `verify` → `review` (read-only) → `report` (and `maintain` for `issues`, `push`, `schedule`, `workflow_dispatch`).

On GitHub a change is a pull request and its version is the head commit. The rules of the base branch are the gate: Keel reports `keel/checks` and `keel/review` on the commit it looked at and turns on auto-merge, and GitHub does the rest. These two statuses also say what Keel is doing with the change, and link to the state comment. On a person's own machine a change is what the checkout holds and its version is the tree of that; the person commits it, or hands it over to the gate, which alone judges it then. Every host gets the standard and the decisions from the engine and has none of its own. Jobs that run agents or repository code only read; jobs that write run neither.

| Job | Single mechanism |
|---|---|
| Version & pins (`PYTHON`, `PYTHON_IMAGE`, `RUNNER`, `RUNNERS`, `CLAUDE_CODE`) | `keel/__init__.py` |
| CLI & pipeline entrypoints | `keel/cli.py`, `keel/__main__.py`, `cli/` |
| Config schema, defaults & validation | `keel/config.py` |
| Path globs & protected paths | `keel/globs.py` |
| Git helpers, without a server | `keel/gitutil.py` |
| JSON schema validation | `keel/schema.py` |
| Secret redaction | `keel/redact.py` |
| Clipping, escaping & wrapping untrusted text, printing it in a run log, and naming models | `keel/textutil.py` |
| GitHub REST/GraphQL client, rate-limit waits & the login of Keel's App | `keel/github.py` |
| Agent runtimes & providers | `keel/runtimes/` |
| Single item state document (`<!-- keel:state -->`) and how much fits in it | `keel/state.py` |
| Pure decisions & the new state document | `keel/engine/decide.py` |
| How to build, wherever Keel runs (`standard.md`), prompts & result schemas | `keel/engine/prompts.py`, `keel/engine/prompts/` |
| Engine requests, their checks, the isolated subprocess & what every host here makes of results | `keel/program.py`, `keel/engine/__init__.py`, `keel/engine/__main__.py`, `keel/engine/cli.py` |
| Engine over HTTP | `keel/serve.py` |
| What a host sends the engine and gets | `keel/engine/README.md` |
| Engine image | `Dockerfile`, `.dockerignore` |
| Prompt context fetching from GitHub API | `keel/context.py` |
| Agent execution, the second run after an unusable result & patch capture | `keel/agent.py` |
| Setup, project checks and their jobs | `keel/checks.py`, `.github/workflows/checks.yml`, `cache/` |
| Running programs, and shell commands in bash on every system | `keel/shell.py` |
| Patch apply, commit & push to GitHub | `keel/publish.py` |
| The host on a person's own machine | `keel/local.py` |
| What is next among all items (their news, resume/retry, autopilot) | `keel/engine/next.py` |
| What labels and milestones mean for that | `keel/sweep.py` |
| Pipeline job handlers, reading open items & the cache key | `keel/runner.py` |
| CI on the default branch: runs, and issues for failures | `keel/watch.py` |
| Local status summary | `keel/status.py` |
| `keel init` & `keel doctor` | `keel/scaffold.py`, `keel/doctor.py`, `keel/templates/` |
| Pipeline jobs, their permissions and App tokens | `.github/workflows/pipeline.yml`, `.github/workflows/pipeline-agent.yml` |
| Naming the work item of an event | `item/` |
| Keel on this repository, and the list of its checks | `.github/workflows/keel.yml`, `.keel/` |
| Running those checks on main, CodeQL, lint & tests | `.github/workflows/ci.yml`, `.github/workflows/codeql.yml`, `scripts/`, `tests/` |
| Releases & packaging | `.github/workflows/release.yml`, `.github/release.yml`, `pyproject.toml`, `LICENSE` |
| Plugin & its skills | `.claude-plugin/`, `skills/` |
| What Keel is and how to start | `README.md` |
| Settings that people change, and what for | `docs/` |
| How to work on Keel | `AGENTS.md`, `.claude/` |
| Git settings | `.gitattributes`, `.gitignore` |

## Hard Rules

They hold wherever Keel runs, so they name no host. A new problem breaks one of them, or it is not a rule's problem. The tests named with a rule hold as much of it as a test can, and an agent in the pipeline may not change those files. The review holds the rest, such as whether a problem got a second mechanism.

1. **One mechanism per problem.** What that means is in the [standard](keel/engine/prompts/standard.md), which this repository follows too. Every plan and change says, for each problem, what solves it today (the table above) and whether it improves that, replaces it or is new. All else that is new, such as logic, a tool or a process, needs a person's yes first (`tests/test_security.py`).
2. **Said once, true, and easy to read.** As the standard says, and in plain English. `README.md` and `docs/` are for people. This file, `keel/engine/README.md`, the prompts and the skills are for agents and developers. Comment code only to explain why. What a test can hold needs no text (`tests/test_docs.py`).
3. **No more power than the job needs.** Each part may do only what its own work takes. Whatever an agent or a stranger wrote is not trusted until it is checked (`tests/test_security.py`, `tests/fakes.py`).
4. **Accepted only as verified.** What is accepted is the very version that the checks and the review looked at. Missing evidence, or a person's objection, means no. One gate decides, at the place where the change goes in (`tests/test_rules.py`, `tests/test_gate.py`).
5. **The core knows no host.** The engine depends on no host, system or model. Everything runs on Linux, macOS and Windows with the standard library alone (`tests/test_rules.py`, `tests/test_platform.py`, `pyproject.toml`, `scripts/lint.sh`).
6. **Every item comes to an end.** Keel or a person always has the turn. Work is never stuck, lost or repeated for ever. In doubt Keel asks, then waits, and the person's word is final (`tests/test_rules.py`, `tests/test_gate.py`).

## Release & Versioning

Versions follow SemVer: `0.1.0-alpha.N` → `0.1.0-rc.N` → `0.1.0` (`1.0.0` when the public contract freezes). Until then the state schema is edited in place. A promise that only GitHub or an agent can break gets a scenario in `scripts/sandbox.py`.

A release goes in this order, a prerelease too:

1. **Version:** a pull request of its own moves `__version__`, the two files that repeat it, and the examples in the documents. No other pull request touches it.
2. **Sandbox:** `python3 scripts/sandbox.py <commit>` passes on the merged commit. When it does not, the correction is a new commit, which is tried again.
3. **Tag:** the owner decides on every tag, `v` and the version, on that very commit. The rest happens by itself: tests, the image and the notes.
4. **Notes:** read them, and correct what is in the wrong part. They come from the titles and labels of the pull requests. One that Keel opens has the labels of its issue; whoever opens one by hand labels it. `breaking` stands for what somebody who uses Keel has to change, and that pull request says how.
5. **Pins:** this repository moves to the version, in `keel_ref` and in `keel` of its settings, in a pull request after the tag. Production repositories pin regular releases.
