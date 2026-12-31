---
name: local-work
description: Take a change on this machine through Keel's whole process — plan, the person's yes, change, checks and an independent review — with the standard and the decisions that Keel has everywhere. Use before you change anything in a repository that has .keel/config.json, however small, and whenever somebody asks there for a review or check of work that is already done or under way, instead of another review.
---

# Work through Keel on this machine

Run `keel local <command>` in the repository. `keel` is a program: when this machine has none, run `python3 ../../cli/keel` instead, a path that starts at the folder of this file (Python 3.12+, on Windows `python`). Each answer is JSON: do what its `next` says, until the state is `ready` or, where the project has a gate, the item is handed over. The engine decides, not you.

On a machine that is new to this repository, such as after a fresh clone, run `keel doctor` first, and tell the person every line that is not `OK`.

1. **Before:** `plan --title "<outcome>" --request "<what the person asked for, in full>"`. Write the plan, hand it in with `result <file>`, and show the person what changes, what solves each problem today, whether that is improved, replaced or new, and what you leave out.
2. **During:** `go` only after the person said yes to this plan. When the work needs something that the plan does not have, hand in a result that is `blocked` instead of adding it.
3. **After:** `check` runs the project's checks and a reviewer that knows nothing of this session. It may take long, so run it in the background. Never judge your own change in its place, and never edit the item in `.git`.

Where the project has a gate (`accept.gate`), the full checks and the review are the gate's: here `check` runs only the quick checks. Then the person commits, and `handover` ends the item here and prints the request, what was decided and the plan. Put that text, as it is, where the gate reads it, and leave the change to the gate from then on. `check --review` gives an early review when the person wants one, but counts for nothing at the gate.

When an answer names `notCheckedHere`, those checks need another system than this machine has. Tell the person, since nothing here has run them.

For work that is already there, start with `review --title "<outcome>" --request "<what it is for>"`, with `--base <commit>` when some of it is committed.

`go`, `fix`, `review` and `split` are the person's commands: give them only when the person chose them. As the note, write the decision in one or two sentences for whoever reads the change at the gate: what was agreed, with the person's yes or no and what is to be done, and which protected files it covers. No quotes and no log. `status` says again where the item stands, and `close` gives it up. Whenever an answer has `onlyThePersonMayChange`, name those files to them. Whenever an answer has `weaknessesFromBefore`, tell them about each, apart from the suggestions: they do not hold the change back. At `ready`, tell the person, who decides on the commit.

How much planning a change needs is the person's to say: for a small one they may give `go --title "<outcome>" --request "<...>"` at once. The checks and the review are never left out, and it is never you who calls a change small.

Nothing on this machine can hold back an agent that skips these steps: only a gate can.
