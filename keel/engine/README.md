# The engine for a host

The engine takes one work item and what happened to it, and says what is next. The host is the application that stores the item and does the work. The engine stores nothing and calls nobody.

## Running it

Every way takes the same JSON in UTF-8 and gives the same answer. It needs Python 3.12 or newer and nothing else.

- **Program:** `keel-engine step`, `keel-engine next` or `keel-engine prompt` (at the root of a checkout: `python3 -m keel.engine step`), with the request on standard input. A refusal ends it with status 1 and a sentence on standard error.
- **Service:** `keel-engine serve [address:port]`, by default `127.0.0.1:8080`, where port `0` picks a free one. It prints `listening on http://<address>:<port>`, then answers `POST /step`, `POST /next` and `POST /prompt` with status 200 and `GET /health` with `{"status": "ok"}`.
- **Image:** every release has one, for x86-64, under the name in Keel's main `README.md`, and a version is never replaced. For another processor or commit, build it from the `Dockerfile`, with `PYTHON_IMAGE` set to the pin in `keel/__init__.py`. By default it runs the service on port 8080, where its health check looks. With `step`, `next` or `prompt` as the command and `-i` it runs the program.

## A step

This starts an item and asks for a plan:

```json
{
  "item": "T-1",
  "title": "Add a dark mode",
  "event": {"type": "command", "command": "plan", "at": "2026-01-01T09:00:00Z", "now": "2026-01-01T09:00:00Z"},
  "config": {
    "accept": {"auto": false},
    "fix": {"max_auto_rounds": 2},
    "conflicts": {"auto_resolve": true, "max_rounds": 4},
    "retry": {"wait_minutes": [15, 30, 60]},
    "usage_limit": {"resume": true, "wait_minutes": 30}
  }
}
```

The answer is the new state document and the actions that the host carries out:

```json
{
  "state": {
    "schemaVersion": 1, "revision": 1, "item": "T-1", "title": "Add a dark mode",
    "state": "planning", "change": null, "version": null, "plan": null, "parts": [],
    "partOf": null, "note": "", "fixRounds": 0, "movedRounds": 0, "retryCount": 0,
    "limitWaits": 0, "since": "2026-01-01T09:00:00Z", "commandAt": "2026-01-01T09:00:00Z",
    "wait": null, "needsPerson": null, "lastFindings": [], "pastFindings": [],
    "reviewedVersion": null, "lastChecks": [], "lastChecksRun": null, "lastRun": null
  },
  "actions": [{"kind": "run_agent", "stage": "plan", "note": ""}]
}
```

A new item is `item`, any text or number that names it, `title`, and `partOf` when it is a part of another item. From then on send the stored document as `state` instead. A *change* is the work on an item, its *version* is what the change holds right now, and the host says what those are.

## Events

`event.type` is one of these. An event that does not count in the item's state leaves the state as it is and gives no action. Fields with `?` may be left out.

| `type` | Fields | Counts in |
|---|---|---|
| `command` | `command`: `plan`, `go`, `fix`, `review` or `split`. `note?`: text for the agent. `noteTooLong?`: that the host cannot keep the whole note, in words that say how much fits; then nothing starts and a person is asked, except with `split`. `at?`: when the person gave it; send it with every command of a person, so that a plan they asked for waits for their yes, whatever `autopilot` says. `auto?`: true when the host gives the command itself; it then renews no budget, and does nothing in `needs_person`, `awaiting_approval`, `split`, `accepted` and `closed`. `change?`, `version?`: what there is now, `null` when there is no open change | every state |
| `plan_done` | `plan`: the plan. `autopilot?`: whether work may start without a person's yes | `planning` |
| `round_done` | `status?`: `done` or `blocked`. `blocker?`, `error?`, `empty?`, `conflicts?`, `protected?` (paths that only a person may change, which the edits touch or without which a `blocked` agent cannot go on; not what the agent of finished work lists), `change?`, `version?` | `working`, `fixing` |
| `verify_done` | `version`: what was looked at. `checksPassed`: true only when all passed. `review?`: the result of the stage `review`, or `null` when there was none. `reviewComplete`: true only when the review saw all of the change. `checks?`: kept for the next fix, their output already cut to what the host can store. `protected`: the paths of the whole change that only a person may change, whoever made the edit, or an empty list. With any, a person accepts the change, whatever `accept.auto` says | `checking`, `reviewing` |
| `moved` | `version?`: the version now. `conflicts?`: whether it conflicts with its base | `checking`, `reviewing`, `accepting`, `ready` |
| `error` | `errorKind?`: `fatal`, `transient` or `usage_limit`. `message?`, `stage?` (the one to run again), `resetAt?` (when the usage limit ends) | `planning`, `working`, `fixing`, `checking`, `reviewing`, `split` |
| `refused` | `message`: why the change could not be accepted | `accepting`, `ready` |
| `accepted` | none | every state |
| `closed` | none | every state |

