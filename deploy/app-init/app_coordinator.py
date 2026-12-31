"""Per-application delivery queue.

Business pull requests and foundation-upgrade pull requests share one lane.
The lane fast-forwards Preview only to a tested candidate. Main stays where
it is until the existing acceptance action publishes it. runtime_mode single
reuses this queue and publishes only Main. A moved Preview or Main
baseline rebuilds the candidate on the pull-request branch and waits for a new
test. A non-fast-forward push is not retried with force. A conflict opens one
preview-demand repair task.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import delivery_lane

os.environ["TZ"] = "UTC"
time.tzset()

# delivery-ci writes this whole description. The MacCI gate full-matches it.
# A missing or non-hex tree is not an older success format.
_RECEIPT = re.compile(
    r"run=([1-9][0-9]{0,11}) job=exact-candidate "
    r"head=([0-9a-f]{40}) base=([0-9a-f]{40}) merge=([0-9a-f]{40}) "
    r"tree=([0-9a-f]{40})\Z")
_STATUS_FLOOR = datetime(1970, 1, 1, tzinfo=timezone.utc)
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,160}\Z")


def _status_time(row):
    raw = row.get("created_at") if isinstance(row, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _status_rank(row):
    """Newest row, matching release_acceptance._latest_actions_status.

    A higher integer status id beats a later clock. Rows without an id stay
    in timestamp order, so several statuses posted in one second stay ordered
    by id and an older success cannot hide a newer failure.
    """
    ident = row.get("id")
    return (ident if type(ident) is int else -1, _status_time(row) or _STATUS_FLOOR)
_WIP = re.compile(r"(?i)^(?:wip\s*[:：]|draft\b)")
_PRIORITY = {"record_version": 0, "reconcile_merged": 1, "publish_main": 2,
             "publish_preview": 3, "recover_merge": 4, "retarget_main": 5,
             "retarget_preview": 6, "repair": 7}
_ACT = {"record_version", "reconcile_merged", "publish_main", "publish_preview",
        "recover_merge", "retarget_main", "retarget_preview", "repair"}
_FOUNDATION = "layho/web-app-init-base-env"
# Page modules the running checkout does not receive until an accepted main
# upgrade. app/main.py stays in the checkout so the site title is unchanged.
# app/operations.py stays too: generated apps rewrite its updater label.
PAGE_MODULES = (
    "app/application_root.py",
    "app/agent_branch_link.py",
    "app/pr_tracking.py",
    "app/feedback_delivery.py",
    "app/feedback_queue.py",
    "app/development_tasks.py",
    "app/release_acceptance.py",
    "scripts/sync_development_tasks.py",
    "scripts/sync_feedback.py",
)
_OVERLAY_MARKER = "# foundation-page-overlay"
_SITECUSTOMIZE = """# foundation-page-overlay
import os
import sys

_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "foundation-page-overlay"))
_FILES = {
    "app.application_root": "app/application_root.py",
    "app.agent_branch_link": "app/agent_branch_link.py",
    "app.pr_tracking": "app/pr_tracking.py",
    "app.feedback_delivery": "app/feedback_delivery.py",
    "app.feedback_queue": "app/feedback_queue.py",
    "app.development_tasks": "app/development_tasks.py",
    "app.release_acceptance": "app/release_acceptance.py",
    "scripts.sync_development_tasks": "scripts/sync_development_tasks.py",
    "scripts.sync_feedback": "scripts/sync_feedback.py",
}

def _install():
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if any("pytest" in arg for arg in sys.argv):
        return
    if not os.path.isdir(_ROOT):
        return

    def _under_test():
        # site.py imports this hook before `python -m pytest` puts pytest on argv.
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return True
        return any("pytest" in arg for arg in sys.argv)

    class _Finder:
        def find_spec(self, fullname, path, target=None):
            if _under_test():
                return None
            rel = _FILES.get(fullname)
            if rel is None:
                return None
            file = os.path.join(_ROOT, rel)
            if not os.path.isfile(file):
                return None
            from importlib.machinery import SourceFileLoader
            from importlib.util import spec_from_loader
            return spec_from_loader(fullname, SourceFileLoader(fullname, file))

    sys.meta_path.insert(0, _Finder())

