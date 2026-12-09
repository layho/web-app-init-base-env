"""One delivery decision for the foundation and every derived application.

Callers prove the git facts. This module does not fetch, push, or read a forge.
Preview is fast-forwarded only to a tested candidate. Main is fast-forwarded
only after that candidate already contains it, and only when the caller's
existing authorization says so. Nothing here force-pushes.
"""
import fcntl
import hashlib
import os
from pathlib import Path
import re
import stat
import time

LOCK_ROOT = Path.home() / ".local/share/app-delivery-locks"
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_HEX = set("0123456789abcdef")


def sha(value):
    return isinstance(value, str) and len(value) == 40 and set(value) <= _HEX


def queue_action(facts):
    """Next action for one pull request already in an application queue.

    policy auto_main is the derived-application rule: a tested candidate that
    is already on Preview may fast-forward Main. policy acceptance is the
    foundation rule: Main waits for the existing acceptance gate.
    """
    if not isinstance(facts, dict):
        raise ValueError("facts")
    policy = facts.get("policy")
    if policy not in {"auto_main", "acceptance"}:
        raise ValueError("policy")
    preview, main, head = facts.get("preview"), facts.get("main"), facts.get("head")
    if not sha(preview) or not sha(main) or not sha(head):
        raise ValueError("sha")
    conflicts = facts.get("preview_conflict") is True or facts.get("recovery_conflict") is True
    receipt_head = facts.get("receipt_head") or ""
    receipt_merge = facts.get("receipt_merge") or ""
    # The version note belongs to the candidate. Record it before publishing
    # and before treating an already contained head as finished.
    if facts.get("version_due") is True and not conflicts:
        return "record_version"
    # A git push can leave the forge pull open. Close it only for the tested
    # head that Preview already contains. A stale base that is not this merge
    # still rebuilds below.
    tested_here = (facts.get("pr_open") is True and facts.get("preview_contains_head")
                   and facts.get("ever_tested") and sha(receipt_head) and receipt_head == head)
    delivered_here = ((sha(receipt_merge) and receipt_merge == preview)
                      or (facts.get("preview_contains_head") and facts.get("main_contains_head")))
    if tested_here and delivered_here and not conflicts:
        return "reconcile_merged"
    # The head is already on both published branches. Rebuilding it would open
    # the same request again after this queue moved Preview and Main.
    if facts.get("preview_contains_head") and facts.get("main_contains_head"):
        return "done"
    if facts.get("upgrade") and facts.get("base_ref") != "preview":
        return "retarget_preview"
    if facts.get("base_ref") != "preview":
        return "wait_test"
    if not facts.get("ever_tested"):
        return "wait_test"
    # A tested head does not need to contain Preview. CI merges it. It does need
    # to contain Main, and the receipt has to name the current Preview. Otherwise
    # the old candidate is stale and the branch is rebuilt without a force push.
    needs_rebuild = not facts.get("contains_main") or facts.get("receipt_base") != preview
    if needs_rebuild:
        if facts.get("recovery_conflict"):
            return "repair"
        return "recover_merge"
    if facts.get("preview_conflict"):
        return "repair"
    receipt_head = facts.get("receipt_head") or ""
    receipt_merge = facts.get("receipt_merge") or ""
    computed = facts.get("computed_merge") or ""
    fresh = sha(receipt_head) and receipt_head == head and sha(receipt_merge) and receipt_merge == computed
    if not fresh:
        return "wait_test"
    # Preview receives the tested candidate. Main moves only when this call
    # already carries the acceptance authorization, and only as a fast-forward.
    if preview != computed:
        if policy == "auto_main" and not facts.get("main_can_fast_forward"):
            return "recover_merge"
        return "publish_preview"
    if main == computed:
        return "done"
    if not facts.get("main_can_fast_forward"):
        return "recover_merge"
    if policy == "acceptance" and not facts.get("acceptance_ready"):
        return "wait_acceptance"
    return "publish_main"


def main_publish_action(facts):
    """Foundation Main release. A moved baseline is superseded. Never force."""
    if not isinstance(facts, dict) or facts.get("policy") != "acceptance":
        raise ValueError("policy")
    if not facts.get("preview_contains_candidate"):
        return "wait"
    if facts.get("main_contains_candidate"):
        return "acknowledge"
    if not facts.get("acceptance_ready"):
        return "wait"
    if (not facts.get("baseline_matches") or not facts.get("expected_is_ancestor")
            or not facts.get("main_can_fast_forward")):
        return "supersede"
    return "publish_main"


