---
name: request
description: Turn a task or feature into small, well-scoped GitHub issues using Keel's exact labels, scope, and blocked-by relationships. Use when filing issues for Keel (or on Keel itself).
---

# Request a change for Keel

Read `.keel/config.json` first to see `autopilot.enabled`, `autopilot.scope`, `autopilot.priority`, and `autopilot.labels`.

## Labels

A label in `autopilot.labels` with `"hold": true` keeps autopilot off the issue, and `autopilot.priority` gives the order. Keel files `keel:ci` and `keel:flaky` issues by itself. Beyond those, use the repository's own labels.

## Scope & sizing

- Each issue should describe one observable change that fits in a single coding session and can be verified by project checks.
- If `autopilot.scope` is `"milestone"`, assign the target milestone so autopilot picks it up. If `null`, any unheld open issue from a trusted author may start immediately.
- If an issue must touch a protected path (`.github/**`, `.keel/**`), label it `hand-made` or split the protected part out.

## Filing with `gh`

```sh
gh issue create --title "<outcome>" --label "<kind>[,<extra>]" --body "<context, expected behavior, verification>"
```

To declare a dependency so autopilot waits until `#<blocker>` closes, mark the issue as blocked by it on GitHub (**Relationships** on the issue page, or the issue dependencies API). Keel reads only that relationship, not text in the body.
