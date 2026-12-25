---
name: status
description: Show the current state of Keel issues, pull requests, waits, and autopilot queue in this repository. Use when asked what Keel is doing or why a run stopped.
---

# Keel status

Run `python3 <base directory of this skill>/../../cli/keel status --json` in the repository root (read-only; changes nothing; on Windows use `python`).

Summarize concisely:
- **Running / active:** open issues and pull requests with their current state (`planning`, `working`, `checking`, `reviewing`, `fixing`, `accepting` while GitHub waits to merge, `ready` for a person to merge).
- **Needs a person:** items in `needs_person` with their exact reason and next command (`/keel plan`, `/keel go`, `/keel fix`, `/keel review`, or manual action), and items in `awaiting_approval`, whose plan waits for `/keel go`.
- **Split:** items in `split` wait for the issues listed as their parts.
- **Waiting:** items paused for usage limit reset, or a retry.
- **Autopilot:** when enabled, show `scope`, `max_parallel`, and the next eligible issues.