_install()
"""
# The interpreter's own sitecustomize is found first, so a site-packages
# file of that name never runs. site.py executes this import while adding
# the virtualenv.
_PTH = "# foundation-page-overlay\nimport foundation_page_overlay\n"


def load_page_sources(show):
    """Collect allowlisted blobs. A missing, empty, or binary file rejects the set."""
    sources = {}
    for rel in PAGE_MODULES:
        raw = show(rel)
        if not isinstance(raw, (bytes, bytearray)):
            return None
        blob = bytes(raw)
        if not blob or len(blob) > 1_000_000 or b"\x00" in blob:
            return None
        sources[rel] = blob
    return sources


def _inside(path, root):
    path = Path(path)
    root = Path(root)
    if path.is_symlink() or root.is_symlink():
        raise ValueError("page overlay")
    resolved = path.resolve()
    base = root.resolve()
    if resolved != base and base not in resolved.parents:
        raise ValueError("page overlay")
    return resolved


def _write_bytes(path, raw):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("page overlay")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    if temporary.is_symlink():
        raise ValueError("page overlay")
    with temporary.open("wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def write_page_overlay(checkout, sources, *, overlay_dir, sitecustomize):
    """Install allowlisted modules beside the checkout, never inside the git tree.

    An existing sitecustomize without the marker is left untouched.
    """
    if set(sources) != set(PAGE_MODULES):
        raise ValueError("page overlay")
    for rel, raw in sources.items():
        if not isinstance(raw, (bytes, bytearray)) or not raw or len(raw) > 1_000_000 or b"\x00" in raw:
            raise ValueError("page overlay")
    checkout = Path(checkout)
    venv_path = checkout / ".venv"
    if checkout.is_symlink() or not checkout.is_dir() or not venv_path.is_dir():
        raise ValueError("page overlay")
    # Derived checkouts point .venv at a directory inside the same checkout.
    venv = venv_path.resolve()
    checkout_root = checkout.resolve()
    if venv.is_symlink() or (checkout_root != venv and checkout_root not in venv.parents):
        raise ValueError("page overlay")
    overlay_dir = _inside(overlay_dir, venv)
    sitecustomize = _inside(sitecustomize, venv)
    hook = _inside(sitecustomize.with_name("foundation_page_overlay.py"), venv)
    pth = _inside(sitecustomize.with_name("foundation-page-overlay.pth"), venv)
    if hook.is_file() and _OVERLAY_MARKER not in hook.read_text(encoding="utf-8", errors="replace"):
        return "foreign"
    if pth.is_file() and _OVERLAY_MARKER not in pth.read_text(encoding="utf-8", errors="replace"):
        return "foreign"
    changed = False
    overlay_dir.mkdir(parents=True, exist_ok=True)
    for rel, raw in sources.items():
        dest = _inside(overlay_dir / rel, overlay_dir)
        if dest.is_file() and not dest.is_symlink() and dest.read_bytes() == bytes(raw):
            continue
        _write_bytes(dest, bytes(raw))
        changed = True
    # The overlay's __file__ is not the checkout. Page modules read this pointer.
    pointer = _inside(overlay_dir / "checkout-root", overlay_dir)
    pointer_text = (str(checkout_root) + "\n").encode("utf-8")
    if b"\n" in pointer_text[:-1] or b"\x00" in pointer_text:
        raise ValueError("page overlay")
    if pointer.is_symlink() or not pointer.is_file() or pointer.read_bytes() != pointer_text:
        _write_bytes(pointer, pointer_text)
        changed = True
    text = _SITECUSTOMIZE.encode("utf-8")
    if not hook.is_file() or hook.read_bytes() != text:
        _write_bytes(hook, text)
        changed = True
    pth_text = _PTH.encode("utf-8")
    if not pth.is_file() or pth.read_bytes() != pth_text:
        _write_bytes(pth, pth_text)
        changed = True
    if (sitecustomize.is_file() and not sitecustomize.is_symlink()
            and _OVERLAY_MARKER in sitecustomize.read_text(encoding="utf-8", errors="replace")):
        sitecustomize.unlink()
        changed = True
    return "updated" if changed else "unchanged"


def web_process_matches(uid_text, command, checkout, uid):
    """True only for this user's uvicorn serving this checkout."""
    if str(uid_text) != str(uid):
        return False
    if not isinstance(command, str):
        return False
    root = str(Path(checkout))
    if root + "/" not in command:
        return False
    return "uvicorn app.main:app" in command


def _site_packages(checkout):
    lib = Path(checkout) / ".venv" / "lib"
    if not lib.is_dir() or lib.is_symlink():
        return None
    found = [path for path in lib.glob("python*/site-packages")
             if path.is_dir() and not path.is_symlink()]
    if len(found) != 1:
        return None
    return found[0]


def preview_station_missing(checkouts):
    """Main web checkout exists and no preview web checkout is installed."""
    names = []
    for checkout in checkouts:
        name = getattr(checkout, "name", "")
        if isinstance(name, str):
            names.append(name)
    return any(not name.endswith("-preview") for name in names) and not any(
        name.endswith("-preview") for name in names)


