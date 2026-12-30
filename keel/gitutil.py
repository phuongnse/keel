"""Small wrapper around the git command line."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path


class GitError(RuntimeError):
    stderr = ""  # all that git said


def _run(repo, args, binary=False, input=None, env=None):
    # Text output is UTF-8; other bytes, such as a diff of a cp1250 file, become U+FFFD.
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        input=input,
        capture_output=True,
        encoding=None if binary else "utf-8",
        errors=None if binary else "replace",
    )


def _error(args, proc, binary=False):
    err = proc.stderr if not binary else proc.stderr.decode(errors="replace")
    error = GitError(f"git {' '.join(args[:3])} failed: {err.strip()[-1000:]}")
    error.stderr = err
    return error


def git(repo, *args, binary=False, input=None, env=None, ok=(0,)):
    """Run git and return its output. Exit codes outside `ok` raise GitError."""
    proc = _run(repo, args, binary, input, env)
    if proc.returncode not in ok:
        raise _error(args, proc, binary)
    return proc.stdout


@contextmanager
def scratch_index(repo, tree):
    """The environment for git with a throwaway index that holds `tree`: the index of the
    checkout stays as it is."""
    with tempfile.TemporaryDirectory(prefix="keel-index-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git(repo, "read-tree", tree, env=env)
        yield env


def names(output):
    """File names from a `-z` listing."""
    return [name for name in output.split("\0") if name]


def changed_paths(workdir: Path, old: str, new: str) -> set[str]:
    """Every path that differs between two commits or trees, both ends of a rename included.
    Git says so itself: the text of a patch names no `+++` file for a rename, a mode change
    or a binary file."""
    return set(names(git(workdir, "diff", "--name-only", "--no-renames", "-z", old, new)))


def merge_tree(repo, ours, theirs):
    """Merge two commits without touching the checkout. Return (tree, conflicted files).

    In conflicted files the tree holds the content with conflict markers, as `git merge`
    would leave it in the working tree."""
    out = git(
        repo,
        "merge-tree",
        "--write-tree",
        "-z",
        "--name-only",
        "--no-messages",
        ours,
        theirs,
        ok=(0, 1),
    )
    tree, *files = names(out)
    return tree, files


def has_ref(repo, ref):
    return _run(repo, ("show-ref", "--verify", "--quiet", ref)).returncode == 0


def is_ancestor(repo, commit, of):
    args = ("merge-base", "--is-ancestor", commit, of)
    proc = _run(repo, args)
    if proc.returncode not in (0, 1):
        raise _error(args, proc)
    return proc.returncode == 0


def has_commit(repo, sha):
    """Whether `sha` is a full commit id that the checkout has."""
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return False
    return _run(repo, ("cat-file", "-e", f"{sha}^{{commit}}")).returncode == 0
