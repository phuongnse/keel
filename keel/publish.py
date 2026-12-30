"""Apply an agent's patch safely, reject protected paths, commit, push to GitHub, and detect
conflicts."""

from __future__ import annotations

import base64
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from .gitutil import (
    GitError,
    changed_paths,
    git,
    has_commit,
    has_ref,
    is_ancestor,
    merge_tree,
    scratch_index,
)
from .globs import find_protected

# Seconds before each further try of a push that GitHub or the network failed.
PUSH_WAITS = (5, 20)
# What git says when GitHub or the network failed for a while rather than refused: a
# server error or rate limit (`HTTP 503`, `The requested URL returned error: 502`), or a
# connection that could not be made or dropped.
TRANSIENT = re.compile(
    r"(?:HTTP|returned error:?)\s*(?:5\d\d|429)\b|Internal Server Error|Bad Gateway"
    r"|Service Unavailable|Gateway Time-?out|rate limit|Could not resolve host"
    r"|Failed to connect|Connection (?:reset|refused|timed out)|Operation timed out"
    r"|RPC failed|early EOF|unexpected disconnect|remote end hung up|SSL_ERROR|gnutls",
    re.I,
)
# What git says when GitHub refused the command, which another try cannot change: a
# protected branch, a push that is not a fast-forward, a missing permission.
REFUSED = re.compile(
    r"\[(?:remote )?rejected\]|protected branch|non-fast-forward|fetch first"
    r"|Permission to \S+ denied|permission denied|\bGH0\d\d\b"
    r"|(?:HTTP|returned error:?)\s*4(?!29)\d\d\b",
    re.I,
)


def transient_failure(stderr):
    """Whether git's error output says GitHub or the network failed for a while, and
    nothing says that GitHub refused the command. GitHub may turn a push down with a server
    error as its reason: `! [remote rejected] HEAD -> x (Internal Server Error)`."""
    lines = stderr.splitlines()
    refusals = [
        line for line in lines if not ("[remote rejected]" in line and TRANSIENT.search(line))
    ]
    return bool(TRANSIENT.search(stderr)) and not REFUSED.search("\n".join(refusals))


def patch_tree(workdir: Path, patch_file: Path) -> str:
    """The tree that the patch makes of HEAD, built in a throwaway index."""
    with scratch_index(workdir, "HEAD") as env:
        git(workdir, "apply", "--cached", str(patch_file.resolve()), env=env)
        return git(workdir, "write-tree", env=env).strip()


def merge_paths(workdir: Path, tree: str, base_sha: str) -> tuple[list[str], list[str]]:
    """For a patch that resolves a merge of `base_sha` into HEAD: the paths the resolution
    itself decided, and the changes of the base branch that it lost."""
    fork = git(workdir, "merge-base", "HEAD", base_sha).strip()
    ours = changed_paths(workdir, fork, "HEAD")
    theirs = changed_paths(workdir, fork, base_sha)
    patched = changed_paths(workdir, "HEAD", tree)
    decided = changed_paths(workdir, base_sha, tree) & (patched | theirs)
    return sorted(decided), sorted(theirs - ours - patched)


def _ensure_branch_and_identity(workdir: Path, branch: str, base: str, author_login: str) -> None:
    """Check out `branch` from existing local/remote ref, else create from `origin/<base>`."""
    refs = (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}")
    start = next((ref for ref in refs if has_ref(workdir, ref)), f"origin/{base}")
    git(workdir, "checkout", "-q", "-B", branch, start)
    if not git(workdir, "config", "--get", "user.name", ok=(0, 1)).strip():
        git(workdir, "config", "user.name", author_login)
        git(workdir, "config", "user.email", f"{author_login}@users.noreply.github.com")


def push_branch(workdir: Path, branch: str, token: str) -> None:
    """Push `branch` using an ephemeral HTTP auth header (token is never stored on disk). After a
    server error, a rate limit or a dropped connection it tries again. A refusal fails at once."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    # In the environment, since git's errors and Python's name the whole command line.
    env = {
        **os.environ,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
    }
    refspec = f"HEAD:refs/heads/{branch}"
    for wait in (*PUSH_WAITS, None):
        try:
            git(workdir, "push", "--force-with-lease", "origin", refspec, env=env)
            return
        except GitError as error:
            if wait is None or not transient_failure(error.stderr):
                raise
            print(f"warning: {error} Trying again in {wait} seconds.", file=sys.stderr, flush=True)
        time.sleep(wait)


def apply_and_commit(
    patch_file: Path,
    workdir: Path,
    branch: str,
    base: str,
    message: str,
    protected_patterns: list[str],
    author_login: str = "keel-engine[bot]",
    merged_base: str | None = None,
) -> dict[str, Any]:
    """Verify protected paths, apply patch onto `branch`, commit, and detect conflicts.

    `merged_base` is the commit of the base branch that the patch merges, if any. It comes
    from the agent's job, so it only counts when it really is on the base branch."""
    refused = {"applied": False, "empty": False, "protected": [], "conflicts": False, "sha": None}
    if not patch_file.is_file() or not patch_file.read_bytes().strip():
        return {**refused, "empty": True}

    _ensure_branch_and_identity(workdir, branch, base, author_login)

    try:
        tree = patch_tree(workdir, patch_file)
        if merged_base:
            if not has_commit(workdir, merged_base) or not is_ancestor(
                workdir, merged_base, f"origin/{base}"
            ):
                raise GitError(f"the merged commit is not on {base}")
            touched, lost = merge_paths(workdir, tree, merged_base)
            if lost:
                raise GitError(f"the merge loses changes of {base} in {', '.join(lost)}")
        else:
            touched = sorted(changed_paths(workdir, "HEAD", tree))
        blocked = find_protected(touched, protected_patterns)
        if blocked:
            return {**refused, "protected": blocked}
        git(workdir, "apply", "--index", str(patch_file.resolve()))
    except GitError as exc:
        return {**refused, "error": str(exc)}

    if merged_base:
        # A real merge commit: without the second parent the conflict would never go away.
        parents = ("-p", "HEAD", "-p", merged_base)
        commit = git(workdir, "commit-tree", tree, *parents, "-m", message).strip()
        git(workdir, "reset", "-q", "--soft", commit)
    else:
        git(workdir, "commit", "-q", "-m", message)
    sha = git(workdir, "rev-parse", "HEAD").strip()
    _, conflicted = merge_tree(workdir, f"origin/{base}", sha)

    return {
        "applied": True,
        "empty": False,
        "protected": [],
        "conflicts": bool(conflicted),
        "sha": sha,
        "files": touched,
    }
