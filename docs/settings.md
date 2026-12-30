# Settings

Keel works without changing anything here. Come back when you want it to do more.

Your settings are in the file `.keel/config.json` of your project. After a change, run `keel doctor`. It tells you what is wrong or missing. Lines marked `CHECK` are about things that it cannot see, so look at those yourself.

**What do you want to do?**

- [Understand the settings file](#the-basics)
- [Let Keel merge by itself](#let-keel-merge-by-itself)
- [Let Keel start work by itself](#let-keel-start-work-by-itself)
- [Put an issue on hold, or first in line](#put-an-issue-on-hold-or-first-in-line)
- [Protect files](#protect-files)
- [Choose the AI model](#choose-the-ai-model)
- [Make the checks faster](#make-the-checks-faster)
- [Check on Windows and macOS too](#check-on-windows-and-macos-too)
- [Notice when the main branch breaks](#notice-when-the-main-branch-breaks)
- [Work on your computer and on GitHub](#work-on-your-computer-and-on-github)
- [Set up another computer](#set-up-another-computer)

## The basics

A small settings file looks like this:

```json
{
  "version": 1,
  "model": "claude-sonnet-5-6",
  "accept": { "gate": "github" },
  "hosts": { "github": { "app": "my-keel-app" } },
  "setup": ["npm ci"],
  "checks": [
    { "name": "test", "run": "npm test" },
    { "name": "lint", "run": "npm run lint" }
  ]
}
```

- `model` is the AI model that does the work.
- `setup` gets your project ready, such as installing its packages.
- `checks` are the commands that must pass before a change is accepted.
- `accept.gate` says that GitHub checks every change before it goes in.
- `app` is the name of your GitHub App.

The examples below show only the part to add or change.

`keel` stands for `python3 /path/to/keel/cli/keel`, with the folder where you cloned Keel. To type just `keel`, install it with `pipx install git+https://github.com/phuongnse/keel@<tag>`.

## Let Keel merge by itself

```json
"accept": { "gate": "github", "auto": true }
```

Keel then merges a change on GitHub once its checks and its review have passed. A change to a protected file still waits for you.

On your computer, Keel never commits or merges.

## Let Keel start work by itself

```json
"autopilot": { "enabled": true, "max_parallel": 2 }
```

Keel then picks up open issues on GitHub without a command, here two at a time. It still asks you when the plan has a question, needs a protected file, or brings in something new.

To limit it to the milestone that is due first:

```json
"hosts": { "github": { "autopilot_scope": "milestone" } }
```

When you comment `/keel plan` yourself, Keel always waits for your next command.

## Put an issue on hold, or first in line

Name the labels of your project that mean this:

```json
"hosts": {
  "github": {
    "labels": { "on-hold": { "hold": true } },
    "priority": ["urgent", "keel:ci", "keel:flaky"]
  }
}
```

- **On hold:** Keel does not start the issue by itself. Your own command, such as `/keel go`, still does.
  - A step that is already running goes on, and its change may still be merged.
  - Work that is waiting, such as for a usage limit, stays paused until you take the label off. Until then, Keel also does not look again at a change that moved or got a conflict.
- **First in line:** autopilot takes these first, from left to right.

Create the labels on GitHub too, spelled the same way. Keep `keel:ci` and `keel:flaky` in the list. Keel gives them to issues that it opens itself: for tests that keep failing, and for tests that fail only sometimes.

## Protect files

```json
"protected_paths": ["LICENSE", "billing/**"]
```

A change to these files always waits for you. `billing/**` means everything in the folder `billing`. `.github/**` and `.keel/**` are always protected.

## Choose the AI model

`model` is for all work. With `profiles`, some work gets another one:

```json
"profiles": {
  "normal": { "when": "Most changes." },
  "small": {
    "when": "Small and easy changes.",
    "stages": { "implement": { "model": "claude-haiku-5-5" } }
  }
},
"default_profile": "normal"
```

Keel picks the profile that fits when it plans, and the plan tells you which one and why. `default_profile` is the one for work without a plan.

Next to `implement`, the stages `fix` and `review` can have settings of their own. Each takes a `model`, an `effort`, and `timeout_minutes`.

## Make the checks faster

For example, this check runs only before a change is accepted, and not at all when only documents changed:

```json
"checks": [
  { "name": "browser", "run": "npm run e2e", "slow": true, "unaffected_by": ["**/*.md"] }
]
```

What you can add to a check:

| Setting | What it does |
|---|---|
| `"group": "name"` | Checks in different groups run at the same time. |
| `"shards": 4` | Splits one check into four jobs. Your command reads its part from `KEEL_SHARD`, such as `1/4`. Not together with `group`. |
| `"slow": true` | Agents skip this check while they work. It still runs before a change is accepted. |
| `"unaffected_by": ["**/*.md"]` | Skips the check when only these files changed. `**/` means in any folder. |

A check can also compare with the version before the change: its commit is in `KEEL_BASE_SHA`.

On GitHub, Keel can also keep what `setup` downloads for the next time. Name the folders, and the files that say when to download again:

```json
"hosts": {
  "github": { "cache": { "paths": ["~/.npm"], "key_files": ["package-lock.json"] } }
}
```

[The checks after each merge](#notice-when-the-main-branch-breaks) save it. If you have a workflow of your own there, add the step that [this file](../cache/action.yml) shows at its top instead.

## Check on Windows and macOS too

```json
"checks": [
  { "name": "test", "run": "npm test", "systems": ["linux", "macos", "windows"] }
]
```

GitHub then runs the check on each of these systems. Without it, the check runs on Linux there. Your computer can only run the checks for its own system, and Keel tells you which ones are left.

## Notice when the main branch breaks

Two changes can each be fine and still break something together.

- **Run the same checks after each merge.** Call [`checks.yml`](../.github/workflows/checks.yml) from a workflow that runs when your main branch changes.
- **Get an issue when they fail.** List your workflow files in `hosts.github.watch_workflows`. Keel opens an issue when one stays red, or passes only on a second try.
- **Run slow workflows less often.** Add `{ "workflow": "nightly.yml", "every": 10 }` to `hosts.github.after_workflows`, and Keel starts that one after every 10 commits.

## Work on your computer and on GitHub

With `"accept": { "gate": "github" }`, which the setup adds, you can start on your computer and finish on GitHub:

1. **On your computer,** you plan and make the change. Only the quick checks run.
2. **You commit it** and run `keel local handover`. Put the text that it prints into your pull request.
3. **On GitHub,** comment `/keel review`. All checks and the review run there.

Without this setting, work that you do on your computer is also fully checked and reviewed there. The commands on GitHub work either way.

An agent on your computer could skip Keel. Only the rules of your repository on GitHub can really hold a change back.

## Set up another computer

Run `keel doctor` there. It lists what is missing.

To have it name the programs that your project needs, and to have everybody use the same version of Keel, add:

```json
"keel": "0.1.0-alpha.1",
"tools": [{ "name": "node", "install": "Get it from https://nodejs.org" }]
```

Keel looks for a program with that `name`. If there is none, add `run`, a command that works only when the tool is there. If only some systems need it, add `systems`, such as `["windows"]`.

Also good to know:

- The review on your computer needs Claude Code, signed in.
- On Windows, install [Git for Windows](https://gitforwindows.org) too.
