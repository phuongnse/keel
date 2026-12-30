---
name: github-request
description: Turn a task or feature into small, well-scoped GitHub issues with the labels, scope and blocked-by relationships that Keel reads. Use when filing issues for Keel (or on Keel itself).
---

# Request a change on GitHub

Read `.keel/config.json` first to see `autopilot.enabled` and, under `hosts.github`, `autopilot_scope`, `priority` and `labels`.

## Labels and milestones

What each one is for stands in its description on GitHub, so read them all before you choose:

```sh
gh label list --limit 200 --json name,description
gh api "repos/{owner}/{repo}/milestones" --jq '.[] | {title, description, due_on}'
```

Give the issue every label whose description fits it, and the milestone that it belongs to. When none fits, or a description is missing and the name leaves a doubt, ask the person. Never create a label or milestone without their word.

A label in `hosts.github.labels` with `"hold": true` holds the issue back, and `hosts.github.priority` says which come first. Give one of these only when the person wants that, or for a protected path as below. Leave `keel:ci` and `keel:flaky` to Keel, which files such issues by itself.

## Scope & sizing

- Each issue should describe one observable change that fits in a single coding session and can be verified by project checks.
- If `hosts.github.autopilot_scope` is `"milestone"`, assign the target milestone so autopilot picks it up. If `null` and autopilot is on, any unheld open issue from a trusted author may start as soon as it is filed.
- If an issue must touch a protected path (`.github/**`, `.keel/**` and those in `protected_paths`), give it one of the labels that hold, since only a person can make that change, or split the protected part out.

## Filing with `gh`

Look among the open issues for one that covers the request already: add to that one instead of filing another. Then show the person the title, body, labels and milestone of each new issue, and file it after their yes.

```sh
gh issue create --title "<outcome>" [--label "<label>"]... [--milestone "<title>"] --body "<context, expected behavior, verification>"
```

To declare a dependency so autopilot waits until `#<blocker>` closes, mark the issue as blocked by it on GitHub (**Relationships** on the issue page, or the issue dependencies API). Keel reads only that relationship, not text in the body.