def conflict_paths(text):
    """Paths reported by git merge-tree. Unreadable conflict text is not success."""
    found = []
    for line in (text or "").splitlines():
        if "Merge conflict in " not in line:
            continue
        path = line.rsplit("Merge conflict in ", 1)[1].strip()
        if path and path not in found:
            found.append(path)
    return found


def plain_path(path):
    if not isinstance(path, str) or not path or len(path) > 180:
        return False
    if path.startswith("/") or ".." in path.split("/"):
        return False
    if "delivery-conflict:" in path:
        return False
    return all(ord(char) >= 32 and ord(char) != 127 for char in path)


def conflict_fingerprint(repo, number, preview, main, head, paths):
    if not _REPO.fullmatch(repo) or type(number) is not int or number <= 0:
        raise ValueError("repair identity")
    if not sha(preview) or not sha(main) or not sha(head):
        raise ValueError("repair identity")
    rows = [repo, str(number), preview, main, head]
    rows.extend(sorted(path for path in paths if plain_path(path)))
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()


def _commit_env():
    stamp = str(int(time.time())) + " +0000"
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Delivery Queue", "GIT_AUTHOR_EMAIL": "delivery@localhost",
            "GIT_COMMITTER_NAME": "Delivery Queue", "GIT_COMMITTER_EMAIL": "delivery@localhost",
            "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}


def same_tree_commit(run, head, message):
    """One new commit with the same tree, used to ask CI to retest a stale receipt.

    If the branch tip already carries this message, return it unchanged so a
    later tick does not create another commit.
    """
    if not sha(head) or not isinstance(message, str) or not message or len(message) > 200:
        raise ValueError("retest")
    shown = run(["log", "-1", "--format=%s", head])
    if shown.returncode != 0:
        raise ValueError("retest")
    if (shown.stdout or "").strip() == message:
        return head
    tree = run(["rev-parse", head + "^{tree}"])
    tree_sha = (tree.stdout or "").strip()
    if tree.returncode != 0 or not sha(tree_sha):
        raise ValueError("tree")
    committed = run(["commit-tree", tree_sha, "-p", head, "-m", message], env=_commit_env())
    if committed.returncode != 0:
        raise ValueError("commit")
    new = (committed.stdout or "").strip()
    if not sha(new) or new == head:
        raise ValueError("commit")
    return new


def combine(run, head, baselines):
    """Merge missing baselines into head. A conflict returns no commit.

    run(args, env=None) executes git in the caller's repository and returns an
    object with returncode and stdout. This does not push.
    """
    if not sha(head):
        raise ValueError("head")
    current = head
    for baseline in baselines:
        if not sha(baseline) or baseline == current:
            continue
        ancestor = run(["merge-base", "--is-ancestor", baseline, current])
        if ancestor.returncode == 0:
            continue
        if ancestor.returncode != 1:
            raise ValueError("ancestry")
        merged = run(["merge-tree", "--write-tree", "--name-only", current, baseline])
        text = merged.stdout or ""
        if merged.returncode != 0:
            return None, conflict_paths(text) or ["conflict"]
        lines = [line for line in text.splitlines() if line]
        tree = lines[0] if lines else ""
        if not sha(tree):
            raise ValueError("tree")
        message = "Merge " + baseline + " into " + current
        committed = run(["commit-tree", tree, "-p", current, "-p", baseline, "-m", message],
                        env=_commit_env())
        if committed.returncode != 0:
            raise ValueError("commit")
        new = (committed.stdout or "").strip()
        if not sha(new) or new in {current, baseline}:
            raise ValueError("commit")
        current = new
    return current, []


class HeldLock:
    def __init__(self, fd):
        self.fd = fd

    def release(self):
        if self.fd is None:
            return
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)
        self.fd = None


def try_lock(repo):
    """Exclusive lock for one repository. A different repository uses another file."""
    if not isinstance(repo, str) or not _REPO.fullmatch(repo):
        raise ValueError("repository")
    LOCK_ROOT.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = LOCK_ROOT.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Unsafe delivery lock directory")
    digest = hashlib.sha256(repo.encode()).hexdigest()
    fd = os.open(LOCK_ROOT / (digest + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("Unsafe delivery lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except Exception:
        os.close(fd)
        raise
    return HeldLock(fd)
