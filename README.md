# Keel

**A minimal workflow engine that carries work from request to accepted change with coding agents.**

Most agent workflows grow heavy quickly: long rulebooks, endless checklists, and extra automation piled on top of old automation. Keel takes the opposite path and keeps the loop small and clear:

`plan` → `implement` → `checks` → `review` → `accept`

- **Few rules, held by tests.** The [hard rules](AGENTS.md#hard-rules) start with one mechanism per problem.
- **Fewer interruptions, honest stops.** Agents make low-risk default decisions on their own and note them. When something is genuinely ambiguous, blocked, or conflicts with what a person asked for, Keel stops and asks instead of guessing on your behalf.
- **Safety in code, not reminders.** Permission boundaries, secret redaction, protected paths, and workflow checks are enforced by tests and runtime isolation — not by asking agents to remember pages of rules.
- **Independent second look.** Before accepting a change automatically, a fresh read-only review checks three things: real bugs and security issues, meaningful tests, and whether each problem still has one mechanism. A plan that brings a new one waits for a person, unless it is a test, document or setting that comes with a solution and so is part of it.
- **Plain JSON core.** The decision engine (`keel/engine/`) has no network or platform dependencies, so it can run standalone behind any host or coding agent.

## Quick start

### Claude Code + GitHub

1. Install the plugin:

   ```text
   /plugin install keel --marketplace phuongnse/keel
   ```

   Ask Claude to set up Keel (runs the `setup` skill), or run `python3 cli/keel init` to add `.keel/config.json` and `.github/workflows/keel.yml`.
2. Create a GitHub App for Keel, then run `keel doctor` and do what it says until nothing is marked `FAIL`: it says how GitHub and the repository must be set up.
3. Start working from an issue or pull request:

   - `/keel plan [note]` — draft or revise a plan
   - `/keel go [note]` — implement, run checks and review; with `accept.auto`, GitHub then merges it
   - `/keel fix [note]` — address feedback or failing checks on a pull request
   - `/keel split` — file the parts of a plan that splits the change as issues of their own
   - `/keel review` — run the read-only review on demand

On a pull request, the statuses `keel/checks` and `keel/review` say what Keel is doing with it, and link to the comment that has the next step and the log.

The description of a pull request that Keel opened names the models that implemented and fixed it; on your own pull request, the message of Keel's commit does.

You may push to a pull request or comment on it at any time: Keel looks again at whatever changed. To stop a merge, close the issue, request changes on GitHub or turn the pull request into a draft.

A new pull request gets the labels, milestone and assignees of its issue. With `autopilot.scope` set to `milestone`, autopilot works on the open milestone that is due first.

### What it can do besides

All of it is off until `.keel/config.json` asks for it:

| Setting | What it does |
|---|---|
| `profiles`, `default_profile` | Another model, effort or time-out for some issues. The plan picks the profile whose `when` fits, and shows it, why it fits and which models are expected to work. |
| `fix` in `stages`, also in those of a profile | Another model, effort or time-out for fixes than for `implement`. |
| `group`, `shards` and `slow` on a check | Run groups of checks side by side, or one check in `n` jobs with `KEEL_SHARD=<k>/<n>`. Every check gets the commit it branched from in `KEEL_BASE_SHA`. Agents leave slow checks to the pipeline. |
| `unaffected_by` on a check | Skip it when the change touches only these paths. |
| `cache` | Restore what `setup` downloads. Your CI saves it with `phuongnse/keel/cache` and `save: true`. |
| `accept.after_workflows` | Start a workflow on the default branch every few commits. |
| `autopilot.watch_workflows` | File an issue when CI stays red or passes only when run again. |

With autopilot on, a plan that autopilot started goes on without you, unless it has a question, needs a protected path or brings new logic, a new tool or a new process. If it has parts, they are filed by themselves, and the issue closes when they are done. After your own `/keel plan`, Keel always waits for your `/keel go`, or `/keel split` when the plan has parts.

Local helpers: `keel init`, `keel doctor`, and `keel status` (`--json` for scripts).

Keel runs on Linux, macOS and Windows. On Windows, type `python` where these docs say `python3`, and install [Git for Windows](https://gitforwindows.org): project checks run in the bash it ships.

### Standalone engine

An application of your own can use the decision engine as a program or over the network: see [the engine for a host](keel/engine/README.md). Each release, prereleases too, publishes it as the image `ghcr.io/phuongnse/keel-engine:<version>`, where `<version>` is the tag without its `v`.

## Versioning

See [Release & Versioning](AGENTS.md#release--versioning).

## License

MIT
