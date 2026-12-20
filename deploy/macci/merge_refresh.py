"""Exact base+head merge when GitHub's pull merge ref is stale.

GitHub keeps merge_commit_sha pointed at the old preview after that branch
moves. Callers rebuild one commit from the live base and the PR head. The
result is never an ancestor of preview: a conflict or a missing object returns
None, and the caller retests only this exact pair. The cache key is the pair,
and it expires by time even when the head is unchanged.
"""
import os
import json
import re
import subprocess
import tempfile
import time

NAME = "MacCI"
EMAIL = "macci@localhost"
TTL = 60
_CACHE = {}
VERSIONED_TITLE = re.compile(r"^\[V((?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))\]\s+(.{1,160})\Z")
MALFORMED_VERSIONED_TITLE = re.compile(r"^\[V[^]]*\]")


def _valid(value):
    return isinstance(value, str) and len(value) == 40 and value.islower() and all(c in "0123456789abcdef" for c in value)


def release_metadata(title):
    """Extract an explicit task target version from a Gitea PR title."""
    if not isinstance(title, str):
        return None
    match = VERSIONED_TITLE.fullmatch(title.strip())
    if match:
        return {"version": match[1], "title": match[2].strip()}
    if MALFORMED_VERSIONED_TITLE.match(title.strip()):
        raise ValueError("malformed versioned PR title")
    return None


def _version_tuple(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)", value):
        return None
    return tuple(int(part) for part in value.split("."))


def _candidate_release_tree(folder, tree, metadata):
    if metadata is None:
        return tree
    if (not isinstance(metadata, dict) or _version_tuple(metadata.get("version")) is None
            or not isinstance(metadata.get("title"), str) or not metadata["title"].strip()):
        return None
    try:
        raw = subprocess.check_output(
            ["git", "-C", str(folder), "show", f"{tree}:app/release_notes.json"],
            stderr=subprocess.DEVNULL, timeout=15)
        notes = json.loads(raw)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None
    if not isinstance(notes, list) or not notes or not isinstance(notes[0], dict):
        return None
    current = _version_tuple(notes[0].get("version"))
    target = _version_tuple(metadata["version"])
    if current is None or target < current:
        return None
    if target == current:
        existing = notes[0].get("changes")
        if not isinstance(existing, list):
            return None
        title = metadata["title"].strip()
        if title in existing:
            return tree
        notes[0]["changes"] = [*existing, title]
    else:
        expected = (current[0], current[1], current[2] + 1)
        if target != expected:
            return None
        title = metadata["title"].strip()
        notes.insert(0, {
            "version": metadata["version"], "title": title, "summary": title,
            "changes": [title], "acceptance_required": True,
            "acceptance_status": "pending", "validation_steps": [],
        })
    if target < current:
        return None
    payload = (json.dumps(notes, ensure_ascii=False, indent=2) + "\n").encode()
    fd, index_path = tempfile.mkstemp(prefix="macci-release-index-")
    os.close(fd)
    try:
        env = {**os.environ, "GIT_INDEX_FILE": index_path}
        subprocess.run(["git", "-C", str(folder), "read-tree", tree], env=env,
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        blob = subprocess.check_output(["git", "-C", str(folder), "hash-object", "-w", "--stdin"],
                                       input=payload, stderr=subprocess.DEVNULL, timeout=15).decode().strip()
        if not _valid(blob):
            return None
        subprocess.run(["git", "-C", str(folder), "update-index", "--add", "--cacheinfo",
                        f"100644,{blob},app/release_notes.json"], env=env, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        result = subprocess.check_output(["git", "-C", str(folder), "write-tree"], env=env,
                                         stderr=subprocess.DEVNULL, timeout=15).decode().strip()
        return result if _valid(result) else None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        try:
            os.unlink(index_path)
        except FileNotFoundError:
            pass


def deterministic_merge(folder, base, head, *, release=None):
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
    tree = _candidate_release_tree(folder, tree, release)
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


def _notes_versions(folder, head):
    try:
        raw = subprocess.check_output(
            ["git", "-C", str(folder), "show", f"{head}:app/release_notes.json"],
            stderr=subprocess.DEVNULL, timeout=15)
        notes = json.loads(raw)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None
    if not isinstance(notes, list) or not notes or not isinstance(notes[0], dict):
        return None
    return _version_tuple(notes[0].get("version"))


def version_due(folder, head, title):
    """True when the title names the next patch and this head still has the older note.

    A repository without release notes is not due. The queue must not invent a
    version file, and it must not start a second commit after the note exists.
    """
    if not _valid(head):
        return False
    try:
        metadata = release_metadata(title)
    except ValueError:
        return False
    if metadata is None:
        return False
    current = _notes_versions(folder, head)
    target = _version_tuple(metadata.get("version"))
    if current is None or target is None or target == current:
        return False
    return target == (current[0], current[1], current[2] + 1)


def record_release(folder, head, title):
    """One deterministic commit that inserts the title's next patch note.

    The same head and title always produce the same commit. A missing note,
    a version jump, or a note that already records the version returns None,
    so a rejected push does not stack another commit on the next tick.
    """
    if not version_due(folder, head, title):
        return None
    try:
        metadata = release_metadata(title)
    except ValueError:
        return None
    if metadata is None:
        return None
    try:
        tree = subprocess.check_output(
            ["git", "-C", str(folder), "rev-parse", f"{head}^{{tree}}"],
            text=True, stderr=subprocess.DEVNULL, timeout=30).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not _valid(tree):
        return None
    new_tree = _candidate_release_tree(folder, tree, metadata)
    if not _valid(new_tree) or new_tree == tree:
        return None
    try:
        when = subprocess.check_output(
            ["git", "-C", str(folder), "log", "-1", "--format=%ct", head],
            text=True, stderr=subprocess.DEVNULL, timeout=30).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not when.isdigit():
        return None
    stamp = when + " +0000"
    env = dict(os.environ)
    env.update(GIT_AUTHOR_NAME=NAME, GIT_AUTHOR_EMAIL=EMAIL, GIT_AUTHOR_DATE=stamp,
               GIT_COMMITTER_NAME=NAME, GIT_COMMITTER_EMAIL=EMAIL, GIT_COMMITTER_DATE=stamp)
    try:
        sha = subprocess.check_output(
            ["git", "-C", str(folder), "commit-tree", new_tree, "-p", head,
             "-m", "Record release " + metadata["version"]],
            text=True, env=env, stderr=subprocess.DEVNULL, timeout=30).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not _valid(sha) or sha == head:
        return None
    return sha