Every event, and the question [what is next](#what-is-next), may have `now`, the time in UTC such as `2026-01-01T09:00:00Z`. Without it the engine reads its own clock.

The `plan` of `plan_done` and the `review` of `verify_done` must fit the `schema` that [`prompt`](#prompts) gives for their stage; a plan has a `profile_reason` only when there were profiles. Of a plan the engine reads `status` (`blocked` when it cannot be done without an edit of the paths in `protected`, which only a person may change; with `ready` those are a remark), `questions` (each with `question` and `options`), `parts` (how many there are; the host also needs their `title`, `body` and `needs`) and `mechanisms` (what solves each problem, each with `problem`, `action` and `kind`). `action` is `improve`, `replace` or `new`, and `kind` is `logic`, `tool`, `process`, `test`, `document` or `setting`. A `new` one waits for a person's yes, unless its `kind` is `test`, `document` or `setting`. A split takes 2 to 10 parts.

## Actions

| `kind` | What the host does |
|---|---|
| `run_agent` | Run the agent of `stage` (`plan`, `implement` or `fix`) with `note`, then send `plan_done`, `round_done` or `error`. |
| `run_checks_and_review` | Run the checks and the review on the current version, then send `verify_done`, `moved` or `error`. |
| `notify` | Tell a person. `questions` are those of the plan; `state.needsPerson` has the `reason` and the next `step`, in which `{go}`, `{plan}` and the like stand for the commands as the person gives them. |
| `accept` | Accept the change at `state.version`, then send `accepted`, `moved` or `refused`. |
| `create_parts` | Create the parts of `state.plan` and store their ids in `parts`. |

## States

`new`, `planning`, `awaiting_approval`, `split`, `working`, `checking`, `reviewing`, `fixing`, `ready` (verified, a person accepts it), `accepting` (verified, the host accepts it), `accepted`, `needs_person`, `closed`.

## What is next

Nothing happens by itself to an item that waits, or that nobody has started. So the host asks from time to time what is next, with a clock of its own, and sends all its open items:

```json
{
  "now": "2026-01-01T09:00:00Z",
  "config": {"autopilot": {"enabled": true, "max_parallel": 2}},
  "items": [
    {"item": "T-1", "state": {"state": "working", "note": "", "wait": {"kind": "usage_limit", "until": "2026-01-01T08:30:00Z", "stage": "implement"}}},
    {"item": "T-3", "startable": true},
    {"item": "T-2", "startable": true}
  ]
}
```

The answer says which events to send, each as a [step](#a-step) of its item. Nothing changes before that:

```json
{
  "next": [
    {"item": "T-1", "reason": "usage_limit", "event": {"type": "command", "command": "go", "auto": true}},
    {"item": "T-3", "reason": "autopilot", "event": {"type": "command", "command": "plan", "auto": true}}
  ]
}
```

It gives, in this order, the news in `event`, the command again for each wait that is over, and with autopilot a plan for new items, in the order in which they were sent, while fewer than `max_parallel` are being worked on. Of an item the host says, beside `item` and its stored `state`, of which `state`, `wait` and `note` are enough here:

| Field | What it says |
|---|---|
| `startable?` | Autopilot may start it. Say so only when somebody who may ask for work wants it, and nothing that it needs is still open. |
| `held?` | A person holds it back: it does not start, resume or go on after `moved`. A round under way is not stopped. |
| `event?` | What the host found out about it that the engine has not heard yet, such as a lost run. |

## Settings

The engine reads `accept.auto`, `fix.max_auto_rounds`, `conflicts.auto_resolve`, `conflicts.max_rounds`, `retry.wait_minutes`, `usage_limit.resume` and `usage_limit.wait_minutes` for a step, and `autopilot.enabled` and `autopilot.max_parallel` for what is next. Send all of them in `config`; more may be there. With `autopilot.enabled`, also send `autopilot` as true with `plan_done`.

## Prompts

`POST /prompt` takes `stage` (`plan`, `implement`, `fix` or `review`) and `context`, and answers with `prompt`, with `schema`, the JSON Schema that the result of the stage must fit, and with `standard`, the rules and practices that every stage follows on every host. `context` may hold the texts `title`, `body`, `discussion`, `note`, `plan`, `check_results`, `findings`, `diff` and `since`, `limit` (`what`, such as `whole result`, and `bytes`: how long the agent's answer may be), the list `protected_paths`, the list `checks` (each with `name`, `run`, `slow` and, when only some systems can run it, `systems`, a list of `linux`, `macos` and `windows`) and `profiles` (by name, each with `when`). The prompts are for agents that work in a checkout: a host whose agents have none writes its own, with `standard` in them as it is, and asks its model for `schema`.

A first review looks at the whole change, and a later one only at the earlier findings and at what the edits since then did, so that the rounds come to an end. For a `review` of a state with a `reviewedVersion`, send in `since` all that changed since that version, or nothing when you do not have all of it: then the review looks at everything again. In either case send in `findings` those of `lastFindings` and then of `pastFindings`, numbered from 1 through both. The review then says of each finding whether it is an `earlier` one, with its `number`, comes from an `edit`, or was `missed`. The engine keeps count of them, and leaves a `blocking` one that was `missed` to a person, as it does every `consent`: something new that nobody agreed to. A finding that is `existing` is a weakness from before the change: like a `suggestion` it does not hold the change back, and the host shows it to the person apart from the suggestions. The checkout of a `review` must be the project without the change, so that nothing in the change can steer its own review.

## Refusals

The service refuses with `{"error": "..."}`:

| Status | When |
|---|---|
| 400 | The request is unusable, such as not JSON or a field of the wrong type. |
| 404 | Unknown path. |
| 405 | Wrong method for the path. |
| 408 | The body did not arrive within the 30 seconds that a whole request has. When they run out before the body, the connection is just closed. |
| 411 | No `Content-Length`, also for a body sent in chunks. |
| 413 | The body is over 8 MiB. |

Some clients send JSON in chunks unless told otherwise: in .NET, call `LoadIntoBufferAsync()` on the content before you send it.

## What the host does

- Store the state and the actions together, so that no action gets lost.
- Refuse a write on an old `revision`: of two events at once, the second is sent again with the new state.
- Count tokens and time.
- Close what ended: send `accepted` also when a person accepted the change, and `closed` when an item is given up, or when a split one has all its parts done.
- Keep every word of a person about an item, also the `note` of a command, and send it in `discussion` of each later [prompt](#prompts): the state keeps only the last note, and a review that does not see a yes asks for it again.
- When a check ended without a result, send no `verify_done`: a missing `version` counts as a change that moved. Send an `error` that names the check, `fatal` when it may be the settings and another run would end alike.
- Report any other lost run as an `error` event with `errorKind` `transient`.
- Ask [what is next](#what-is-next) every few minutes, or when a `wait` ends, and send the events that it gives. One item is also asked about this way, without autopilot.
- Keep the service on a private network: it asks nobody who they are.
