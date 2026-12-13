"""Read-only provenance and official foundation version status."""
import base64
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from . import upgrade_status
from . import api_performance
from .github_budget import github_request_route, open_github

REPOSITORY = "layho/web-app-init-base-env"
ROOT = Path(__file__).resolve().parents[1]
API = f"https://api.github.com/repos/{REPOSITORY}"
GIT_URL = f"https://github.com/{REPOSITORY}.git"
RAW = f"https://raw.githubusercontent.com/{REPOSITORY}"
LEGAL_SOURCES = {"git_raw", "gitea_api", "github_api"}
_cache = {"latest": None, "checked_at": None, "stale": True, "expires": 0.0,
          "attempted_at": None, "source": None, "error": None, "last_attempt": None}
_lock = threading.Lock()
_cache_loaded = False
CACHE_PATH = ROOT / "logs" / "foundation-version.json"


def _saved_status():
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        latest = data.get("latest")
        if latest is not None and (not isinstance(latest, dict)
                                   or version_info(latest.get("version"), latest.get("sha")) != latest):
            return None
        source = data.get("source") if data.get("source") in LEGAL_SOURCES else None
        checked_value = data.get("checked_at") if source else None
        checked = datetime.fromisoformat(checked_value) if checked_value else None
        if checked and checked.tzinfo is None:
            return None
        age = max(0, (datetime.now(timezone.utc) - checked.astimezone(timezone.utc)).total_seconds()) if checked else 0
        return {"latest": latest, "checked_at": checked_value,
                "stale": bool(data.get("stale") or not checked or age > 300 or source is None),
                "attempted_at": data.get("attempted_at"), "source": source,
                "error": data.get("error")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"latest": None, "checked_at": None, "stale": True,
                "attempted_at": None, "source": None, "error": None}


def _persist_status():
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    data = {key: _cache.get(key) for key in
            ("latest", "checked_at", "stale", "attempted_at", "source", "error")}
    fd, name = tempfile.mkstemp(prefix=CACHE_PATH.name + ".", suffix=".tmp", dir=CACHE_PATH.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, CACHE_PATH)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def refresh_if_due():
    """Refresh official version metadata from the existing background worker."""
    saved = _saved_status()
    # A check without a legal source has not succeeded, so the worker queries
    # again instead of waiting out the failure backoff.
    if saved is None or saved.get("source") not in LEGAL_SOURCES:
        return latest_status(force=True)
    attempted = saved.get("attempted_at")
    if saved["stale"] and attempted:
        try:
            if (datetime.now(timezone.utc) - datetime.fromisoformat(attempted)).total_seconds() < 60:
                return saved
        except (TypeError, ValueError):
            pass
    if saved["stale"]:
        return latest_status(force=True)
    return saved


def version_info(version, sha):
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?", version):
        return None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return None
    return {"version": version, "sha": sha}


