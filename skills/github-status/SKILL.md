---
name: github-status
description: Show the current state of Keel's GitHub issues, pull requests, waits, and autopilot queue in this repository. Use when asked what Keel is doing or why a run stopped.
---

# What Keel does on GitHub

Run `keel status --json` in the repository root; it changes nothing. `keel` is a program: when this machine has none, run `python3 ../../cli/keel` instead, a path that starts at the folder of this file (Python 3.12+, on Windows `python`).

Summarize concisely:
- **Running / active:** open issues and pull requests with their current state (`planning`, `working`, `checking`, `reviewing`, `fixing`, `accepting` while GitHub waits to merge, `ready` for a person to merge, always so when it touches a protected path).
- **Needs a person:** items in `needs_person` with their exact reason and next command (`/keel plan`, `/keel go`, `/keel fix`, `/keel review`, `/keel split`, or manual action), and items in `awaiting_approval`, whose plan waits for `/keel go`.
- **Split:** items in `split` wait for the issues listed as their parts.
- **Waiting:** items paused for a usage limit or a retry, and those with `hold`, which a label holds back.
- **Autopilot:** when enabled, show `scope`, `max_parallel`, and the next eligible issues.
