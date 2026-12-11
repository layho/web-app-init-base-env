"""Exact base+head merge when GitHub's pull merge ref is stale.

GitHub keeps merge_commit_sha pointed at the old preview after that branch
moves. Callers rebuild one commit from the live base and the PR head. The
result is never an ancestor of preview: a conflict or a missing object returns
None, and the caller retests only this exact pair. The cache key is the pair,
and it expires by time even when the head is unchanged.
"""
import os
import subprocess
import time

NAME = "MacCI"
EMAIL = "macci@localhost"
TTL = 60
_CACHE = {}


def _valid(value):
    return isinstance(value, str) and len(value) == 40 and value.islower() and all(c in "0123456789abcdef" for c in value)


def deterministic_merge(folder, base, head):
    """Return the merge commit SHA, or None when the pair does not merge cleanly."""
    if not _valid(base) or not _valid(head) or base == head:
        return None
    try:
        tree = subprocess.check_output(
            ["git", "-C", str(folder), "merge-tree", "--write-tree", base, head],
            text=True, stderr=subprocess.DEVNULL, timeout=60).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not _valid(tree):
        return None
    try:
        when = subprocess.check_output(
            ["git", "-C", str(folder), "log", "-1", "--format=%ct", base],
            text=True, stderr=subprocess.DEVNULL, timeout=30).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not when.isdigit():
        return None
    # Pin UTC. A host offset such as +0800 changes the commit SHA, so a Mac
    # rebuild would no longer match the merge recorded by the UTC CI job.
    stamp = when + " +0000"
    env = dict(os.environ)
    env.update(GIT_AUTHOR_NAME=NAME, GIT_AUTHOR_EMAIL=EMAIL, GIT_AUTHOR_DATE=stamp,
               GIT_COMMITTER_NAME=NAME, GIT_COMMITTER_EMAIL=EMAIL, GIT_COMMITTER_DATE=stamp)
    try:
        sha = subprocess.check_output(
            ["git", "-C", str(folder), "commit-tree", tree, "-p", base, "-p", head,
             "-m", f"Merge {head} into {base}"],
            text=True, env=env, stderr=subprocess.DEVNULL, timeout=30).strip()
        parents = subprocess.check_output(
            ["git", "-C", str(folder), "rev-parse", sha + "^1", sha + "^2"],
            text=True, stderr=subprocess.DEVNULL, timeout=30).split()
    except (OSError, subprocess.SubprocessError):
        return None
    if not _valid(sha) or parents != [base, head] or sha in {base, head}:
        return None
    return sha


def cached_merge(repo, base, head, build):
    """Reuse one pair only inside TTL. A new base or head is a cache miss."""
    key = (repo, base, head)
    now = time.monotonic()
    row = _CACHE.get(key)
    if row is not None and 0 <= now - row[0] < TTL:
        return row[1]
    value = build()
    _CACHE[key] = (now, value)
    if len(_CACHE) > 24:
        oldest = min(_CACHE, key=lambda item: _CACHE[item][0])
        del _CACHE[oldest]
    return value


def clear_cache():
    _CACHE.clear()