def read_acceptance_receipt(checkout, sha):
    """Read one owner receipt for an exact candidate. Never writes one.

    A missing file, a symlink, or a file another user can change stays false.
    The filename is the candidate. The body must name an acceptance issue.
    """
    if not delivery_lane.sha(sha):
        return None
    root = Path(checkout)
    directory = root / "logs" / "release-acceptance"
    path = directory / (sha + ".json")
    try:
        if root.is_symlink() or not root.is_dir() or directory.is_symlink() or path.is_symlink():
            return None
        for holder in (root, root / "logs", directory):
            if holder.is_symlink() or not holder.is_dir():
                return None
            info = holder.stat()
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 4096):
            return None
        raw = os.read(fd, 4097)
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return None
    issue = data.get("issue") if isinstance(data, dict) else None
    if (not isinstance(data, dict) or data.get("decision") != "accepted"
            or type(issue) is not int or issue <= 0):
        return None
    return data


def _checkouts_for(repository):
    root = Path("/Library/LaunchDaemons")
    if not root.is_dir():
        return []
    found = []
    for path in sorted(root.glob("com.appinit.*.web.plist")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            data = plistlib.loads(path.read_bytes())
        except (OSError, ValueError, TypeError, plistlib.InvalidFileException):
            continue
        work = data.get("WorkingDirectory") if isinstance(data, dict) else None
        if not isinstance(work, str) or not work.startswith("/"):
            continue
        checkout = Path(work)
        if checkout.is_symlink() or not checkout.is_dir():
            continue
        try:
            meta = json.loads((checkout / ".app-init.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if isinstance(meta, dict) and meta.get("repository") == repository:
            found.append(checkout)
    return found


def bridge_search_blocked(mode):
    """True when neither the group nor other may search this directory."""
    return (mode & 0o011) == 0


def bridge_read_blocked(mode):
    """True when neither the group nor other may read this file."""
    return (mode & 0o044) == 0


def _bridge_ace_present(text, right):
    if not isinstance(text, str) or right not in {"search", "read"}:
        return False
    for line in text.splitlines():
        if "user:_basepreview allow " not in line:
            continue
        rights = line.split("allow ", 1)[-1].replace(" ", "").split(",")
        if right in rights:
            return True
    return False


def _can_grant(info):
    euid = os.geteuid()
    return euid == 0 or info.st_uid == euid


def _grant_ace(path, entry, right):
    listed = subprocess.run(["/bin/ls", "-lde", str(path)], text=True, capture_output=True, timeout=5, check=False)
    if listed.returncode != 0 or _bridge_ace_present(listed.stdout, right):
        return
    subprocess.run(["/bin/chmod", "+a", entry, str(path)], text=True, capture_output=True, timeout=5, check=False)


def grant_bridge_checkout(checkout):
    """Let the project bridge stat a private Main checkout and read its mode.

    The bridge runs as _basepreview and creates its workspace only after it
    can read runtime_mode. A mode 0700 checkout owned by the app account
    hides that file. This adds one non-recursive search ACE on the checkout
    and its app-init parent, and one read ACE on .app-init.json. It does not
    change mode bits, follow a symlink, or grant write. Pytest does not touch
    the host. A failure leaves the checkout unchanged.
    """
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    try:
        checkout = Path(checkout)
        if not checkout.is_absolute() or checkout.is_symlink():
            return
        info = checkout.lstat()
        meta = checkout / ".app-init.json"
        meta_info = meta.lstat()
        if (not stat.S_ISDIR(info.st_mode) or meta.is_symlink()
                or not stat.S_ISREG(meta_info.st_mode) or not _can_grant(info)
                or not _can_grant(meta_info)):
            return
        parent = checkout.parent
        parent_info = parent.lstat()
        if (parent.name == "app-init" and not parent.is_symlink()
                and stat.S_ISDIR(parent_info.st_mode) and _can_grant(parent_info)
                and bridge_search_blocked(parent_info.st_mode)):
            _grant_ace(parent, "user:_basepreview allow search", "search")
        if bridge_search_blocked(info.st_mode):
            _grant_ace(checkout, "user:_basepreview allow search", "search")
        if bridge_read_blocked(meta_info.st_mode):
            _grant_ace(meta, "user:_basepreview allow read", "read")
    except (OSError, ValueError, subprocess.SubprocessError):
        return


def _restart_verified_web(checkout):
    """Signal only the pid whose live command is this checkout's uvicorn."""
    pid_path = Path(checkout) / "logs" / "web.pid"
    try:
        pid_text = pid_path.read_text(encoding="ascii").strip()
    except OSError:
        return False
    if not pid_text.isdigit() or int(pid_text) <= 1:
        return False
    completed = subprocess.run(["/bin/ps", "-p", str(int(pid_text)), "-o", "uid=,command="], text=True, capture_output=True, timeout=5, check=False)
    if completed.returncode:
        return False
    parts = completed.stdout.strip().split(None, 1)
    if len(parts) != 2 or not web_process_matches(parts[0], parts[1], checkout, os.getuid()):
        return False
    os.kill(int(pid_text), signal.SIGTERM)
    return True


def load_merge_module(path):
    spec = importlib.util.spec_from_file_location("app_merge_refresh", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _source_digest():
    digest = hashlib.sha256()
    for path in (Path(__file__).resolve(), Path(delivery_lane.__file__).resolve()):
        digest.update(path.read_bytes())
    return digest.digest()


class Coordinator:
    def __init__(self, repository, web, token_file, merge_module, lane=delivery_lane):
        self.repo = repository
        self.web = web.rstrip("/")
        self.token = Path(token_file).read_text(encoding="ascii").strip()
        self.merge = merge_module
        self.lane = lane
        self.api_base = self.web + "/api/v1/repos/" + self.repo
        self.remote = self.web + "/" + self.repo + ".git"

    def api(self, method, path, data=None):
        request = urllib.request.Request(
            self.api_base + path, method=method,
            data=json.dumps(data).encode() if data is not None else None,
            headers={"Authorization": "token " + self.token,
                     "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=20) as reply:
                raw = reply.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise

    def auth_remote(self):
        if self.remote.startswith("http://"):
            return self.remote.replace("http://", "http://layho:" + self.token + "@", 1)
        return self.remote

    def git(self, args, cwd=None, env=None):
        outer = env if env is not None else {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True,
                              env=outer)

    def _branch(self, name):
        payload = self.api("GET", "/branches/" + name)
        commit = (payload or {}).get("commit") or {}
        value = commit.get("id") or commit.get("sha")
        return value if self.lane.sha(value) else None

    def _receipt(self, head):
        statuses = self.api("GET", f"/commits/{head}/statuses?limit=50") or []
        if not isinstance(statuses, list):
            return None
        rows = [item for item in statuses
                if isinstance(item, dict) and item.get("context") == "delivery-ci/exact-candidate"]
        if not rows:
            return None
        latest = max(rows, key=_status_rank)
        state = latest.get("status") or latest.get("state")
        if state != "success":
            return None
        match = _RECEIPT.fullmatch(latest.get("description") or "")
        if match is None or match.group(2) != head:
            return None
        return {"run": match.group(1), "head": match.group(2), "base": match.group(3),
                "merge": match.group(4), "tree": match.group(5)}

    def _fetch(self, commits, *, preview=True):
        folder = tempfile.mkdtemp(prefix="app-coordinator-")
        result = self.git(["init", "--bare", "--quiet", folder])
        if result.returncode:
            raise RuntimeError("repository")
        remote = self.auth_remote()
        # An installed single runtime has no Preview ref. Missing it must not
        # abort the Main queue. The mode switch still fetches both.
        for ref in (("main", "preview") if preview else ("main",)):
            result = self.git(["--git-dir", folder, "fetch", "-q", remote,
                               f"+refs/heads/{ref}:refs/heads/{ref}"])
            if result.returncode:
                raise RuntimeError("fetch")
        missing = set()
        for commit in commits:
            if not self.lane.sha(commit):
                continue
            result = self.git(["--git-dir", folder, "fetch", "-q", remote,
                               "+" + commit + ":refs/coordinator/" + commit])
            # One unreachable head must not stop Main resume or the other requests.
            if result.returncode:
                missing.add(commit)
                print("deferred fetch " + commit, flush=True)
        return folder, missing

    def _ancestor(self, folder, older, newer):
        result = self.git(["--git-dir", folder, "merge-base", "--is-ancestor", older, newer])
        if result.returncode == 0:
            return True
        if result.returncode == 1:
            return False
        raise RuntimeError("ancestry")

    def _run(self, folder):
        def run(args, env=None):
            return self.git(["--git-dir", folder, *args], env=env)
        return run

    def _installed_runtime_mode(self):
        """Mode recorded on the installed Main checkout. Tests do not read the host."""
        if self.repo == _FOUNDATION:
            return ""
        if os.environ.get("PYTEST_CURRENT_TEST"):
            mode = getattr(self, "_runtime_mode_override", "") or ""
            return mode if mode in {"single", "dual"} else ""
        modes = []
        try:
            checkouts = _checkouts_for(self.repo)
        except OSError:
            return ""
        for checkout in checkouts:
            if checkout.name.endswith("-preview"):
                continue
            grant_bridge_checkout(checkout)
            try:
                meta = json.loads((checkout / ".app-init.json").read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            mode = meta.get("runtime_mode") if isinstance(meta, dict) else None
            if mode in {"single", "dual"}:
                modes.append(mode)
        if "dual" in modes:
            return "dual"
        return "single" if modes else ""

    def _tree_runtime_mode(self, folder, sha):
        if not self.lane.sha(sha):
            return ""
        shown = self.git(["--git-dir", folder, "show", sha + ":.app-init.json"])
        if shown.returncode or not shown.stdout:
            return ""
        try:
            meta = json.loads(shown.stdout)
        except (UnicodeError, ValueError, TypeError):
            return ""
        mode = meta.get("runtime_mode") if isinstance(meta, dict) else None
        return mode if mode in {"single", "dual"} else ""

    def _publishes_main_only(self, folder, head):
        """True when this request must move Main and must not move Preview.

        An installed dual app cannot be flipped by a pull request. The
        foundation repository never consults the field. A missing installed
        mode can publish the candidate that introduces runtime_mode single.
        """
        if self.repo == _FOUNDATION:
            return False
        installed = self._installed_runtime_mode()
        if installed == "dual":
            return False
        if installed == "single":
            return True
        return self._tree_runtime_mode(folder, head) == "single"

    def _single_lane(self, folder, head, base_ref, main):
        if not self._publishes_main_only(folder, head):
            return False
        if self._installed_runtime_mode() == "single":
            return True
        # The mode commit itself is authorized only by an exact candidate
        # bound to the current Main. Until then this queue stays on Preview.
        if base_ref != "main":
            return False
        receipt = self._receipt(head) or {}
        return receipt.get("head") == head and receipt.get("base") == main

    def _decision(self, pr, preview, main, folder):
        head_obj = pr.get("head") or {}
        base_obj = pr.get("base") or {}
        head, ref = head_obj.get("sha"), head_obj.get("ref")
        base_ref = base_obj.get("ref")
        if not self.lane.sha(head) or not isinstance(ref, str) or not _REF.fullmatch(ref):
            return None
        upgrade = ref.startswith("base-upgrade/")
        single = self._single_lane(folder, head, base_ref, main)
        if base_ref == "main" and not upgrade and not single:
            return None
        if base_ref not in {"preview", "main"}:
            return None
        receipt = self._receipt(head) or {}
        # Single mode's only baseline is the current Main SHA. The lane still
        # returns its internal publish_preview action; the push below is Main.
        fact_preview = main if single else preview
        contains_main = self._ancestor(folder, main, head)
        contains_preview = self._ancestor(folder, fact_preview, head)
        preview_contains_head = self._ancestor(folder, head, fact_preview)
        main_contains_head = self._ancestor(folder, head, main)
        computed = ""
        preview_conflict = False
        main_can_fast_forward = False
        if receipt.get("base") == fact_preview and contains_main:
            built = self.merge.deterministic_merge(folder, fact_preview, head)
            if built and self.lane.sha(built):
                computed = built
                main_can_fast_forward = self._ancestor(folder, main, built)
            else:
                preview_conflict = True
        title = pr.get("title") if isinstance(pr.get("title"), str) else ""
        # The installed app keeps its original merge helper. The note decision
        # is on the lane that this refresh already copies.
        try:
            version_due = bool(self.lane.version_due(self._run(folder), head, title))
        except (OSError, ValueError):
            version_due = False
        # Main moves only after the preview station has a durable acceptance
        # receipt and the matching open authorization issue. A missing receipt
        # stays wait_acceptance. Single mode reuses auto_main and does not
        # read that receipt. This process does not write either record.
        return self.lane.queue_action({
            "policy": "auto_main" if single else "acceptance",
            "runtime_mode": "single" if single else "",
            "preview": fact_preview, "main": main, "head": head,
            "base_ref": base_ref, "upgrade": upgrade,
            "ever_tested": bool(receipt),
            "contains_main": contains_main, "contains_preview": contains_preview,
            "preview_contains_head": preview_contains_head,
            "main_contains_head": main_contains_head,
            "receipt_head": receipt.get("head") or "",
            "receipt_base": receipt.get("base") or "",
            "receipt_merge": receipt.get("merge") or "",
            "computed_merge": computed,
            "preview_conflict": preview_conflict,
            "recovery_conflict": False,
            "main_can_fast_forward": main_can_fast_forward,
            "acceptance_ready": False if single else self._acceptance_ready(computed, main),
            "version_due": version_due,
            "pr_open": pr.get("state") != "closed" and pr.get("merged") is not True,
        })

    def _acceptance_ready(self, computed, main):
        if not self.lane.sha(computed) or not self.lane.sha(main):
            return False
        for checkout in _checkouts_for(self.repo):
            if not checkout.name.endswith("-preview"):
                continue
            receipt = read_acceptance_receipt(checkout, computed)
            if receipt and self._issue_authorizes(computed, receipt["issue"], main):
                return True
        return False

    def _issue_authorizes(self, sha, issue, main):
        row = self.api("GET", "/issues/" + str(issue))
        if not isinstance(row, dict) or row.get("state") != "open" or type(row.get("number")) is not int:
            return False
        if row.get("pull_request") or row.get("title") != "[BASE-ACCEPTANCE " + sha + "]" or row.get("number") != issue:
            return False
        body = row.get("body") or ""
        marker = "[BASE_ACCEPTANCE] "
        if not isinstance(body, str) or not body.startswith(marker) or "\n" in body:
            return False
        try:
            payload = json.loads(body[len(marker):])
        except ValueError:
            return False
        expected = payload.get("expected_main_sha") if isinstance(payload, dict) else None
        return (isinstance(payload, dict) and payload.get("schema") == 1
                and payload.get("candidate_sha") == sha and expected == main
                and self.lane.sha(expected))

    def _note_missing_preview_station(self):
        """The main updater cannot select a preview SHA that has no station.

        deploy_application_environments remains the installer. This tick does
        not clone, sudo, or write a LaunchDaemon. Single mode has no Preview
        station and does not report one as missing.
        """
        if self._installed_runtime_mode() == "single":
            return
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        try:
            checkouts = _checkouts_for(self.repo)
        except OSError:
            return
        if preview_station_missing(checkouts):
            print("preview_environment_absent " + self.repo, flush=True)

    def _push(self, folder, commit, ref):
        return self._push_refs(folder, commit, [ref])

    def _push_refs(self, folder, commit, refs):
        if not self.lane.sha(commit) or not refs or any(not _REF.fullmatch(ref) for ref in refs):
            return False
        args = ["--git-dir", folder, "push"]
        if len(refs) > 1:
            args.append("--atomic")
        args.append(self.auth_remote())
        args.extend(commit + ":refs/heads/" + ref for ref in refs)
        result = self.git(args)
        if result.returncode == 0:
            return True
        # The remote URL embeds the credential. Keep the rejection class only.
        text = (result.stderr or "") + (result.stdout or "")
        kind = "non-fast-forward" if "non-fast-forward" in text or "fetch first" in text else "push rejected"
        print("deferred push " + " ".join(refs) + ": " + kind, flush=True)
        return False

    def _label_id(self):
        rows = self.api("GET", "/labels?limit=50") or []
        if not isinstance(rows, list):
            return None
        for row in rows:
            if isinstance(row, dict) and row.get("name") == "preview-demand" and type(row.get("id")) is int:
                return row["id"]
        return None

    def _repair_open(self, fingerprint):
        marker = "delivery-conflict: " + fingerprint
        for page in range(1, 6):
            rows = self.api("GET", "/issues?state=open&limit=50&page=" + str(page))
            if not isinstance(rows, list):
                return None
            for row in rows:
                body = row.get("body") if isinstance(row, dict) else ""
                if isinstance(body, str) and marker in body.splitlines():
                    return True
            if len(rows) < 50:
                return False
        return None

    def _repair(self, number, preview, main, head, paths):
        fingerprint = self.lane.conflict_fingerprint(self.repo, number, preview, main, head, paths)
        existing = self._repair_open(fingerprint)
        if existing is None or existing:
            print("repair " + str(number) + ": already open or unreadable", flush=True)
            return
        label = self._label_id()
        if label is None:
            print("repair " + str(number) + ": preview-demand label missing", flush=True)
            return
        shown = [path for path in paths if self.lane.plain_path(path)][:20]
        body = "\n".join([
            "delivery-conflict: " + fingerprint,
            "repository: " + self.repo,
            "pull: " + str(number),
            "preview: " + preview,
            "main: " + main,
            "head: " + head,
            "paths:",
            *["- " + path for path in shown],
            "",
            "The delivery queue could not rebuild this candidate because the current Main and Preview baselines conflict with the branch.",
            "Do not force-push. Resolve the conflict on this branch so the exact-candidate test can run again.",
        ])
        created = self.api("POST", "/issues", {
            "title": "delivery conflict on PR #" + str(number),
            "body": body,
            "labels": [label],
        })
        if not isinstance(created, dict) or type(created.get("number")) is not int:
            print("repair " + str(number) + ": create failed", flush=True)
            return
        print("repair " + str(number) + ": issue " + str(created["number"]), flush=True)

    def _strategy_rejected(self, error):
        if not isinstance(error, urllib.error.HTTPError) or error.code not in (400, 405):
            return False
        try:
            raw = error.read()
        except OSError:
            return False
        text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else ""
        return "strategy: manually-merged" in text and "not allowed" in text

    def _enable_recorded_merge(self):
        """Turn on recorded merges for a repository that still rejects the style.

        Gitea 1.25 ignores allow_manual_merge unless has_pull_requests is in
        the same body. Autodetect is left unchanged: enabling it can close a
        pull request that has no exact-candidate receipt.
        """
        try:
            updated = self.api("PATCH", "", {
                "allow_manual_merge": True,
                "has_pull_requests": True,
            })
        except urllib.error.HTTPError:
            return False
        return (isinstance(updated, dict) and updated.get("allow_manual_merge") is True
                and updated.get("has_pull_requests") is True
                and updated.get("autodetect_manual_merge") is not True)

    def _record_existing_merge(self, number, preview, head):
        payload = {
            "do": "manually-merged",
            "merge_commit_id": preview,
            "head_commit_id": head,
            "delete_branch_after_merge": False,
        }
        path = "/pulls/" + str(number) + "/merge"
        try:
            return self.api("POST", path, payload)
        except urllib.error.HTTPError as error:
            if not self._strategy_rejected(error):
                raise
            if not self._enable_recorded_merge():
                print("deferred " + str(number) + ": manual merge disabled", flush=True)
                return None
            return self.api("POST", path, payload)

    def _execute(self, action, pr, preview, main, folder):
        number = pr.get("number")
        head = pr["head"]["sha"]
        ref = pr["head"]["ref"]
        if action == "record_version":
            title = pr.get("title") if isinstance(pr.get("title"), str) else ""
            new = self.lane.record_release(self._run(folder), head, title)
            if not self.lane.sha(new) or new == head:
                print("deferred " + str(number) + ": version unchanged", flush=True)
                return
            if self._push(folder, new, ref):
                print("recorded version " + str(number) + " " + new, flush=True)
            return
        if action == "reconcile_merged":
            single = self._publishes_main_only(folder, head)
            published = main if single else preview
            current = self._branch("main" if single else "preview")
            title = pr.get("title") if isinstance(pr.get("title"), str) else ""
            if current != published or not self._ancestor(folder, head, published):
                print("deferred " + str(number) + ": baseline moved", flush=True)
                return
            receipt = self._receipt(head) or {}
            if receipt.get("head") != head or self.lane.version_due(self._run(folder), head, title):
                print("deferred " + str(number) + ": receipt moved", flush=True)
                return
            # Record the merge that already exists. Do not create another commit.
            merged = self._record_existing_merge(number, published, head)
            closed = isinstance(merged, dict) and (merged.get("merged") is True or merged.get("state") == "closed")
            print(("reconciled " if closed else "deferred ") + str(number), flush=True)
            return
        if action == "retarget_main":
            if not self._publishes_main_only(folder, head):
                return
            updated = self.api("PATCH", "/pulls/" + str(number), {"base": "main"})
            base = ((updated or {}).get("base") or {}).get("ref")
            print(("retargeted " if base == "main" else "deferred ") + str(number), flush=True)
            return
        if action == "retarget_preview":
            if self._publishes_main_only(folder, head):
                return
            updated = self.api("PATCH", "/pulls/" + str(number), {"base": "preview"})
            base = ((updated or {}).get("base") or {}).get("ref")
            print(("retargeted " if base == "preview" else "deferred ") + str(number), flush=True)
            return
        if action == "recover_merge":
            single = self._publishes_main_only(folder, head)
            baselines = [main] if single else [main, preview]
            new, paths = self.lane.combine(self._run(folder), head, baselines)
            if paths:
                self._repair(number, preview, main, head, paths)
                return
            if new == head:
                receipt = self._receipt(head) or {}
                baseline = main if single else preview
                if receipt.get("base") == baseline:
                    return
                message = "Retest " + main if single else "Retest " + preview + " " + main
                new = self.lane.same_tree_commit(self._run(folder), head, message)
                if new == head:
                    return
            if not self._push(folder, new, ref):
                return
            print("rebuilt " + str(number) + " " + new, flush=True)
            return
        if action == "repair":
            self._repair(number, preview, main, head, ["conflict"])
            return
        if action in {"publish_preview", "publish_main"}:
            # publish_preview stays the lane's internal action. Single mode
            # pushes and logs only Main.
            single = self._publishes_main_only(folder, head)
            branch = "main" if single else ("preview" if action == "publish_preview" else "main")
            baseline = main if single else preview
            current = self._branch(branch)
            expected = main if branch == "main" else preview
            if current != expected:
                print("deferred " + str(number) + ": baseline moved", flush=True)
                return
            receipt = self._receipt(head) or {}
            built = self.merge.deterministic_merge(folder, baseline, head)
            if built != receipt.get("merge"):
                print("deferred " + str(number) + ": receipt moved", flush=True)
                return
            receipt_tree = receipt.get("tree")
            if not self.lane.sha(receipt_tree):
                print("deferred " + str(number) + ": receipt tree", flush=True)
                return
            shown = self.git(["--git-dir", folder, "rev-parse", built + "^{tree}"])
            if shown.returncode or (shown.stdout or "").strip() != receipt_tree:
                print("deferred " + str(number) + ": receipt tree", flush=True)
                return
            if not self._ancestor(folder, expected, built):
                print("deferred " + str(number) + ": not a fast-forward", flush=True)
                return
            if self._push_refs(folder, built, [branch]):
                print("published " + branch + " " + str(number) + " " + built, flush=True)

    def _eligible(self, pr):
        if not isinstance(pr, dict) or type(pr.get("number")) is not int or pr.get("number") <= 0:
            return False
        if pr.get("draft") is True or pr.get("state") == "closed" or pr.get("merged") is True:
            return False
        title = pr.get("title") if isinstance(pr.get("title"), str) else ""
        if _WIP.match(title.strip()):
            return False
        return True

    def _installed_foundation_sha(self):
        path = os.environ.get("FOUNDATION_RUNTIME_SHA_FILE")
        if not path:
            path = str(Path.home() / ".local/share/macmini-foundation-upgrades/runtime-installed-sha")
        try:
            return Path(path).read_text(encoding="ascii").strip()
        except OSError:
            return None

    def _foundation_remote(self):
        remote = self.web + "/layho/web-app-init-base-env.git"
        if remote.startswith("http://"):
            return remote.replace("http://", "http://layho:" + self.token + "@", 1)
        return remote

    def _foundation_page_sources(self, installed):
        folder = tempfile.mkdtemp(prefix="foundation-page-")
        try:
            if self.git(["init", "--bare", "--quiet", folder]).returncode:
                return None
            remote = self._foundation_remote()
            fetched = self.git(["--git-dir", folder, "fetch", "-q", remote,
                                "+refs/heads/preview:refs/heads/preview"])
            if fetched.returncode:
                return None
            tip = self.git(["--git-dir", folder, "rev-parse", "refs/heads/preview"])
            if tip.returncode or tip.stdout.strip() != installed:
                return None

            def show(rel):
                shown = self.git(["--git-dir", folder, "show", installed + ":" + rel])
                if shown.returncode or shown.stdout is None:
                    return None
                return shown.stdout.encode("utf-8")

            return load_page_sources(show)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def publish_page_modules(self):
        """Copy reviewed page modules from the installed foundation preview.

        The delivery lock must not block this. A pytest run does not touch
        installed checkouts. Git errors stay off stdout because the remote
        carries the token.
        """
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        try:
            installed = self._installed_foundation_sha()
            if not self.lane.sha(installed):
                return
            sources = None
            for checkout in _checkouts_for(self.repo):
                site = _site_packages(checkout)
                if site is None:
                    continue
                if sources is None:
                    sources = self._foundation_page_sources(installed)
                if not sources:
                    return
                status = write_page_overlay(
                    checkout, sources,
                    overlay_dir=checkout / ".venv" / "foundation-page-overlay",
                    sitecustomize=site / "sitecustomize.py")
                if status == "updated":
                    _restart_verified_web(checkout)
        except (OSError, RuntimeError, ValueError):
            print("page modules deferred", flush=True)

    def tick(self):
        self.publish_page_modules()
        self._note_missing_preview_station()
        held = self.lane.try_lock(self.repo)
        if held is None:
            print("held " + self.repo, flush=True)
            return
        try:
            self._tick_locked()
        finally:
            held.release()

    def _publish_accepted_main(self, preview, main):
        """Fast-forward Main to the preview tip the owner already accepted.

        A closed pull request is no longer in the open queue. The receipt and
        the open authorization issue remain the only permission to move Main.
        """
        if preview == main or not self._acceptance_ready(preview, main):
            return
        folder, missing = self._fetch([preview, main])
        try:
            if preview in missing or main in missing or not self._ancestor(folder, main, preview):
                print("deferred main: not a fast-forward", flush=True)
                return
            if self._push_refs(folder, preview, ["main"]):
                print("published main " + preview, flush=True)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def _tick_locked(self):
        single = self._installed_runtime_mode() == "single"
        if single:
            main = self._branch("main")
            if main is None:
                return
            preview = main
        else:
            preview, main = self._branch("preview"), self._branch("main")
            if preview is None or main is None:
                return
            self._publish_accepted_main(preview, main)
        pulls = self.api("GET", "/pulls?state=open&limit=50") or []
        if not isinstance(pulls, list):
            return
        heads = []
        eligible = []
        for pr in pulls:
            if not self._eligible(pr):
                continue
            head = (pr.get("head") or {}).get("sha")
            if self.lane.sha(head):
                heads.append(head)
                eligible.append(pr)
        folder, missing = self._fetch(heads, preview=not single)
        try:
            eligible = [pr for pr in eligible if (pr.get("head") or {}).get("sha") not in missing]
            if not eligible:
                return
            ranked = []
            for pr in eligible:
                try:
                    action = self._decision(pr, preview, main, folder)
                except (RuntimeError, ValueError, OSError):
                    continue
                if action not in _ACT:
                    continue
                ranked.append((_PRIORITY[action], pr["number"], action, pr))
            if not ranked:
                return
            ranked.sort()
            _, _, action, pr = ranked[0]
            self._execute(action, pr, preview, main, folder)
        finally:
            shutil.rmtree(folder, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", required=True)
    parser.add_argument("--web", default="http://127.0.0.1:3000")
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--merge-refresh", type=Path, required=True)
    parser.add_argument("--interval", type=int, default=15)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    stamp = _source_digest()
    coordinator = Coordinator(args.repository, args.web, args.token_file,
                              load_merge_module(args.merge_refresh))
    while True:
        if _source_digest() != stamp:
            os.execv(sys.executable, [sys.executable, *sys.argv])
        try:
            coordinator.tick()
        except Exception as error:
            print("coordinator error: " + type(error).__name__, flush=True)
        if args.once:
            return
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    main()
