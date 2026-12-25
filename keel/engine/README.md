# The engine for a host

The engine takes one work item and what happened to it, and says what is next. The host is the application that stores the item and does the work. The engine stores nothing and calls nobody.

## Running it

Every way takes the same JSON in UTF-8 and gives the same answer. It needs Python 3.12 or newer and nothing else.

- **Program:** `keel-engine step` or `keel-engine prompt` (at the root of a checkout: `python3 -m keel.engine step`), with the request on standard input. A refusal ends it with status 1 and a sentence on standard error.
- **Service:** `keel-engine serve [address:port]`, by default `127.0.0.1:8080`, where port `0` picks a free one. It prints `listening on http://<address>:<port>`, then answers `POST /step` and `POST /prompt` with status 200 and `GET /health` with `{"status": "ok"}`.
- **Image:** every release has one, for x86-64, under the name in Keel's main `README.md`, and a version is never replaced. For another processor or commit, build it from the `Dockerfile`, with `PYTHON_IMAGE` set to the pin in `keel/__init__.py`. By default it runs the service on port 8080, where its health check looks. With `step` or `prompt` as the command and `-i` it runs the program.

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
    "wait": null, "needsPerson": null, "lastFindings": [], "lastChecks": [], "lastRun": null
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
| `round_done` | `status?`: `done` or `blocked`. `blocker?`, `error?`, `empty?`, `conflicts?`, `protected?` (paths that only a person may change), `change?`, `version?` | `working`, `fixing` |
| `verify_done` | `version`: what was looked at. `checksPassed`: true only when all passed. `review?`: `verdict` (`approve` or another) and `findings`, each with a `severity` (`blocking` or another). `reviewComplete`: true only when the review saw all of the change. `checks?`: kept for the next fix | `checking`, `reviewing` |
| `moved` | `version?`: the version now. `conflicts?`: whether it conflicts with its base | `checking`, `reviewing`, `accepting`, `ready` |
| `error` | `errorKind?`: `fatal`, `transient` or `usage_limit`. `message?`, `stage?` (the one to run again), `resetAt?` (when the usage limit ends) | `planning`, `working`, `fixing`, `checking`, `reviewing`, `split` |
| `refused` | `message`: why the change could not be accepted | `accepting`, `ready` |
| `accepted` | none | every state |
| `closed` | none | every state |

Every event may have `now`, the time in UTC such as `2026-01-01T09:00:00Z`. Without it the engine reads its own clock.

Of a plan the engine reads `protected` (paths that only a person may change), `questions` (each with `question` and `options`), `parts` (how many there are; the host also needs their `title`, `body` and `needs`) and `mechanisms` (what solves each problem, each with `problem`, `action` and `kind`). `action` is `improve`, `replace` or `new`, and `kind` is `logic`, `tool`, `process`, `test`, `document` or `setting`. A `new` one waits for a person's yes, unless its `kind` is `test`, `document` or `setting`. A split takes 2 to 10 parts.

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

## Settings

The engine reads `accept.auto`, `fix.max_auto_rounds`, `conflicts.auto_resolve`, `conflicts.max_rounds`, `retry.wait_minutes`, `usage_limit.resume` and `usage_limit.wait_minutes`. Send all of them in `config`; more may be there.

## Prompts

`POST /prompt` takes `stage` (`plan`, `implement`, `fix` or `review`) and `context`, and answers `{"prompt": "..."}`. `context` may hold the texts `title`, `body`, `discussion`, `note`, `plan`, `check_results`, `findings` and `diff`, `limit` (`what`, such as `whole result`, and `bytes`: how long the agent's answer may be), the list `protected_paths`, the list `checks` (each with `name`, `run` and `slow`) and `profiles` (by name, each with `when`). The prompts are for agents that work in a checkout: a host whose agents have none writes its own prompts and uses `step` alone. The checkout of a `review` must be the project without the change, so that nothing in the change can steer its own review.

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
- Report a lost run as an `error` event with `errorKind` `transient`.
- When `state.wait.until` has passed, give the command again with `auto` true and `state.note` as its `note`: `go` for the `stage` `implement`, else the stage's own name.
- Keep the service on a private network: it asks nobody who they are.
