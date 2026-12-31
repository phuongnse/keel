"""Minimal GitHub REST client for the calls Keel makes."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from . import state

WRITE_ROLES = {"admin", "maintain", "write"}


def app_login(cfg: dict) -> str | None:
    slug = cfg["hosts"]["github"]["app"]
    return f"{slug}[bot]" if slug else None


# The farthest rate-limit reset, in seconds, that a call waits for. A call whose limit
# resets later fails at once, since short tries cannot pass before it.
NEAR = 120


def _now():
    return datetime.now(UTC)


def _reset(headers, now):
    """When the rate limit that GitHub's answer reports resets, as an aware UTC time, or
    None: `retry-after` (seconds from `now`), else `x-ratelimit-reset` (Unix seconds) when
    `x-ratelimit-remaining` is 0. A header that is not a whole number gives None."""
    headers = headers or {}
    try:
        after = str(headers.get("retry-after") or "").strip()
        if after.isascii() and after.isdigit():
            return now + timedelta(seconds=int(after))
        at = str(headers.get("x-ratelimit-reset") or "").strip()
        left = str(headers.get("x-ratelimit-remaining") or "").strip()
        if left == "0" and at.isascii() and at.isdigit():
            return datetime.fromtimestamp(int(at), UTC)
    except (OverflowError, OSError, ValueError, AttributeError):
        pass
    return None


def _delay(reset):
    """The seconds to wait for `reset`, or None for one farther away than `NEAR`."""
    delay = (reset - _now()).total_seconds()
    # GitHub gives the reset in whole seconds and clocks differ a little.
    return None if delay > NEAR else max(0.0, delay) + 1


# Who edited each of some comments: `nodes` answers in the order of `ids`, null for an id that
# is no comment. Beyond a first page, a query for one comment follows with `after`.
AUTO_MERGE_MUTATION = """
mutation($id: ID!, $sha: GitObjectID!, $method: PullRequestMergeMethod!) {
  enablePullRequestAutoMerge(
    input: {pullRequestId: $id, expectedHeadOid: $sha, mergeMethod: $method}
  ) { clientMutationId }
}
"""
NO_AUTO_MERGE_MUTATION = """
mutation($id: ID!) {
  disablePullRequestAutoMerge(input: {pullRequestId: $id}) { clientMutationId }
}
"""
COMMENT_EDITS_QUERY = """
query CommentEditors($ids: [ID!]!, $after: String) {
  nodes(ids: $ids) {
    ... on IssueComment {
      userContentEdits(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { editor { __typename login } }
      }
    }
  }
}
"""

# The revisions of one comment with their texts, for a comment that someone other than the App
# edited (see `GitHub._revisions`). A smaller page keeps answers with long texts small.
COMMENT_REVISIONS_QUERY = """
query CommentRevisions($ids: [ID!]!, $after: String) {
  nodes(ids: $ids) {
    ... on IssueComment {
      userContentEdits(first: 25, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { editedAt diff editor { __typename login } }
      }
    }
  }
}
"""

COMMENT_BATCH = 100


class GitHubError(RuntimeError):
    def __init__(self, status, message, reset=None):
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status
        # When a rate limit resets, if GitHub's answer says so (see `_reset`).
        self.reset = reset
        # GitHub's primary or secondary rate limit refused the call, as a 429 or a 403 that
        # names it; any other 403 is a refusal.
        self.rate_limited = status == 429 or (
            status == 403 and "rate limit" in str(message).lower()
        )
        # A server error, a rate limit, or a connection that failed (status 0): another try
        # a little later may pass. A refusal, such as a missing permission, is not.
        self.transient = status == 0 or status >= 500 or self.rate_limited


class GitHub:
    # How long `request` waits before each further try after a transient error, in seconds.
    waits = (2, 4)

    def __init__(self, repository=None, token=None, api_url=None):
        self.repository = repository or os.environ["GITHUB_REPOSITORY"]
        self.token = token or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        self.api_url = api_url or os.environ.get("GITHUB_API_URL") or "https://api.github.com"
        self.api_url = self.api_url.rstrip("/")
        self._roles = {}

    # -- transport -----------------------------------------------------------------

    def request(self, method, path, body=None, params=None, waits=None, text=False):
        """`waits`: the seconds to wait before each further try after a transient error,
        `self.waits` unless given; `()` tries once. An error that gives a rate limit's reset
        waits once, in place of `waits`, for a reset at most `NEAR` seconds away and tries
        once more, whose error is raised whatever it is; a farther reset raises at once. With
        `()`, only a rate limit's refusal, which carried nothing out, is sent again. With
        `text`, the answer is plain text, not JSON."""
        url = path if path.startswith("http") else f"{self.api_url}{path}"
        if params:
            url += "?" + urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "keel",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        short = iter((*(self.waits if waits is None else waits), None))
        waited = False
        while True:
            try:
                sent = Request(url, data, headers, method=method)
                if self.token:
                    # Unredirected: a log's download goes to another host, which must not
                    # get the token.
                    sent.add_unredirected_header("Authorization", f"Bearer {self.token}")
                with urlopen(sent, timeout=60) as resp:
                    raw = resp.read()
                if text:
                    return raw.decode("utf-8", errors="replace")
                return json.loads(raw) if raw else None
            except HTTPError as exc:
                error = GitHubError(
                    exc.code,
                    exc.read().decode(errors="replace")[:500],
                    reset=_reset(exc.headers, _now()),
                )
            except (URLError, TimeoutError, ConnectionError, HTTPException) as exc:
                # A read that timed out, a connection that dropped or an answer that broke
                # off, like a network error.
                error = GitHubError(0, str(getattr(exc, "reason", exc)))
            if not error.transient:
                raise error
            if error.reset is not None and (error.rate_limited or waits != ()):
                delay = _delay(error.reset)
                if waited or delay is None:
                    raise error
                waited = True
                time.sleep(delay)
                continue
            if waited:
                raise error
            wait = next(short)
            if wait is None:
                raise error
            time.sleep(wait)

    def _create(self, path, data, look, same):
        """POST what must not be made twice. GitHub may make it and still answer with a server
        error or a dropped connection. After such a lost answer, `look(since)` lists what may be
        it, before each further try and before an error is raised: the first that a bot made
        since the first try and that `same` accepts is the one. What a person made never is,
        since that person could change the text that an agent then works on."""
        since = (_now() - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        lost = False
        for wait in (*self.waits, None):
            try:
                return self.request("POST", path, data, waits=())
            except GitHubError as exc:
                pause = wait if exc.transient else None
                if pause is not None and exc.reset is not None:
                    # `request` has waited for a rate limit's reset, or found it too far. A
                    # server error's is waited for here, so that the look comes before the POST.
                    pause = None if exc.rate_limited else _delay(exc.reset)
                if pause is not None:
                    time.sleep(pause)
                # A rate-limited POST was not carried out.
                lost = lost or (exc.transient and not exc.rate_limited)
                if lost:
                    for item in look(since):
                        if (
                            (item.get("user") or {}).get("type") == "Bot"
                            and item.get("created_at", "") >= since
                            and same(item)
                        ):
                            return item
                if pause is None:
                    raise
        raise AssertionError("unreachable")

    def paginate(self, path, params=None, limit=None, key=None):
        """The whole list, or with `limit` its first entries. A page that GitHub refuses raises,
        so that no list ends early without a word. `key`: where the list is, when GitHub wraps
        each page in an object."""
        items, page = [], 1
        while limit is None or len(items) < limit:
            batch = self.request(
                "GET", path, params={**(params or {}), "per_page": 100, "page": page}
            )
            if key:
                batch = batch[key]
            items.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return items[:limit]

    @property
    def _repo(self):
        return f"/repos/{self.repository}"

    # -- repository and people -----------------------------------------------------

    def role(self, user):
        """Repository role of a user: admin, maintain, write, triage, read or none."""
        if user not in self._roles:
            try:
                data = self.request("GET", f"{self._repo}/collaborators/{quote(user)}/permission")
                self._roles[user] = data.get("role_name") or data.get("permission") or "none"
            except GitHubError as exc:
                if exc.status != 404:
                    raise
                self._roles[user] = "none"
        return self._roles[user]

    def can_write(self, user):
        return self.role(user) in WRITE_ROLES

    # -- issues and comments -------------------------------------------------------

    def issue(self, number):
        return self.request("GET", f"{self._repo}/issues/{number}")

    def comments(self, number):
        return self.comment_editors(self.paginate(f"{self._repo}/issues/{number}/comments"))

    def comment_editors(self, comments):
        """`comments`, with `editors` added to each that a bot wrote and that was edited
        since: the logins of everyone whose revision changed more than the state of its
        checkboxes and its line endings, as `state.record_editors` decides, as REST writes
        them, and "" for someone GitHub cannot name. Other comments get none, since only a
        comment of Keel's App can pass for its record (see `state.changed_by`). The
        texts of the revisions are read only for a comment that someone other than the App
        edited."""
        edited = [
            c
            for c in comments
            if (c.get("user") or {}).get("type") == "Bot"
            and c.get("node_id")
            and c.get("updated_at") != c.get("created_at")
        ]
        for at in range(0, len(edited), COMMENT_BATCH):
            part = edited[at : at + COMMENT_BATCH]
            found = self.graphql(COMMENT_EDITS_QUERY, {"ids": [c["node_id"] for c in part]})
            nodes = found.get("nodes") or []
            for place, comment in enumerate(part):
                node = nodes[place] if place < len(nodes) else None
                comment["editors"] = self._edit_logins(comment, node)
                if state.changed_by(comment):
                    revisions = self._revisions(comment)
                    if revisions is not None:
                        comment["editors"] = state.record_editors(revisions)
        return comments

    def _revisions(self, comment):
        """`comment`'s whole edit history as a list of (login, text), oldest first, or None
        when GitHub's answer is incomplete, so that everyone who edited it counts. A bot's
        login has the `[bot]` suffix that REST gives it. `text` is None when GitHub gives none."""
        gathered = []
        after = None
        while True:
            found = self.graphql(
                COMMENT_REVISIONS_QUERY, {"ids": [comment["node_id"]], "after": after}
            )
            edits = ((found.get("nodes") or [None])[0] or {}).get("userContentEdits") or {}
            nodes = edits.get("nodes") or []
            if not nodes or any(not node for node in nodes):
                return None
            gathered.extend(nodes)
            info = edits.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                break
            after = info.get("endCursor")
            if not after:
                return None
        # GitHub lists the newest first; a stable sort keeps that order for equal times.
        gathered.reverse()
        gathered.sort(key=lambda node: node.get("editedAt") or "")
        revisions = []
        for node in gathered:
            editor = node.get("editor") or {}
            login = editor.get("login") or ""
            if editor.get("__typename") == "Bot" and login:
                login = f"{login}[bot]"
            revisions.append((login, node.get("diff")))
        return revisions

    def _edit_logins(self, comment, node):
        # A comment GitHub gives no edits for is one it cannot vouch for.
        if not (node or {}).get("userContentEdits"):
            return [""]
        logins = set()
        while True:
            edits = (node or {}).get("userContentEdits") or {}
            for edit in edits.get("nodes") or []:
                editor = (edit or {}).get("editor") or {}
                login = editor.get("login") or ""
                # GraphQL names a bot without the suffix that REST gives it.
                logins.add(f"{login}[bot]" if editor.get("__typename") == "Bot" else login)
            info = edits.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                return sorted(logins)
            if not info.get("endCursor"):
                return sorted(logins | {""})
            found = self.graphql(
                COMMENT_EDITS_QUERY, {"ids": [comment["node_id"]], "after": info["endCursor"]}
            )
            node = (found.get("nodes") or [None])[0]
            if not (node or {}).get("userContentEdits"):
                return sorted(logins | {""})

    def blocked_by(self, number):
        """The issues that block this one (GitHub issue dependencies), or [] where the API
        does not exist, such as on older GitHub Enterprise Server versions."""
        try:
            return self.paginate(f"{self._repo}/issues/{number}/dependencies/blocked_by")
        except GitHubError as exc:
            if exc.status != 404:
                raise
            return []

    def milestones(self):
        """Open milestones."""
        return self.paginate(f"{self._repo}/milestones", {"state": "open"})

    def create_issue(self, title, body, milestone=None, labels=()):
        data = {"title": title, "body": body, "labels": list(labels)}
        if milestone is not None:
            data["milestone"] = milestone
        path = f"{self._repo}/issues"
        return self._create(
            path,
            data,
            lambda since: self.request(
                "GET", path, params={"state": "all", "since": since, "per_page": 100}
            ),
            lambda issue: (issue.get("title"), issue.get("body")) == (title, body),
        )

    def close_issue(self, number):
        data = {"state": "closed", "state_reason": "completed"}
        return self.request("PATCH", f"{self._repo}/issues/{number}", data)

    def add_sub_issue(self, number, child_id):
        """Add an issue, by its database id (not its number), as a sub-issue."""
        return self._link(f"{number}/sub_issues", {"sub_issue_id": child_id})

    def add_blocked_by(self, number, blocker_id):
        """Record that issue `number` is blocked by the issue with database id `blocker_id`."""
        return self._link(f"{number}/dependencies/blocked_by", {"issue_id": blocker_id})

    def _link(self, path, data):
        try:
            self.request("POST", f"{self._repo}/issues/{path}", data)
        except GitHubError as exc:
            if exc.status != 422:  # the link is there already
                raise

    def labels(self):
        """The names of the labels that the repository has."""
        return [label["name"] for label in self.paginate(f"{self._repo}/labels")]

    def labeled_issues(self, label):
        """Every issue with a label, open or closed."""
        return self.paginate(f"{self._repo}/issues", {"state": "all", "labels": label})

    def update_issue(self, number, milestone=None, labels=(), assignees=(), body=None):
        """Set the milestone and the text, and replace the labels and assignees, of an issue or
        pull request. What is left out stays."""
        data = {}
        if body is not None:
            data["body"] = body
        if milestone is not None:
            data["milestone"] = milestone
        if labels:
            data["labels"] = list(labels)
        if assignees:
            data["assignees"] = list(assignees)
        return self.request("PATCH", f"{self._repo}/issues/{number}", data)

    def comment(self, number, body):
        """Post a comment, once (see `_create`)."""
        path = f"{self._repo}/issues/{number}/comments"
        return self._create(
            path,
            {"body": body},
            # GitHub lists the oldest first, and of two with this text the newer one is it.
            lambda since: self.request("GET", path, params={"since": since, "per_page": 100})[::-1],
            lambda comment: comment.get("body") == body,
        )

    def update_comment(self, comment_id, body):
        return self.request("PATCH", f"{self._repo}/issues/comments/{comment_id}", {"body": body})

    def react(self, comment_id, content="eyes"):
        try:
            self.request(
                "POST", f"{self._repo}/issues/comments/{comment_id}/reactions", {"content": content}
            )
        except GitHubError as exc:
            # A missing reaction is cosmetic, but say why so permission problems show up.
            print(f"warning: could not add the {content} reaction: {exc}", file=sys.stderr)

    # -- pull requests -------------------------------------------------------------

    def pull(self, number):
        return self.request("GET", f"{self._repo}/pulls/{number}")

    def open_pulls(self, branch):
        owner = self.repository.split("/")[0]
        return self.request(
            "GET", f"{self._repo}/pulls", params={"state": "open", "head": f"{owner}:{branch}"}
        )

    def open_issues(self):
        """Open issues and pull requests; pull requests have a `pull_request` key."""
        return self.paginate(f"{self._repo}/issues", {"state": "open"})

    def closed_issues(self, since):
        """Closed issues and pull requests that changed after `since`, an ISO time."""
        return self.paginate(f"{self._repo}/issues", {"state": "closed", "since": since})

    def _graphql_url(self):
        base = self.api_url
        return base[: -len("/v3")] + "/graphql" if base.endswith("/api/v3") else base + "/graphql"

    def graphql(self, query, variables):
        """The `data` of a GraphQL query. GitHub Enterprise Server serves GraphQL beside its
        REST API, at `/api/graphql` rather than `/api/v3`."""
        body = {"query": query, "variables": variables}
        found = self.request("POST", self._graphql_url(), body) or {}
        if found.get("errors"):
            message = "; ".join(
                str(e.get("message")) for e in found["errors"] if isinstance(e, dict)
            )
            raise GitHubError(200, message or "the GraphQL query failed")
        return found.get("data") or {}

    def pull_commits(self, number):
        """The commits of a pull request, the oldest first: at most 250."""
        return self.paginate(f"{self._repo}/pulls/{number}/commits", limit=250)

    def create_pull(self, title, head, base, body):
        # GitHub allows one open pull request for a head and a base, so these two name it.
        return self._create(
            f"{self._repo}/pulls",
            {"title": title, "head": head, "base": base, "body": body},
            lambda since: self.open_pulls(head),
            lambda pull: pull["base"]["ref"] == base,
        )

    def reviews(self, number):
        return self.paginate(f"{self._repo}/pulls/{number}/reviews")

    def review_comments(self, number):
        return self.paginate(f"{self._repo}/pulls/{number}/comments")

    def settings(self):
        """The repository itself. GitHub leaves out `allow_auto_merge`, the merge methods and
        `delete_branch_on_merge` for a login that may not see them."""
        return self.request("GET", self._repo)

    def rules(self, branch):
        """The active rules of `branch`, each with the `ruleset_id` it comes from."""
        return self.paginate(f"{self._repo}/rules/branches/{quote(branch, safe='')}")

    def ruleset(self, ruleset_id):
        """A ruleset. GitHub leaves out `bypass_actors` for a login that may not change it."""
        return self.request("GET", f"{self._repo}/rulesets/{ruleset_id}")

    def app(self, slug):
        """A GitHub App by the name in its URL. A private one is not found, but its bot is."""
        return self.request("GET", f"/apps/{quote(slug, safe='')}")

    def user(self, login):
        return self.request("GET", f"/users/{quote(login, safe='')}")

    def secret_names(self, shared=False):
        """The names of the Actions secrets of the repository, or with `shared` of those that its
        organization shares with it. GitHub gives no values."""
        kind = "organization-secrets" if shared else "secrets"
        found = self.paginate(f"{self._repo}/actions/{kind}", key="secrets")
        return [secret["name"] for secret in found]

    def actions_permissions(self):
        """Whether Actions are on, and which actions they may run."""
        return self.request("GET", f"{self._repo}/actions/permissions")

    def auto_merge(self, pull, sha, method):
        """Let GitHub merge `sha` of a pull request as soon as the rules of its base allow it."""
        self.graphql(
            AUTO_MERGE_MUTATION, {"id": pull["node_id"], "sha": sha, "method": method.upper()}
        )

    def stop_auto_merge(self, pull):
        """Leave the merge of a pull request to a person, unless a person let GitHub do it."""
        turned_on = pull.get("auto_merge")
        if turned_on and (turned_on.get("enabled_by") or {}).get("type") != "User":
            self.graphql(NO_AUTO_MERGE_MUTATION, {"id": pull["node_id"]})

    # -- checks and workflows ------------------------------------------------------

    def set_status(self, sha, context, state, description, target_url=None):
        body = {"state": state, "context": context, "description": description[:140]}
        if target_url:
            body["target_url"] = target_url
        return self.request("POST", f"{self._repo}/statuses/{sha}", body)

    def workflow_runs(self, workflow, branch):
        """The latest runs of a workflow on a branch of this repository, newest first. A fork's
        branch may have the same name, and a pull request's run is about other code."""
        path = f"{self._repo}/actions/workflows/{quote(workflow)}/runs"
        found = self.request("GET", path, params={"branch": branch, "per_page": 30})
        return [
            run
            for run in found.get("workflow_runs") or []
            if not run["event"].startswith("pull_request")
            and (run.get("head_repository") or {}).get("full_name", "").lower()
            == self.repository.lower()
        ]

    def _compare(self, base, head):
        """`head` against its common ancestor with `base`."""
        path = f"{self._repo}/compare/{quote(base, safe='')}...{quote(head, safe='')}"
        # `per_page` pages the commits, which no caller reads; the files come with page one.
        return self.request("GET", path, params={"per_page": 1})

    def commits_since(self, sha, branch):
        """How many commits `branch` has that `sha` does not."""
        return self._compare(sha, branch)["ahead_by"]

    def merge_base(self, base, sha):
        """The newest commit of `base` that `sha` holds."""
        return self._compare(base, sha)["merge_base_commit"]["sha"]

    def changed_files(self, base, sha):
        """The files that `sha` changes since its common ancestor with `base`: at most 300."""
        return self._compare(base, sha)["files"]

    def run(self, run_id):
        return self.request("GET", f"{self._repo}/actions/runs/{run_id}")

    def rerun_failed_jobs(self, run_id):
        return self.request("POST", f"{self._repo}/actions/runs/{run_id}/rerun-failed-jobs")

    def attempt_jobs(self, run_id, attempt):
        """The jobs of one attempt of a run."""
        path = f"{self._repo}/actions/runs/{run_id}/attempts/{attempt}/jobs"
        return self.paginate(path, key="jobs")

    def job_log(self, job_id):
        return self.request("GET", f"{self._repo}/actions/jobs/{job_id}/logs", text=True)

    def dispatch(self, workflow, ref, inputs):
        path = f"{self._repo}/actions/workflows/{quote(workflow)}/dispatches"
        return self.request("POST", path, {"ref": ref, "inputs": inputs})
