# Keel

**You say what you want. Keel gets it built, tested and reviewed by coding agents, and asks you when a decision is yours.**

One agent plans and builds. Another one, which did not write the code, reviews it. A change is ready only when its tests and its review have passed.

## How it works

```text
You ask → Plan → You agree → Build → Test → Review → Ready
                               ↑              │
                               └─ Fix ────────┘
```

Keel stops and asks you when:

- your request can be understood in more than one way
- the plan brings in something new, such as another tool
- the change touches a file that you [protected](docs/settings.md#protect-files)
- the problem is still there after a few fixes

## Where it runs

| Where | How you use it |
|---|---|
| **GitHub** | Comment on an issue. Keel opens a pull request. |
| **Your computer** | Work with your own coding agent. Keel guides it and checks the result. |
| **Your own application** | For developers: your application does the work, and [Keel's engine](keel/engine/README.md) tells it what comes next. |

The rules are the same everywhere.

## Get started on GitHub

You need:

- Python 3.12 or newer, git, and the [GitHub CLI](https://cli.github.com), signed in with `gh auth login`
- a Claude subscription or an Anthropic API key: on GitHub, Keel's agents run on Claude
- any coding agent, to help you with the setup

Then:

1. **Get Keel.**

   ```sh
   git clone https://github.com/phuongnse/keel
   ```

2. **Set it up.** Open your own project in your coding agent, and tell it this, with the real path of the folder you just cloned:

   > Set up Keel in this project. Follow `/path/to/keel/skills/github-setup/SKILL.md`.

   It goes through everything with you: which tests to run, a GitHub App that lets Keel act in your repository, and the keys, which are kept as GitHub secrets.

3. **Check it.** Run this in your project. It lists what is missing and how to fix it.

   ```sh
   python3 /path/to/keel/cli/keel doctor
   ```

4. **Put it on GitHub.** Commit the two new files, `.keel/config.json` and `.github/workflows/keel.yml`, and get them onto your main branch.

5. **Try it.** Open an issue and comment `/keel plan`. Read the plan, then comment `/keel go`.

On Windows, type `python` instead of `python3`.

## Commands on GitHub

Write them as a comment on an issue or pull request. You can add a note after any of them, such as `/keel fix Use the shorter name`.

| Command | What happens |
|---|---|
| `/keel plan` | Keel writes a plan, and waits for you. |
| `/keel go` | Keel builds it, tests it and has it reviewed. |
| `/keel fix` | Keel corrects the change. |
| `/keel review` | Keel tests and reviews the change again. |
| `/keel split` | Keel turns a large plan into several smaller issues. |

**You merge, unless you tell Keel to.** It can merge by itself once you turn that on. A change to a protected file always waits for you.

**To stop a merge,** close the issue, request changes, or turn the pull request into a draft.

## Work on your computer

Tell your coding agent:

> Do this through Keel. Follow `/path/to/keel/skills/local-work/SKILL.md`.

Your agent shows you a plan first, and starts after your yes. You decide what to commit. What Keel checks on your computer depends on your project:

- **It uses Keel on GitHub, as set up above:** only the quick checks run here. All checks and the review run [on your pull request](docs/settings.md#work-on-your-computer-and-on-github).
- **It does not:** all checks and the review run here. The review needs Claude Code, signed in. Create the file `.keel/config.json` yourself, from the [example](docs/settings.md#the-basics) without its `accept` and `hosts` lines.

If your agent can load skills, point it at Keel's `skills` folder once, and you no longer need to name the file. In Claude Code, run `/plugin install keel --marketplace phuongnse/keel`.

## Read more

- [Settings](docs/settings.md): merge automatically, start work without a command, choose models, and more
- [Use the engine in your own application](keel/engine/README.md). It is also a ready-made image: `ghcr.io/phuongnse/keel-engine:<version>`, where the version is that of a release without its `v`, such as `0.1.0-alpha.4`
- [Work on Keel itself](AGENTS.md)

Keel is an early version, and things may still change. [MIT license](LICENSE).