def registered_version():
    try:
        metadata = json.loads((ROOT / ".app-init.json").read_text(encoding="utf-8"))
        foundation = metadata["foundation"]
        if foundation["schema"] != 1 or foundation["repository"] != REPOSITORY:
            return None
        return version_info(foundation["version"], foundation["sha"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


class GitHubPublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        return github_request_route(redirected) if redirected is not None else None


def get_json(url):
    request = Request(url, headers={"Accept": "application/vnd.github+json",
                                   "User-Agent": "web-app-foundation-version",
                                   "Cache-Control": "no-cache"})
    transport = build_opener(ProxyHandler({}), GitHubPublicRedirect())
    opener = lambda outbound: transport.open(outbound, timeout=5)
    pending = (open_github(request, opener, consumer="upgrade") if url.startswith(API + "/")
               else opener(github_request_route(request)))
    with pending as response:
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("Oversized release metadata")
        return json.loads(raw)


def _forge_aware():
    from app import release_acceptance
    return release_acceptance.forge_provider() == "gitea"


def _forge_branch_main():
    from app import release_acceptance
    row = release_acceptance.github("/repos/" + REPOSITORY + "/branches/main", consumer="upgrade")
    commit = row["commit"]
    sha = commit.get("sha") or commit.get("id")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Invalid main commit")
    return sha


def _forge_release_notes(sha):
    from app import release_acceptance
    row = release_acceptance.github(
        "/repos/" + REPOSITORY + "/contents/app/release_notes.json?ref=" + sha,
        consumer="upgrade")
    content = row["content"]
    return json.loads(base64.b64decode(content))


def fetch_latest():
    if _forge_aware():
        sha = _forge_branch_main()
        version = _forge_release_notes(sha)[0]["version"]
    else:
        sha = get_json(f"{API}/branches/main")["commit"]["sha"]
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("Invalid main commit")
        content = get_json(f"{API}/contents/app/release_notes.json?ref={sha}")["content"]
        version = json.loads(base64.b64decode(content))[0]["version"]
    result = version_info(version, sha)
    if result is None:
        raise ValueError("Invalid official version")
    return result


def _read_limited_json(url):
    """Read one small JSON document with no credentials and no redirects."""
    from app.release_acceptance import NoRedirect
    request = Request(url, headers={"Accept": "application/json",
                                   "User-Agent": "web-app-foundation-version",
                                   "Cache-Control": "no-cache"})
    transport = build_opener(ProxyHandler({}), NoRedirect())
    with transport.open(request, timeout=5) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("Oversized release metadata")
    return json.loads(raw)


def _forge_git_notes(sha):
    """Release notes for a commit already named by git, not by the REST client.

    The REST client is the channel that just failed. Reusing it cannot record
    git_raw, and it must not receive a token on this fallback.
    """
    from app import release_acceptance
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Invalid main commit")
    root = release_acceptance.forge_base().rstrip("/")
    if root.endswith("/api/v1"):
        root = root[:-len("/api/v1")]
    if not release_acceptance._loopback_forge(root):
        raise ValueError("Invalid forge root")
    return _read_limited_json(root + "/" + REPOSITORY + "/raw/commit/" + sha + "/app/release_notes.json")


def fetch_latest_via_git():
    # Independent of the unauthenticated REST rate limit. Never pull the
    # application checkout, use private credentials, or accept preview.
    git_url = GIT_URL
    if _forge_aware():
        from app import release_acceptance
        root = release_acceptance.forge_base()
        root = root[:-len("/api/v1")] if root.endswith("/api/v1") else root
        git_url = root.rstrip("/") + "/" + REPOSITORY + ".git"
    started = time.perf_counter()
    api_performance.increment("git_subprocesses")
    try:
        result = subprocess.run(
            ["git", "-c", "credential.helper=", "ls-remote", "--refs", git_url, "refs/heads/main"],
            cwd=ROOT, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True, text=True, timeout=6, check=True,
        )
    finally:
        api_performance.record("git_ms", (time.perf_counter() - started) * 1000)
    fields = result.stdout.strip().split()
    if len(fields) != 2 or fields[1] != "refs/heads/main" or not re.fullmatch(r"[0-9a-f]{40}", fields[0]):
        raise ValueError("Invalid Git main reference")
    sha = fields[0]
    if _forge_aware():
        notes = _forge_git_notes(sha)
    else:
        notes = get_json(f"{RAW}/{sha}/app/release_notes.json")
    version = version_info(notes[0]["version"], sha)
    if version is None:
        raise ValueError("Invalid official version")
    return version


def failure_code(exc):
    # Only allowlisted diagnostics reach the browser; no raw URL, token,
    # subprocess output, or proxy configuration.
    from app.release_acceptance import AcceptanceError
    if isinstance(exc, AcceptanceError):
        return "http_error"
    if isinstance(exc, HTTPError):
        if exc.code in (403, 429):
            return "api_access_or_rate_limit"
        return "http_error"
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return "timeout"
    if isinstance(exc, URLError):
        return "network_error"
    if isinstance(exc, subprocess.SubprocessError):
        return "git_error"
    if isinstance(exc, OSError):
        return "network_error"
    return "invalid_response"


FAILURES = (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError)


def probe_errors():
    """Include the forge client's sanitized failure in the version-probe set.

    AcceptanceError is not an OSError. Without it, a Gitea token or HTTP
    failure skips the Git fallback and aborts the task sync.
    """
    from app.release_acceptance import AcceptanceError
    return FAILURES + (AcceptanceError,)


def latest_status(force=False):
    global _cache_loaded
    with _lock:
        if not _cache_loaded:
            saved = _saved_status()
            if saved:
                _cache.update(saved)
                if saved.get("checked_at") and not saved.get("stale"):
                    _cache["expires"] = time.monotonic() + 300
            _cache_loaded = True
        now = time.monotonic()
        last = _cache.get("last_attempt")
        # Manual refresh bypasses five-minute cache, with a short anti-stampede limit.
        if now >= _cache["expires"] or (force and (last is None or now - last >= 10)):
            _cache.update(last_attempt=now, attempted_at=datetime.now(timezone.utc).isoformat())
            try:
                latest = fetch_latest()
                source = "gitea_api" if _forge_aware() else "github_api"
            except probe_errors() as primary:
                try:
                    latest = fetch_latest_via_git()
                    source = "git_raw"
                except probe_errors() as secondary:
                    _cache.update(stale=True, expires=time.monotonic() + 30,
                                  error=failure_code(primary) + "/" + failure_code(secondary))
                    latest = None
            if latest is not None and source in LEGAL_SOURCES:
                _cache.update(latest=latest, checked_at=datetime.now(timezone.utc).isoformat(),
                              source=source, error=None, stale=False, expires=time.monotonic() + 300)
            elif latest is not None:
                _cache.update(stale=True, error="invalid_response")
                latest = None
            _cache["attempted_at"] = datetime.now(timezone.utc).isoformat()
            _persist_status()
        return {k: _cache.get(k) for k in ("latest", "checked_at", "stale", "attempted_at", "source", "error")}


def snapshot():
    """Return persisted version status for the worker that publishes the API snapshot.

    A stale or unsourced record is refreshed through the existing query. A
    successful check is stored only together with git_raw, gitea_api, or github_api.
    """
    root_role = os.getenv("APP_BASE_PREVIEW") == "1"
    current = registered_version()
    if root_role:
        try:
            version = json.loads((ROOT / "app/release_notes.json").read_text(encoding="utf-8"))[0]["version"]
            current = version_info(version, os.getenv("APP_RUNNING_SHA", ""))
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            current = None
    if current is not None or root_role:
        remote = _saved_status()
        if (remote is None or remote.get("source") not in LEGAL_SOURCES or remote.get("stale")):
            try:
                refresh_if_due()
            except probe_errors():
                pass
            remote = _saved_status()
        if remote is None or remote.get("source") not in LEGAL_SOURCES:
            remote = {"latest": None if remote is None else remote.get("latest"),
                      "checked_at": None, "stale": True, "source": None,
                      "attempted_at": None if remote is None else remote.get("attempted_at"),
                      "error": None if remote is None else remote.get("error")}
    else:
        remote = {"latest": None, "checked_at": None, "stale": True, "source": None}
    latest = remote["latest"]
    status = ("unregistered" if current is None else "unknown" if remote["stale"] or latest is None
              else "current" if current == latest else "different")
    scheduler = None if root_role else upgrade_status.snapshot(ROOT)
    return {"repository": REPOSITORY, "role": "foundation" if root_role else "application",
            "current": current, **remote, "status": status,
            "scheduler": scheduler,
            "auto_upgrade_enabled": bool(scheduler and scheduler["mode"] == "create" and not scheduler["stale"])}
