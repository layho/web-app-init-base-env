"""Local trusted-repository PR test worker. No GitHub Actions or automatic merge."""
import argparse
import base64
from contextlib import closing, contextmanager
import fcntl
from functools import lru_cache
from getpass import getpass
import http.client
import io
import importlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import sqlite3
import subprocess
import stat
import sys
import types
import tarfile
import time
import threading
from tempfile import NamedTemporaryFile, TemporaryDirectory, TemporaryFile
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler
from urllib.parse import urlsplit
import uuid


def _sibling(name):
    """Load a checkout helper, or the copy stored in this installed module.

    The runtime installer ships only runner.py, merge_preview.py, and
    preview_journal.py. The dispatcher stub's directory has no fourth module.
    """
    try:
        return __import__(name)
    except ImportError:
        folder = str(Path(__file__).resolve().parent)
        if folder not in sys.path:
            sys.path.append(folder)
        try:
            return __import__(name)
        except ImportError:
            return _embedded_helper(name)


def _embedded_helper(name):
    loaded = sys.modules.get(name)
    if isinstance(loaded, types.ModuleType):
        return loaded
    source = _EMBEDDED_HELPERS.get(name)
    if source is None:
        raise ImportError(name)
    module = types.ModuleType(name)
    exec(compile(source, name + ".py", "exec"), module.__dict__)
    sys.modules[name] = module
    return module


_EMBEDDED_HELPERS = {
    "merge_refresh": '"""Exact base+head merge when GitHub\'s pull merge ref is stale.\n\nGitHub keeps merge_commit_sha pointed at the old preview after that branch\nmoves. Callers rebuild one commit from the live base and the PR head. The\nresult is never an ancestor of preview: a conflict or a missing object returns\nNone, and the caller retests only this exact pair. The cache key is the pair,\nand it expires by time even when the head is unchanged.\n"""\nimport os\nimport subprocess\nimport time\n\nNAME = "MacCI"\nEMAIL = "macci@localhost"\nTTL = 60\n_CACHE = {}\n\n\ndef _valid(value):\n    return isinstance(value, str) and len(value) == 40 and value.islower() and all(c in "0123456789abcdef" for c in value)\n\n\ndef deterministic_merge(folder, base, head):\n    """Return the merge commit SHA, or None when the pair does not merge cleanly."""\n    if not _valid(base) or not _valid(head) or base == head:\n        return None\n    try:\n        tree = subprocess.check_output(\n            ["git", "-C", str(folder), "merge-tree", "--write-tree", base, head],\n            text=True, stderr=subprocess.DEVNULL, timeout=60).strip()\n    except (OSError, subprocess.SubprocessError):\n        return None\n    if not _valid(tree):\n        return None\n    try:\n        when = subprocess.check_output(\n            ["git", "-C", str(folder), "log", "-1", "--format=%ct", base],\n            text=True, stderr=subprocess.DEVNULL, timeout=30).strip()\n    except (OSError, subprocess.SubprocessError):\n        return None\n    if not when.isdigit():\n        return None\n    env = dict(os.environ)\n    env.update(GIT_AUTHOR_NAME=NAME, GIT_AUTHOR_EMAIL=EMAIL, GIT_AUTHOR_DATE=when,\n               GIT_COMMITTER_NAME=NAME, GIT_COMMITTER_EMAIL=EMAIL, GIT_COMMITTER_DATE=when)\n    try:\n        sha = subprocess.check_output(\n            ["git", "-C", str(folder), "commit-tree", tree, "-p", base, "-p", head,\n             "-m", f"Merge {head} into {base}"],\n            text=True, env=env, stderr=subprocess.DEVNULL, timeout=30).strip()\n        parents = subprocess.check_output(\n            ["git", "-C", str(folder), "rev-parse", sha + "^1", sha + "^2"],\n            text=True, stderr=subprocess.DEVNULL, timeout=30).split()\n    except (OSError, subprocess.SubprocessError):\n        return None\n    if not _valid(sha) or parents != [base, head] or sha in {base, head}:\n        return None\n    return sha\n\n\ndef cached_merge(repo, base, head, build):\n    """Reuse one pair only inside TTL. A new base or head is a cache miss."""\n    key = (repo, base, head)\n    now = time.monotonic()\n    row = _CACHE.get(key)\n    if row is not None and 0 <= now - row[0] < TTL:\n        return row[1]\n    value = build()\n    _CACHE[key] = (now, value)\n    if len(_CACHE) > 24:\n        oldest = min(_CACHE, key=lambda item: _CACHE[item][0])\n        del _CACHE[oldest]\n    return value\n\n\ndef clear_cache():\n    _CACHE.clear()\n',
    "github_read_cache": '"""Short-lived GitHub GET cache for MacCI.\n\nEntries expire by time even when the URL still names the same commit. After\nthe TTL, the caller revalidates with ETag. Status and check-run URLs are not\nserved from the TTL: a receipt can appear without the commit changing.\n"""\nimport hashlib\nimport json\nimport os\nimport re\nimport sqlite3\nimport stat\nimport time\nfrom pathlib import Path\n\nTTL = 30\nMAX_ROWS = 64\nMAX_BODY = 1024 * 1024\nETAG = re.compile(r\'(?:W/)?"[^"\\r\\n]{1,255}"\')\n\n\ndef _key(url, token):\n    return hashlib.sha256((url + "\\n" + token).encode()).hexdigest()\n\n\ndef _usable(root):\n    try:\n        info = Path(root).lstat()\n    except OSError:\n        return False\n    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077\n\n\nclass GitHubGetCache:\n    def __init__(self, root):\n        self.root = Path(root)\n        self.path = self.root / "github-get-cache.sqlite3"\n\n    def _connect(self):\n        if not _usable(self.root):\n            return None\n        db = sqlite3.connect(self.path, timeout=2)\n        os.chmod(self.path, 0o600)\n        db.execute("""CREATE TABLE IF NOT EXISTS gets (\n                   key TEXT PRIMARY KEY, etag TEXT, checked INTEGER NOT NULL, body BLOB NOT NULL)""")\n        return db\n\n    def lookup(self, url, token):\n        db = self._connect()\n        if db is None:\n            return None\n        try:\n            row = db.execute("SELECT etag,checked,body FROM gets WHERE key=?", (_key(url, token),)).fetchone()\n        finally:\n            db.close()\n        if row is None:\n            return None\n        etag, checked, body = row\n        fresh = isinstance(checked, int) and 0 <= int(time.time()) - checked < TTL\n        try:\n            payload = json.loads(body)\n        except (UnicodeError, ValueError):\n            return None\n        return {"etag": etag, "fresh": fresh, "payload": payload}\n\n    def store(self, url, token, body, etag):\n        if not isinstance(body, (bytes, bytearray)) or len(body) > MAX_BODY:\n            return\n        if etag is not None and not ETAG.fullmatch(etag):\n            etag = None\n        try:\n            payload = json.loads(body)\n        except (UnicodeError, ValueError):\n            return\n        db = self._connect()\n        if db is None:\n            return\n        try:\n            db.execute("INSERT OR REPLACE INTO gets VALUES (?,?,?,?)",\n                       (_key(url, token), etag, int(time.time()), body))\n            db.execute("DELETE FROM gets WHERE key IN (SELECT key FROM gets ORDER BY checked DESC LIMIT -1 OFFSET ?)",\n                       (MAX_ROWS,))\n            db.commit()\n        finally:\n            db.close()\n        return payload\n\n    def touch(self, url, token):\n        db = self._connect()\n        if db is None:\n            return\n        try:\n            db.execute("UPDATE gets SET checked=? WHERE key=?", (int(time.time()), _key(url, token)))\n            db.commit()\n        finally:\n            db.close()\n\n\ndef allows_ttl(url):\n    """Receipts change without the commit id changing, so they stay live."""\n    return "/statuses" not in url and "check-runs" not in url\n\n\ndef consume(response, cache, url, token):\n    code = getattr(response, "status", None)\n    if code is None:\n        code = response.getcode()\n    if code == 304:\n        cache.touch(url, token)\n        hit = cache.lookup(url, token)\n        if hit is None:\n            raise RuntimeError("GitHub cache revalidation missed its saved body")\n        return hit["payload"]\n    raw = response.read()\n    payload = json.loads(raw)\n    cache.store(url, token, raw, response.headers.get("ETag"))\n    return payload\n',
}

merge_refresh = _sibling("merge_refresh")
github_read_cache = _sibling("github_read_cache")

ROOT = Path.home() / '.local/share/macmini-pr-tests'
ISOLATED = False
LOCK_HANDOFF_PROTOCOL = 1  # Supported by trusted web-side manual PR runner
CONTEXT = 'macmini/isolated-tests-v1'
PREVIEW_REPO = "layho/web-app-init-base-env"
REPOS = {
    'layho/web-app-init-base-env': {'preview'},
    'layho/macmini-office-app-panel': {'main'},
    'layho/xiongzhan-ti-hunter': {'main'},
}
SHA = re.compile(r'[0-9a-f]{40}\Z')
DOCKERFILE = '''FROM node:22-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv git && rm -rf /var/lib/apt/lists/*
WORKDIR /work
COPY requirements.txt /work/requirements.txt
RUN python3 -m venv /opt/testenv \\
 && /opt/testenv/bin/python -m pip --isolated download --no-cache-dir --only-binary=:all: --dest /opt/macci-wheels -r requirements.txt \\
 && /opt/testenv/bin/python -m pip --isolated install --no-index --find-links /opt/macci-wheels --only-binary=:all: -r requirements.txt
COPY frontend/package.json frontend/package-lock.json /work/frontend/
RUN cd frontend && npm ci --ignore-scripts --no-audit --no-fund
COPY --chown=node:node . /work
RUN chown -R node:node /work
ENV PATH=/opt/testenv/bin:$PATH DATABASE_URL=sqlite:////tmp/macmini-ci.sqlite3 PYTHONDONTWRITEBYTECODE=1 MACCI_TEST_WHEELHOUSE=/opt/macci-wheels
USER node
CMD ["bash", "-c", "python -m pytest -q || exit 41; python -m compileall -q app || exit 42; npm --prefix frontend run build || exit 43"]
'''


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def github_proxy():
    configured = os.getenv("BASE_GITHUB_PROXY", "http://127.0.0.1:7897")
    if not re.fullmatch(r"http://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\]):[0-9]{1,5}", configured):
        raise OSError("invalid MacCI GitHub proxy")
    if not 0 < urlsplit(configured).port <= 65535:
        raise OSError("invalid MacCI GitHub proxy port")
    return configured


def github_git_ssh():
    authority = urlsplit(github_proxy()).netloc
    tunnel = shlex.quote(f"ProxyCommand=/usr/bin/nc -X connect -x {authority} %h %p")
    return "ssh -o BatchMode=yes -o HostName=ssh.github.com -o Port=443 -o " + tunnel


_LOOPBACK_ORIGIN = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})\Z")


def forge_target():
    """Unset keeps GitHub. Gitea is only an explicit IPv4 loopback origin."""
    raw = os.environ.get("MACCI_FORGE_API", "")
    if raw == "":
        return "github", "https://api.github.com"
    match = _LOOPBACK_ORIGIN.fullmatch(raw)
    if match is None or not 1 <= int(match.group(1)) <= 65535:
        raise ValueError("MacCI forge API must be GitHub or an explicit IPv4 loopback origin")
    return "gitea", raw + "/api/v1"


_GITEA_PAGE_CAP = 50


class _GiteaPage(list):
    """A Gitea list plus the server's X-Total-Count. A short page can still be partial."""

    __slots__ = ("total",)

    def __init__(self, items, total):
        super().__init__(items)
        self.total = total


def list_page_size():
    """GitHub pages hold 100. This Gitea caps a page at 50 and will not say so."""
    return _GITEA_PAGE_CAP if forge_target()[0] == "gitea" else 100


def page_complete(batch, seen, requested):
    """A full requested page is not the end when the server reported a larger total."""
    if not isinstance(batch, list):
        raise ValueError("Invalid GitHub list")
    total = getattr(batch, "total", None)
    if isinstance(total, int):
        return seen >= total
    return len(batch) < requested


def order_created(path, rows):
    """Gitea ignores GitHub sort=created. Restore that order after the full read."""
    if forge_target()[0] != "gitea" or not isinstance(path, str) or "?" not in path:
        return rows
    query = {}
    for piece in path.split("?", 1)[1].split("&"):
        key, sep, value = piece.partition("=")
        if sep == "=" and key not in query:
            query[key] = value
    if query.get("sort") != "created" or query.get("direction") not in {"asc", "desc"}:
        return rows
    stamped = []
    for row in rows:
        created = row.get("created_at") if isinstance(row, dict) else None
        if not isinstance(created, str) or created == "":
            raise ValueError("Invalid Gitea list order")
        stamped.append((created, row))
    stamped.sort(key=lambda item: item[0], reverse=query["direction"] == "desc")
    return [row for _, row in stamped]


def _gitea_query(query, pulls):
    kept = []
    direction = None
    created_sort = False
    for piece in query.split("&"):
        if piece == "":
            continue
        key, sep, value = piece.partition("=")
        if sep != "=":
            raise ValueError("invalid Gitea path")
        if key == "per_page":
            key = "limit"
        if key == "limit":
            if not value.isdigit() or int(value) < 1:
                raise ValueError("invalid Gitea path")
            kept.append("limit=" + str(min(int(value), _GITEA_PAGE_CAP)))
            continue
        if key == "direction":
            if value not in {"asc", "desc"}:
                raise ValueError("invalid Gitea path")
            direction = value
            continue
        if key == "sort" and value == "created":
            created_sort = True
            continue
        if key == "base" and pulls:
            # Gitea filters pull lists with base_branch. base is ignored.
            if not re.fullmatch(r"[A-Za-z0-9_./-]{1,200}", value):
                raise ValueError("invalid Gitea path")
            kept.append("base_branch=" + value)
            continue
        kept.append(piece)
    # Pull lists understand sort=oldest. Issue lists do not, so callers also reorder.
    if created_sort and direction == "asc":
        kept.append("sort=oldest")
    return "&".join(kept)


def _gitea_path(path):
    """Keep a same-origin /repos path. A compare ref may contain three dots."""
    if not isinstance(path, str) or "://" in path or not path.startswith("/repos/") or "\\" in path:
        raise ValueError("invalid Gitea path")
    bare, separator, query = path.partition("?")
    parts = bare.split("/")
    if parts[0] != "" or any(part in {"", ".", ".."} for part in parts[1:]):
        raise ValueError("invalid Gitea path")
    if separator:
        query = _gitea_query(query, bare.endswith("/pulls"))
    return bare + separator + query


def gitea_api(token, origin, path, data=None, method=None):
    """Call loopback Gitea with the token header and with proxying disabled.

    A successful merge answers 200 with an empty body. That is None, not an error.
    """
    if origin != forge_target()[1]:
        raise ValueError("invalid Gitea path")
    request = Request(
        origin + _gitea_path(path),
        data=None if data is None else json.dumps(data).encode(),
        method="POST" if method is None and data is not None else (method or "GET"),
        headers={"Authorization": "token " + token, "Accept": "application/json",
                 "Content-Type": "application/json", "User-Agent": "macmini-pr-tests"})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=20) as response:
        encoded = response.read(2_000_001)
        headers = getattr(response, "headers", None)
        total_header = headers.get("X-Total-Count") if headers is not None else None
    if len(encoded) > 2_000_000:
        raise ValueError("Gitea response is too large")
    if not encoded.strip():
        return None
    parsed = json.loads(encoded)
    if isinstance(parsed, list) and isinstance(total_header, str) and total_header.isdigit():
        return _GiteaPage(parsed, int(total_header))
    return parsed


def merge_pull(token, repo, number):
    """Merge one pull through the forge's own merge route."""
    if (not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", repo)
            or any(part in {".", ".."} for part in repo.split("/"))):
        raise ValueError("invalid repository")
    if type(number) is not int or number <= 0:
        raise ValueError("invalid pull")
    kind, origin = forge_target()
    path = f"/repos/{repo}/pulls/{number}/merge"
    if kind == "gitea":
        # Gitea 28.4.0 accepts the JSON field "do", not the Go name.
        return gitea_api(token, origin, path, {"do": "merge"}, "POST")
    request = Request("https://api.github.com" + path, data=json.dumps({"merge_method": "merge"}).encode(),
                      method="PUT", headers={"Authorization": "Bearer " + token,
                                             "Accept": "application/vnd.github+json",
                                             "Content-Type": "application/json",
                                             "User-Agent": "macmini-pr-tests"})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with github_open(request, lambda outbound: opener.open(outbound, timeout=30)) as response:
        return json.load(response)


def api(token, path, data=None):
    kind, origin = forge_target()
    if kind == "gitea":
        return gitea_api(token, origin, path, data)
    url = 'https://api.github.com' + path
    headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
               'Content-Type': 'application/json', 'User-Agent': 'macmini-pr-tests'}
    cache = _read_cache(url) if data is None else None
    if cache is not None:
        hit = cache.lookup(url, token)
        if hit is not None and hit["fresh"] and github_read_cache.allows_ttl(url):
            return hit["payload"]
        if hit is not None and hit["etag"]:
            headers["If-None-Match"] = hit["etag"]
    req = Request(url, data=json.dumps(data).encode() if data is not None else None, headers=headers)
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with github_open(req, lambda outbound: opener.open(outbound, timeout=30)) as response:
        return _finish_get(response, cache, url, token) if cache is not None else json.load(response)


def _read_cache(url):
    if os.getenv("BASE_GITHUB_BUDGET_ENABLED") == "true":
        return None
    try:
        return github_read_cache.GitHubGetCache(ROOT)
    except OSError:
        print("GitHub read cache unavailable; live request continues", flush=True)
        return None


def _finish_get(response, cache, url, token):
    return github_read_cache.consume(response, cache, url, token)


@lru_cache(maxsize=1)
def budget_opener():
    if ISOLATED:
        checkout = str(Path(__file__).resolve().parents[2])
        sys.path.insert(0, checkout)
        try:
            return importlib.import_module("app.github_budget").open_github
        finally:
            sys.path.remove(checkout)
    # The standalone MacCI runtime can only import the optional client from
    # the operator-installed, protected Agent Service generation.
    root = Path("/usr/local/libexec/base-agent")
    release = (root / "current").resolve(strict=True)
    if release.parent != root or not re.fullmatch(r"[0-9a-f]{64}", release.name):
        raise OSError("invalid trusted Agent Service generation")
    for item in (release / "app" / "__init__.py", release / "app" / "github_budget.py",
                 release / "app" / "agent_service_client.py", release / "app", release, *release.parents):
        info = item.lstat()
        if info.st_uid != 0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
            raise OSError("unsafe trusted Agent Service budget module")
    active = sys.modules.get("app")
    if active and str(getattr(active, "__file__", "")) != str(release / "app" / "__init__.py"):
        raise OSError("untrusted Agent Service module is already loaded")
    sys.path.insert(0, str(release))
    try:
        return importlib.import_module("app.github_budget").open_github
    finally:
        sys.path.remove(str(release))


def github_open(outbound, opener):
    outbound.set_proxy(urlsplit(github_proxy()).netloc, "http")
    outbound.add_unredirected_header("Host", urlsplit(outbound.full_url).netloc)
    if os.getenv("BASE_GITHUB_BUDGET_ENABLED") != "true":
        return opener(outbound)
    matched = re.match(r"https://api\.github\.com/repos/([^/]+/[^/?]+)(?:[/\?]|$)", outbound.full_url)
    routes = ManagedReceipts().routes
    if not matched or matched[1] not in routes:
        raise OSError("GitHub budget has no scoped MacCI route")
    route = routes[matched[1]]
    credential = private_receipt_file(Path(route["token_file"]), 128).decode("ascii").strip()
    return budget_opener()(outbound, opener, consumer="macci", critical=True,
                           connection=(route["socket"], credential))


def eligible(repo, pr):
    return (repo in REPOS and pr.get('state') == 'open'
            and pr.get('author_association') in {'OWNER', 'MEMBER', 'COLLABORATOR'}
            and pr.get('base', {}).get('ref') in REPOS[repo]
            and (pr.get('head', {}).get('repo') or {}).get('full_name') == repo
            and all(SHA.fullmatch(str(pr.get(side, {}).get('sha', ''))) for side in ('head', 'base'))
            and type(pr.get('number')) is int and pr['number'] > 0)


def uses_managed_receipt(repo, pr, routes):
    if repo not in routes:
        return False
    if ISOLATED or repo != PREVIEW_REPO:
        return True
    # The foundation project bridge publishes agent/<task>. Owner PRs on
    # ordinary branches retain their existing exact formal/manual test lane.
    branch = (pr.get("head") or {}).get("ref")
    owner = (pr.get("user") or {}).get("login") == "layho" and pr.get("author_association") == "OWNER"
    return not (owner and isinstance(branch, str) and branch and not branch.startswith("agent/"))


def test_requested(pr, *, explicit=False):
    """Draft is a development hold, not a test or merge authorization.

    A targeted local operator request may test a Draft without changing its
    state. A broad --force invocation never overrides a Draft hold.
    Missing/invalid draft metadata is not a ready candidate.
    """
    return pr.get("draft") is False or (pr.get("draft") is True and explicit is True)


def identity(pr):
    return pr['head']['sha'], pr['base']['sha']


def current_candidate(token, repo, pr):
    """Resolve the actual target branch and verify the ordered merge parents.
    PR base.sha can lag the branch; never use it as the test identity.
    """
    if not eligible(repo, pr):
        return None
    head = pr['head']['sha']
    branch = pr['base']['ref']
    base = branch_commit_sha(api(token, f'/repos/{repo}/branches/{branch}'))
    merge = pr.get('merge_commit_sha')
    if not all(SHA.fullmatch(str(x)) for x in (base, merge)):
        return None
    commit = api(token, f'/repos/{repo}/git/commits/{merge}')
    if [p['sha'] for p in commit['parents']] != [base, head]:
        # The recorded merge ref belongs to an older preview. Rebuild this exact
        # pair. None means conflict or a moved tip, never an ancestor success.
        refreshed = refresh_candidate_merge(repo, pr['number'], pr['base']['ref'], base, head, token=token)
        if refreshed is None:
            return None
        return head, base, refreshed
    return head, base, merge


def description(base, merge=None, result='pending'):
    return f'base={base} merge={merge or "unknown"} {result}'


def commit_status_state(row):
    """GitHub returns state. Gitea 28.4.0 returns that same value as status.

    A null state must not hide a present status field.
    """
    if not isinstance(row, dict):
        return None
    state = row.get("state")
    if isinstance(state, str) and state:
        return state
    status = row.get("status")
    if isinstance(status, str) and status:
        return status
    return None


def branch_commit_sha(branch):
    """GitHub branch commits use sha. Gitea 28.4.0 uses id."""
    commit = branch["commit"] if isinstance(branch, dict) else None
    if isinstance(commit, dict):
        if "sha" in commit:
            return commit["sha"]
        if isinstance(commit.get("id"), str):
            return commit["id"]
    raise KeyError("sha")


def completed(statuses, base, merge=None):
    """Never let one temporary merge-ref fetch failure permanently block a PR.

    All other failures remain terminal; exact candidate and base match are
    mandatory. Three recorded fetch failures bound retry work per candidate.
    """
    prefix = f'base={base} merge={merge} ' if merge is not None else f'base={base} '
    matching = [s for s in statuses if s.get('context') == CONTEXT
                and s.get('description', '').startswith(prefix)]
    if not matching:
        return False
    latest = matching[0]
    if commit_status_state(latest) not in {'success', 'failure', 'error'}:
        return False
    detail = latest.get('description', '')
    if detail.endswith(' ref-changed'):
        return False
    if detail.endswith(' fetch-failed') and commit_status_state(latest) == 'failure':
        attempts = sum(commit_status_state(s) == 'failure' and
                       s.get('description', '').endswith(' fetch-failed') for s in matching)
        return attempts >= 3
    return True


def verify_parents(output, head, base):
    fields = output.strip().split()
    if len(fields) != 3 or not SHA.fullmatch(fields[0]) or fields[1:] != [base, head]:
        raise RuntimeError('GitHub merge ref changed, unavailable, or does not match head/base')
    return fields[0]


def coordinator_module():
    """The process running merge_preview.py as a script is __main__, not the imported copy."""
    import sys
    main = sys.modules.get("__main__")
    if main is not None and getattr(main, "_advance_deadline", None) is not None:
        return main
    loaded = sys.modules.get("merge_preview")
    if loaded is not None and getattr(loaded, "_advance_deadline", None) is not None:
        return loaded
    return None


_fetch_groups = []


def _wait_pids(pids, seconds):
    """Wait until these children exit. Return the ones still alive."""
    pending = set(pids)
    deadline = time.monotonic() + seconds
    while pending and time.monotonic() < deadline:
        finished = set()
        for pid in pending:
            try:
                waited, _ = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                finished.add(pid)
                continue
            if waited:
                finished.add(pid)
        pending -= finished
        if pending:
            time.sleep(0.05)
    return pending


def _stop_fetch_sessions(signum, _frame):
    """SIGTERM first so the coordinator can reap its own git sessions."""
    pids = list(_fetch_groups)
    for pid in pids:
        _signal_process_group(pid, signal.SIGTERM)
    for pid in _wait_pids(pids, 5):
        _signal_process_group(pid, signal.SIGKILL)
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
    raise SystemExit(1)


def run(args, log, timeout=300, *, own_session=False, **kwargs):
    print('+', ' '.join(args), file=log, flush=True)
    # Network git owns a session so a timeout can reap index-pack without
    # signaling this process. Docker stays in this group so the worker can reap it.
    # Do not block SIGTERM across Popen. The child inherits that mask and then
    # ignores the timeout signal. Record the pid immediately after spawn.
    coord = coordinator_module() if own_session else None
    tracked = None
    proc = subprocess.Popen(args, stdout=log, stderr=log, start_new_session=own_session, **kwargs)
    if own_session:
        tracked = coord._git_groups if coord is not None else _fetch_groups
        tracked.append(proc.pid)
    try:
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if own_session:
                _signal_process_group(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    _signal_process_group(proc.pid, signal.SIGKILL)
                    proc.wait()
            else:
                proc.kill()
                proc.wait()
            raise
        if proc.returncode != 0:
            raise subprocess.CalledProcessError(proc.returncode, args)
        return subprocess.CompletedProcess(args, 0)
    finally:
        try:
            if own_session and proc.poll() is None:
                _signal_process_group(proc.pid, signal.SIGKILL)
                proc.wait(timeout=2)
        except (OSError, ChildProcessError, subprocess.TimeoutExpired):
            pass
        if tracked is not None:
            try:
                tracked.remove(proc.pid)
            except ValueError:
                pass


def _default_git_timeout():
    from merge_preview import GIT_TIMEOUT_SECONDS
    return GIT_TIMEOUT_SECONDS


def refresh_candidate_merge(repo, number, branch, base, head, *, token=None):
    """One bounded rebuild of the live base and this head. Cached by the pair and TTL."""
    def build():
        try:
            with TemporaryDirectory(prefix='macci-refresh-') as folder:
                gitdir = Path(folder) / 'repo.git'
                with (Path(folder) / 'refresh.log').open('w') as log:
                    run(['git', 'init', '--bare', str(gitdir)], log)
                    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
                    github_fetch(gitdir, repo, [
                        f'refs/heads/{branch}:refs/refresh/base',
                        f'refs/pull/{number}/head:refs/refresh/head',
                    ], log, env, token=token, depth=False)
                tips = subprocess.check_output(
                    ['git', '-C', str(gitdir), 'rev-parse', 'refs/refresh/base', 'refs/refresh/head'],
                    text=True, timeout=30).split()
                if tips != [base, head]:
                    return None
                return merge_refresh.deterministic_merge(gitdir, base, head)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            # A budget refusal is not a merge result. Caching it would hide
            # the deferral as a parent mismatch for the whole TTL.
            if type(exc).__name__ == "GitCallRefused":
                raise
            return None
    return merge_refresh.cached_merge(repo, base, head, build)


def rebuild_exact_merge(gitdir, repo, number, branch, base, head, log, env, *, token=None):
    """Materialize the same commit inside the test repository."""
    github_fetch(gitdir, repo, [
        f'refs/heads/{branch}:refs/refresh/base',
        f'refs/pull/{number}/head:refs/refresh/head',
    ], log, env, token=token, depth=False)
    tips = subprocess.check_output(
        ['git', '-C', str(gitdir), 'rev-parse', 'refs/refresh/base', 'refs/refresh/head'],
        text=True, timeout=30).split()
    if tips != [base, head]:
        raise RuntimeError('Preview or head moved before the exact merge refresh')
    built = merge_refresh.deterministic_merge(gitdir, base, head)
    if built is None:
        raise RuntimeError('Exact merge refresh conflicted; an ancestor is not a candidate')
    return built


def resolve_tested_merge(gitdir, repo, pr, head, base, expected, log, env, *, token=None):
    """Use GitHub's merge ref only when its parents are this exact pair."""
    fetch_merge_ref(gitdir, repo, pr['number'], log, env, token=token)
    parents = subprocess.check_output(
        ['git', '-C', str(gitdir), 'show', '-s', '--format=%H %P', 'FETCH_HEAD'],
        text=True, timeout=30)
    try:
        merge = verify_parents(parents, head, base)
    except RuntimeError:
        merge = None
    if merge == expected:
        return merge
    rebuilt = rebuild_exact_merge(
        gitdir, repo, pr['number'], pr['base']['ref'], base, head, log, env, token=token)
    if rebuilt != expected:
        raise RuntimeError('Candidate SHA changed before testing')
    return rebuilt


def github_fetch(gitdir, repo, refspecs, log, env, *, token=None, depth=True):
    """Retry one exact fetch. depth is only for the single pull-merge ref."""
    remote = f'git@github.com:{repo}.git'
    env = {**env, "GIT_SSH_COMMAND": github_git_ssh(), "NO_PROXY": "", "no_proxy": ""}
    if ISOLATED:
        if not token:
            raise ValueError('Isolated Git fetch requires the scoped GitHub credential')
        auth = base64.b64encode(f'x-access-token:{token}'.encode('ascii')).decode('ascii')
        env = {key: value for key, value in env.items()
               if not key.startswith(('GIT_CONFIG', 'GIT_TRACE')) and key != 'GIT_CURL_VERBOSE'}
        env.update(GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_COUNT='5', GIT_CONFIG_KEY_0='credential.helper', GIT_CONFIG_VALUE_0='',
                   GIT_CONFIG_KEY_1='http.https://github.com/.extraHeader',
                   GIT_CONFIG_VALUE_1='Authorization: Basic ' + auth,
                   GIT_CONFIG_KEY_2='http.followRedirects', GIT_CONFIG_VALUE_2='false',
                   GIT_CONFIG_KEY_3='http.proxy', GIT_CONFIG_VALUE_3=github_proxy(),
                   GIT_CONFIG_KEY_4='http.version', GIT_CONFIG_VALUE_4='HTTP/1.1')
        remote = f"https://github.com/{repo}.git"
    command = ['git', '-C', str(gitdir), 'fetch', '--no-tags']
    if depth:
        command.append('--depth=2')
    command.append(remote)
    command.extend(refspecs)
    coord = coordinator_module()
    timeout = coord.GIT_TIMEOUT_SECONDS if coord is not None else _default_git_timeout()
    for attempt in range(3):
        if coord is not None and not coord._network_budget_fits(1):
            raise coord.GitCallRefused(("fetch",))
        try:
            run(command, log, timeout=timeout, env=env, own_session=True)
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            _release_fetch_lock(gitdir)
            if attempt == 2:
                raise
            # A timeout is a transport failure too; keep the exact ref and
            # the same bounded retry budget. Log only the exception class.
            print('Merge ref fetch unavailable; bounded retry', attempt + 1,
                  type(exc).__name__, file=log, flush=True)
            time.sleep(2 * (attempt + 1))


def _release_fetch_lock(gitdir):
    # A killed fetch can leave either lock. Only a regular file with one link is removed.
    for name in ("shallow.lock", "packed-refs.lock"):
        _unlink_regular_lock(Path(gitdir) / name)


def _unlink_regular_lock(lock):
    try:
        info = lock.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return
    try:
        lock.unlink()
    except FileNotFoundError:
        return


def fetch_merge_ref(gitdir, repo, number, log, env, *, token=None):
    """Retry only the exact GitHub merge ref; never substitute another SHA."""
    github_fetch(gitdir, repo, [f'refs/pull/{number}/merge'], log, env, token=token, depth=True)


def make_context(gitdir, merge, path):
    with path.open('wb') as out:
        subprocess.run(['git', '-C', str(gitdir), 'archive', '--format=tar', merge], stdout=out, check=True, timeout=120)
    with tarfile.open(path, 'a') as archive:
        names = set(archive.getnames())
        required = {'requirements.txt', 'frontend/package.json', 'frontend/package-lock.json'}
        if not required <= names or not any(n.startswith('tests/test_') for n in names):
            raise RuntimeError('Missing locked dependencies or root pytest suite; configure project profile first')
        if {'.macci.Dockerfile', '.dockerignore', '.macci.Dockerfile.dockerignore'} & names:
            raise RuntimeError('Reserved CI build-context file exists; review configuration')
        data = DOCKERFILE.encode()
        member = tarfile.TarInfo('.macci.Dockerfile')
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))


def docker_command():
    # Resolve the configured local engine, then use a fresh CLI config so
    # cached registry credentials and automatic proxy build args are not exposed.
    endpoint = os.getenv('DOCKER_HOST') or subprocess.check_output(
        ['docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'],
        text=True, timeout=30).strip()
    if not endpoint.startswith('unix:///'):
        raise RuntimeError('A local Unix-socket Docker engine is required')
    return endpoint


def test_candidate(repo, pr, log, progress=lambda phase: None, *, token=None):
    head, base = identity(pr)
    job = 'macci-' + uuid.uuid4().hex
    image = job + ':test'
    merge = None
    phase = 'setup'
    docker = None
    docker_env = None
    with TemporaryDirectory(prefix='macci-docker-') as docker_config:
        try:
            Path(docker_config, 'config.json').write_text(json.dumps({'cliPluginsExtraDirs': ['/opt/homebrew/lib/docker/cli-plugins', '/usr/local/lib/docker/cli-plugins', '/Applications/Docker.app/Contents/Resources/cli-plugins']}))
            docker = ['docker', '--config', docker_config, '--host', docker_command()]
            docker_env = {'PATH': os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin'), 'HOME': docker_config}
            with TemporaryDirectory(prefix='macci-') as folder:
                gitdir, context = Path(folder) / 'repo.git', Path(folder) / 'context.tar'
                phase = 'fetch'
                progress(phase)
                run(['git', 'init', '--bare', str(gitdir)], log)
                env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_SSH_COMMAND': 'ssh -o BatchMode=yes'}
                merge = resolve_tested_merge(
                    gitdir, repo, pr, head, base, pr['merge_commit_sha'], log, env, token=token)
                phase = 'context'
                progress(phase)
                make_context(gitdir, merge, context)
                phase = 'dependencies'
                progress(phase)
                with context.open('rb') as source:
                    run(docker + ['build', '--file', '.macci.Dockerfile', '--tag', image, '-'], log, timeout=1800, stdin=source, env=docker_env)
                phase = 'test'
                progress(phase)
                run(docker + ['run', '--name', job, '--network', 'none', '--cap-drop', 'ALL',
                     '--security-opt', 'no-new-privileges', '--pids-limit', '256', '--memory', '3g', '--cpus', '2', image], log, timeout=1200, env=docker_env)
            return 'success', merge, 'passed'
        except (OSError, subprocess.SubprocessError, RuntimeError, tarfile.TarError) as exc:
            print(type(exc).__name__, str(exc), file=log, flush=True)
            state, detail = candidate_failure(phase, exc)
            return state, merge, detail
        finally:
            if docker is not None:
                for cmd in (['rm', '-f', job], ['image', 'rm', image]):
                    try:
                        subprocess.run(docker + cmd, stdout=log, stderr=log, timeout=30, env=docker_env)
                    except (OSError, subprocess.SubprocessError):
                        pass

def candidate_failure(phase, exc):
    """A moving merge ref is not one of the three terminal fetch failures.

    Transport errors stay fetch-failed. A parent or candidate mismatch is
    ref-changed, which the next tick may test again.
    """
    if phase == "fetch" and isinstance(exc, RuntimeError):
        return "error", "ref-changed"
    if phase == "test" and isinstance(exc, subprocess.CalledProcessError):
        phase = {41: "pytest", 42: "compile", 43: "frontend"}.get(exc.returncode, phase)
    return "failure", phase + "-failed"


def github_backoff(exc):
    """Stop a receipt batch on a rate or abuse response. Do not read the body."""
    code = getattr(exc, "code", None)
    if code not in (403, 429):
        return False
    close = getattr(exc, "close", None)
    if close is not None:
        close()
    return True


REPORT_MARKER = "[MACCI_REPORT] "
REPORT_PHASES = {"setup-failed","fetch-failed","context-failed","dependencies-failed",
                 "pytest-failed","compile-failed","frontend-failed","test-failed","ref-changed","passed"}
MAX_REPORT_SIZE = 12000
MAX_OUTBOX_REPORTS = 100
MAX_OUTBOX_BYTES = 1200000
MAX_QUARANTINE_REPORTS = 20
MAX_QUARANTINE_BYTES = 1200000


def failure_summary(raw, phase):
    """Return only bounded, grammar-checked test identifiers / compiler codes.
    Never include arbitrary error messages, environment or raw log lines.
    Candidate-controlled output is diagnostic, not an authorization receipt.
    """
    result = []
    for line in raw.splitlines():
        if len(line) > 512:
            continue
        if phase == "pytest-failed":
            match = re.fullmatch(r"(?:FAILED|ERROR) (tests/[A-Za-z0-9_/]{1,120}\.py)::([A-Za-z_][A-Za-z0-9_]{0,79})(?:::(?:([A-Za-z_][A-Za-z0-9_]{0,79})))?(?:\[[^\r\n]*\])?(?: - .*)?",line)
            if match:
                row = {"file":match[1],"test":match[2]+("::"+match[3] if match[3] else ""),"category":"pytest_failure"}
            else:
                continue
        elif phase == "frontend-failed":
            match = re.fullmatch(r"(?:frontend/)?(src/[A-Za-z0-9_/-]{1,120}\.tsx?)\((\d{1,6}),(\d{1,6})\): error (TS\d{4}):.*",line)
            if match:
                row = {"file":"frontend/"+match[1],"line":int(match[2]),"column":int(match[3]),"category":match[4]}
            else:
                # Node test runner reports a file/line independently of TS errors.
                match = re.fullmatch(r"\s*(?:location:|at)\s*['\"]?(?:file://)?(?:[^\s'\"]*/)?((?:src|tests)/[A-Za-z0-9_./-]{1,160}\.test\.mjs):(\d{1,6}):(\d{1,6})['\"]?\s*", line)
                if not match or ".." in Path(match[1]).parts:
                    continue
                row = {"file":"frontend/"+match[1],"line":int(match[2]),"column":int(match[3]),"category":"node_test_failure"}
        else:
            continue
        if row not in result:
            result.append(row)
        if len(result) >= 12:
            break
    return result


def valid_report(report, path):
    return (isinstance(report,dict) and report.get("repository") in REPOS
            and type(report.get("pr")) is int and report["pr"]>0
            and isinstance(report.get("run_id"),str)
            and re.fullmatch(r"[0-9a-f]{32}",report.get("run_id",""))
            and path.stem==report["run_id"]
            and all(SHA.fullmatch(str(report.get(k,""))) for k in ("head","base","merge"))
            and report.get("phase") in REPORT_PHASES)


def quarantine_legacy_report(folder, path, size):
    """Move an unusable same-user legacy receipt out of the active queue."""
    quarantine=folder/"quarantine"
    quarantine.mkdir(mode=0o700,exist_ok=True)
    info=quarantine.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
        raise ValueError("Unsafe report quarantine")
    if size>MAX_OUTBOX_BYTES:
        path.unlink()
        print("Oversized legacy MacCI report discarded; retained test log is local",flush=True)
        return
    queued=[]
    total=0
    with os.scandir(quarantine) as entries:
        for entry in entries:
            item=entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(item.st_mode) or item.st_uid!=os.getuid() or item.st_mode&0o077:
                raise ValueError("Unsafe quarantined MacCI report")
            queued.append((item.st_mtime_ns,entry.path,item.st_size))
            total+=item.st_size
    queued.sort()
    while queued and (len(queued)>=MAX_QUARANTINE_REPORTS or total+size>MAX_QUARANTINE_BYTES):
        _,old_path,old_size=queued.pop(0)
        os.unlink(old_path)
        total-=old_size
    if total+size>MAX_QUARANTINE_BYTES:
        path.unlink()
        print("Legacy MacCI report exceeded quarantine capacity; discarded",flush=True)
        return
    os.chmod(path,0o600,follow_symlinks=False)
    target=quarantine/("legacy-"+uuid.uuid4().hex+".json")
    os.replace(path,target)
    for directory in (folder,quarantine):
        fd=os.open(directory,os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def outbox_lock():
    """Serialize short local queue operations, never remote API calls."""
    fd = os.open(ROOT / "report-outbox.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Unsafe report outbox lock")
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def save_report(report):
    with outbox_lock():
        return _save_report(report)


def _save_report(report):
    from tempfile import NamedTemporaryFile
    folder = ROOT / "report-outbox"
    folder.mkdir(mode=0o700,exist_ok=True)
    info=folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
        raise ValueError("Unsafe report outbox")
    path=folder/(report["run_id"]+".json")
    payload=json.dumps(report,ensure_ascii=True,separators=(",",":")).encode("utf-8")
    if len(payload)>MAX_REPORT_SIZE:
        raise ValueError("MacCI report exceeds size limit")
    reports=[]
    total=0
    with os.scandir(folder) as entries:
        for entry in entries:
            if not entry.name.endswith(".json"):
                continue
            item=entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(item.st_mode) or item.st_uid!=os.getuid():
                raise ValueError("Unsafe queued MacCI report")
            valid=False
            if item.st_size<=MAX_REPORT_SIZE and not item.st_mode&0o077:
                try:
                    fd=os.open(entry.path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
                    with os.fdopen(fd,"r",encoding="utf-8") as stream:
                        opened=os.fstat(stream.fileno())
                        if (stat.S_ISREG(opened.st_mode) and opened.st_uid==os.getuid()
                                and not opened.st_mode&0o077 and opened.st_size<=MAX_REPORT_SIZE):
                            valid_report_data=json.load(stream)
                            valid=valid_report(valid_report_data,Path(entry.path))
                except (OSError,ValueError,KeyError,TypeError):
                    valid=False
            if not valid:
                quarantine_legacy_report(folder,Path(entry.path),item.st_size)
                continue
            reports.append(entry.name)
            total+=item.st_size
    if path.name in reports:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,"rb") as existing:
            if existing.read(MAX_REPORT_SIZE+1)==payload:
                return path
        raise ValueError("Conflicting MacCI report id")
    if len(reports)>=MAX_OUTBOX_REPORTS or total+len(payload)>MAX_OUTBOX_BYTES:
        raise ValueError("MacCI report outbox capacity reached")
    with NamedTemporaryFile(mode="wb",dir=folder,delete=False) as stream:
        temp=Path(stream.name)
        try:
            os.fchmod(stream.fileno(),0o600)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temp,path)
            dfd=os.open(folder,os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        finally:
            temp.unlink(missing_ok=True)
    return path


def replay_terminal_status(token, report):
    """Deliver an ordinary-lane result only while its exact candidate is current."""
    from datetime import datetime
    repo, head, base, merge = (report[k] for k in ("repository", "head", "base", "merge"))
    state, phase = report["state"], report["phase"]
    if (state, phase) not in {("success", "passed")} and not (
            state in {"failure", "error"} and phase in REPORT_PHASES - {"passed"}):
        raise ValueError("Invalid terminal receipt")
    pr = api(token, f"/repos/{repo}/pulls/{report['pr']}")
    if not eligible(repo, pr) or pr["head"]["sha"] != head:
        return
    branch = pr["base"]["ref"]
    target = branch_commit_sha(api(token, f"/repos/{repo}/branches/{branch}"))
    if target != base:
        return
    current = current_candidate(token, repo, pr)
    if current is None:
        raise ValueError("Exact candidate temporarily unavailable")
    if current != (head, base, merge):
        return
    if pr.get("draft") is not False and report.get("explicit") is not True:
        return
    if phase == "ref-changed":
        return
    statuses = api(token, f"/repos/{repo}/commits/{head}/statuses?per_page=100")
    exact = description(base, merge, phase)
    latest = next((item for item in statuses if item.get("context") == CONTEXT), None)
    if latest:
        stamp = latest.get("created_at")
        if not isinstance(stamp, str):
            raise ValueError("Missing status time")
        observed = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        if observed > report["finished_at"]:
            return
        if latest.get("description") == exact and commit_status_state(latest) == state:
            if not finish_progress(token, repo, head, base, merge, state):
                raise ValueError("Progress receipt still pending")
            return
    status(token, repo, head, base, merge, state, phase)
    if not finish_progress(token, repo, head, base, merge, state):
        raise ValueError("Progress receipt still pending")


def flush_reports(token):
    folder=ROOT/"report-outbox"
    with outbox_lock():
        if not folder.exists():
            return True
        info=folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
            raise ValueError("Unsafe report outbox")
        pending=sorted(folder.glob("*.json"),key=lambda p:(p.lstat().st_mtime_ns,p.name))
    delivered = True
    for path in pending[:20]:
        identity = None
        try:
            with outbox_lock():
                try:
                    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
                except FileNotFoundError:
                    continue
                with os.fdopen(fd,"rb") as stream:
                    info=os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077 or info.st_size>MAX_REPORT_SIZE:
                        raise ValueError("Unsafe report")
                    identity=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns)
                    payload=stream.read(MAX_REPORT_SIZE+1)
                    report=json.loads(payload)
                if not valid_report(report,path):
                    raise ValueError("Invalid report")
            # No queue lock is held across network operations.
            if report.get("terminal_pending") is True:
                replay_terminal_status(token, report)
            public_report = {key: value for key, value in report.items()
                             if key not in {"terminal_pending", "explicit"}}
            endpoint=f"/repos/{report['repository']}/issues/{report['pr']}/comments"
            body=REPORT_MARKER+json.dumps(public_report,sort_keys=True,separators=(",",":"))
            found=report.get("state") == "success"
            seen = 0
            size = list_page_size()
            for page in (range(1,11) if not found else (1,)):
                if found:
                    break
                comments=api(token,endpoint+f"?per_page={size}&page={page}")
                seen += len(comments) if isinstance(comments, list) else 0
                if any(c.get("body")==body and c.get("author_association")=="OWNER" for c in comments):
                    found=True
                    break
                if page_complete(comments, seen, size):
                    break
            else:
                raise ValueError("Report dedup pagination limit")
            if not found:
                api(token,endpoint,{"body":body})
            with outbox_lock():
                try:
                    current=path.lstat()
                except FileNotFoundError:
                    continue
                if (current.st_dev,current.st_ino,current.st_size,current.st_mtime_ns)==identity:
                    path.unlink()
                else:
                    delivered=False
        except (OSError,ValueError,KeyError,TypeError):
            delivered = False
            print("MacCI report delivery pending; will retry",flush=True)
            try:
                with outbox_lock():
                    current=path.lstat()
                    if identity is None or (current.st_dev,current.st_ino,current.st_size,current.st_mtime_ns)==identity:
                        os.utime(path,None,follow_symlinks=False)
            except (OSError,ValueError):
                pass
    with outbox_lock():
        return delivered and not any(folder.glob("*.json"))


PROGRESS_CONTEXT = "macmini/progress-v1"
PROGRESS_PHASES = {"setup","fetch","context","dependencies","test","cleanup"}


class Progress:
    """Independent advisory status. Never replace the authoritative test context."""
    def __init__(self, token, repo, head, base, merge):
        self.token, self.repo, self.head = token, repo, head
        self.base, self.merge = base, merge
        self.phase = "setup"
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.heartbeat, daemon=True)

    def send(self):
        try:
            api(self.token,f"/repos/{self.repo}/statuses/{self.head}",{
                "state":"pending","context":PROGRESS_CONTEXT,
                "description":description(self.base,self.merge,self.phase)})
        except (OSError,ValueError,TypeError):
            print("MacCI advisory progress unavailable",flush=True)

    def update(self, phase):
        if phase in PROGRESS_PHASES:
            self.phase=phase
            self.send()

    def heartbeat(self):
        while not self.stop.wait(30):
            self.send()

    def __enter__(self):
        self.send()
        self.thread.start()
        return self

    def __exit__(self,*args):
        self.stop.set()
        self.thread.join(timeout=35)


def finish_progress(token, repo, head, base, merge, state):
    """Close advisory context only after the authoritative receipt is written."""
    if state not in {"success", "failure", "error"}:
        return False
    try:
        api(token, f"/repos/{repo}/statuses/{head}", {
            "state": state, "context": PROGRESS_CONTEXT,
            "description": description(base, merge, "finished")})
        return True
    except (OSError, ValueError, TypeError):
        print("MacCI advisory terminal delivery pending; retry next tick", flush=True)
        return False


def reconcile_progress(token, repo, head, base, merge, statuses):
    """Repair stranded progress without executing or inventing a test result."""
    receipt = next((s for s in statuses if s.get("context") == CONTEXT), None)
    advisory = next((s for s in statuses if s.get("context") == PROGRESS_CONTEXT), None)
    if not receipt or not advisory:
        return False
    if any((s.get("creator") or {}).get("login") != "layho" for s in (receipt, advisory)):
        return False
    state = commit_status_state(receipt)
    valid_details = {"passed"} if state == "success" else REPORT_PHASES - {"passed", "ref-changed"}
    if state not in {"success", "failure", "error"} or not any(
            receipt.get("description") == description(base, merge, detail) for detail in valid_details):
        return False
    if (commit_status_state(advisory) == "pending" and any(
            advisory.get("description") == description(base, merge, phase) for phase in PROGRESS_PHASES)):
        return finish_progress(token, repo, head, base, merge, state)
    return False


def status(token, repo, head, base, merge, state, detail=None):
    api(token, f'/repos/{repo}/statuses/{head}', {'state': state, 'context': CONTEXT,
        'description': description(base, merge, detail or state)})


@contextmanager
def lock():
    with (ROOT / 'worker.lock').open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@contextmanager
def inherited_lock(fd):
    """Adopt the web handler's already locked worker file without a release gap."""
    if not isinstance(fd, int) or fd < 3:
        raise ValueError('Invalid inherited worker lock')
    info = os.fstat(fd)
    expected = (ROOT / 'worker.lock').lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022
            or (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino)):
        raise ValueError('Unsafe inherited worker lock')
    with os.fdopen(fd, 'a', closefd=True):
        try:
            # `pass_fds` preserves identity, not proof that the parent held flock.
            # Acquire/check the shared open-file description before any work begins.
            # A competing process with a separate description makes this fail closed.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Inherited worker lock is busy') from None
        yield


def shared_token_path():
    """Explicit opt-in: a private, same-user host credential; never use a symlink."""
    root = Path.home() / ".local/share/macmini-github"
    try:
        info = root.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Unsafe shared GitHub credential directory")
    path = root / "github-token"
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    return path


def token_file():
    return shared_token_path() or ROOT / 'github-token'


# Foundation mode uses the production Gitea credential; never a GitHub PAT.
GITEA_TOKEN = Path.home() / ".config/v080-gitea/token"


DEPLOY_CONTEXT = "macmini/deployment-v1"
DEPLOY_TERMINAL = {"update_ok","update_test_build_failed","update_restart_failed",
                   "update_dependencies_failed","update_schema_failed","update_preflight_failed",
                   "install_failed"}
PREVIEW_TARGET_CONFIG = Path("/etc/basepreview/macci-target.json")


def preview_target():
    """Read the administrator-pinned cross-UID Preview target; no home fallback."""
    try:
        parent = PREVIEW_TARGET_CONFIG.parent.resolve(strict=True)
        for directory in (parent, *parent.parents):
            info = directory.stat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError("Unsafe Preview MacCI target directory")
        fd = os.open(parent / PREVIEW_TARGET_CONFIG.name,
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                    or info.st_nlink != 1 or info.st_mode & 0o222 or info.st_size > 4096):
                raise ValueError("Unsafe Preview MacCI target file")
            raw = stream.read(4097)
    except (OSError, ValueError):
        return None
    if len(raw) > 4096:
        return None
    try:
        data = json.loads(raw)
    except (UnicodeError, ValueError):
        return None
    required = {"schema", "repository", "environment", "host_id", "service_uid",
                "reader_uid", "checkout", "evidence_dir", "result_dir"}
    if (not isinstance(data, dict) or set(data) != required
            or type(data["schema"]) is not int or data["schema"] != 1
            or data["repository"] != "layho/web-app-init-base-env"
            or data["environment"] != "preview"
            or not isinstance(data["host_id"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", data["host_id"])
            or type(data["service_uid"]) is not int or data["service_uid"] <= 0
            or type(data["reader_uid"]) is not int or data["reader_uid"] != os.getuid()
            or any(not isinstance(data[field], str) or not data[field].startswith("/")
                   or ".." in Path(data[field]).parts or str(Path(data[field])) != data[field]
                   for field in ("checkout", "evidence_dir", "result_dir"))):
        return None
    try:
        fd = os.open(parent / "host-id", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                    or info.st_mode & 0o222 or not 1 <= info.st_size <= 97
                    or stream.read(98).decode("ascii").strip() != data["host_id"]):
                return None
    except (OSError, ValueError):
        return None
    try:
        evidence = Path(data["evidence_dir"])
        if evidence.resolve(strict=True) != evidence:
            return None
        info = evidence.lstat()
    except OSError:
        return None
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != data["service_uid"]
            or info.st_mode & 0o022):
        return None
    try:
        results = Path(data["result_dir"])
        if results.resolve(strict=True) != results:
            return None
        result_info = results.lstat()
    except OSError:
        return None
    if (not stat.S_ISDIR(result_info.st_mode) or result_info.st_uid != data["reader_uid"]
            or result_info.st_mode & 0o022):
        return None
    return data


def deployment_events(raw):
    """Recover terminal attempts from the existing durable operations journal.
    No raw details, credentials, or log paths are transmitted."""
    attempt = None
    reports = []
    for line in raw.splitlines():
        cols=line.split("\t")
        if len(cols)<3:
            continue
        stamp,code,sha=cols[:3]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z",stamp) or not SHA.fullmatch(sha):
            continue
        if code=="update_started":
            attempt={"started":stamp,"previous":sha,"candidate":None,"rollback":"unknown","failures":[]}
        elif attempt is not None:
            if code=="update_candidate":
                attempt["candidate"]=sha
            elif code=="host_test_case_failed" and sha==attempt["candidate"] and len(cols)==4:
                identity=cols[3]
                if re.fullmatch(r"tests/[A-Za-z0-9_/]{1,120}\.py::[A-Za-z_][A-Za-z0-9_]{0,79}(?:::[A-Za-z_][A-Za-z0-9_]{0,79})?",identity) and identity not in attempt["failures"] and len(attempt["failures"])<12:
                    attempt["failures"].append(identity)
            elif code=="rollback_ok" and sha==attempt["previous"]:
                attempt["rollback"]="ok"
            elif code=="rollback_failed" and sha==attempt["candidate"]:
                attempt["rollback"]="failed"
            elif code in DEPLOY_TERMINAL and sha==attempt["candidate"]:
                reports.append({**attempt,"finished":stamp,"code":code,"detail":cols[3] if len(cols)>3 and cols[3] in {"host_test_failed","frontend_build_failed"} else ""})
                attempt=None
            elif code in {"update_no_change","update_held"}:
                attempt=None
    return reports


def latest_deployment_events(events):
    """Keep the newest terminal event for each candidate in this window.

    Repeated schema-gate retries of one SHA must not each post a status and
    search issues. A later update_ok for that SHA supersedes those failures.
    """
    chosen = {}
    order = []
    for row in events:
        sha = row.get("candidate")
        if not isinstance(sha, str):
            continue
        if sha not in chosen:
            order.append(sha)
        chosen[sha] = row
    return [chosen[sha] for sha in order]


def pending_preview_manual_requests(now=None):
    """Read only service-owned, short-lived requests from the pinned Preview channel."""
    target = preview_target()
    if target is None:
        return {}
    queue = Path(target["evidence_dir"]) / "manual-requests"
    try:
        info = queue.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != target["service_uid"]
                or info.st_mode & 0o022):
            return {}
        entries = sorted(queue.iterdir(), key=lambda path: path.name)
    except OSError:
        return {}
    if sum(bool(re.fullmatch(r"[0-9a-f]{32}\.json", path.name)) for path in entries) > 100:
        return {}
    now = int(time.time()) if now is None else now
    ack_root = ROOT / "manual-request-acks"
    for directory in (ack_root, Path(target["result_dir"])):
        if not macci_private(directory, directory=True):
            continue
        for marker in directory.glob("*.json"):
            if not re.fullmatch(r"[0-9a-f]{32}\.json", marker.name):
                continue
            try:
                if macci_private(marker) and marker.stat().st_mtime < now - 86400:
                    marker.unlink()
            except OSError:
                continue
    requests = {}
    for path in entries:
        if not re.fullmatch(r"[0-9a-f]{32}\.json", path.name):
            continue
        request_id = path.stem
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != target["service_uid"]
                    or info.st_nlink != 1 or info.st_mode & 0o022 or info.st_size > 2048):
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if ((opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
                        or opened.st_uid != target["service_uid"] or opened.st_nlink != 1):
                    continue
                data = json.loads(stream.read(2049))
        except (OSError, ValueError, TypeError):
            continue
        required = {"schema", "request_id", "repository", "environment", "host_id",
                    "pr", "head", "base", "created_at", "expires_at"}
        if (not isinstance(data, dict) or set(data) != required
                or type(data["schema"]) is not int or data["schema"] != 1
                or data["request_id"] != request_id
                or data["repository"] != "layho/web-app-init-base-env"
                or data["environment"] != "preview" or data["host_id"] != target["host_id"]
                or type(data["pr"]) is not int or not 1 <= data["pr"] <= 1000000
                or not SHA.fullmatch(str(data["head"]))
                or not SHA.fullmatch(str(data["base"]))
                or type(data["created_at"]) is not int
                or type(data["expires_at"]) is not int
                or data["expires_at"] <= now or data["created_at"] > now + 30
                or data["expires_at"] <= data["created_at"]
                or data["expires_at"] - data["created_at"] > 900):
            continue
        ack = ack_root / (request_id + ".json")
        marker = read_manual_marker(ack)
        if marker is not None and (marker.get("schema") != 2 or marker.get("state") != "started"):
            continue
        if marker is None and (os.path.lexists(ack)
                or os.path.lexists(Path(target["result_dir"]) / ack.name)):
            continue
        requests.setdefault((data["pr"], data["head"], data["base"]), data)
    return requests


def macci_private(path, *, directory=False):
    try:
        info = path.lstat()
    except OSError:
        return False
    return ((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            and info.st_uid == os.getuid() and not (info.st_mode & 0o077))


def read_manual_marker(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > 2048):
                return None
            value = json.loads(stream.read(2049))
            return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def write_manual_marker(path, marker):
    with NamedTemporaryFile(dir=path.parent, prefix=".manual-", delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(json.dumps(marker, sort_keys=True).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(staged, path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            staged.unlink(missing_ok=True)


def save_manual_marker(request, marker):
    target = preview_target()
    if target is None or not macci_private(ROOT, directory=True):
        return False
    try:
        directory = ROOT / "manual-request-acks"
        directory.mkdir(mode=0o700, exist_ok=True)
        if not macci_private(directory, directory=True):
            return False
        name = request["request_id"] + ".json"
        write_manual_marker(directory / name, marker)
        # The private marker drives recovery. Mirror only the diagnostic state.
        try:
            write_manual_marker(Path(target["result_dir"]) / name, marker)
        except OSError:
            print("Preview manual test marker mirror unavailable", flush=True)
        return True
    except OSError:
        return False


def claim_preview_manual_request(request, candidate, statuses=None):
    """Called under the worker lock. Recover one abandoned exact test at most."""
    path = ROOT / "manual-request-acks" / (request["request_id"] + ".json")
    marker = read_manual_marker(path)
    if marker is None and os.path.lexists(path):
        return False
    _, base, merge = candidate
    prefix = f"base={base} merge={merge} "
    receipts = [row for row in (statuses or ()) if row.get("context") == CONTEXT
                and (row.get("creator") or {}).get("login") == "layho"
                and row.get("description", "").startswith(prefix)
                and type(row.get("id")) is int]
    baseline = max((row["id"] for row in receipts), default=0)
    if marker is not None:
        if (statuses is None or marker.get("schema") != 2 or marker.get("state") != "started"
                or marker.get("request_id") != request["request_id"]
                or marker.get("candidate") != list(candidate)
                or marker.get("created_at") != request["created_at"]
                or type(marker.get("baseline")) is not int
                or marker.get("attempts") not in (1, 2)):
            return False
        latest = max(receipts, key=lambda row: row["id"], default=None)
        if (latest and latest["id"] > marker["baseline"]
                and commit_status_state(latest) in {"success", "failure", "error"}):
            save_manual_marker(request, {**marker, "state": "finished"})
            return False
        if marker["attempts"] == 2:
            save_manual_marker(request, {**marker, "state": "interrupted"})
            return False
        return save_manual_marker(request, {**marker, "attempts": 2})
    return save_manual_marker(request, {
        "schema": 2, "request_id": request["request_id"], "candidate": list(candidate),
        "created_at": request["created_at"], "state": "started",
        "attempts": 1, "baseline": baseline,
    })


def finish_preview_manual_request(request):
    marker = read_manual_marker(ROOT / "manual-request-acks" / (request["request_id"] + ".json"))
    if marker is not None and marker.get("schema") == 2:
        save_manual_marker(request, {**marker, "state": "finished"})


def report_base_deployments(token):
    target = preview_target()
    if target is None:
        print("Administrator-pinned Preview evidence target is unavailable; will retry", flush=True)
        return False
    repo = target["repository"]
    path = Path(target["evidence_dir"]) / "operations.tsv"
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,"rb") as stream:
            info=os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != target["service_uid"]
                    or info.st_nlink != 1 or info.st_mode & 0o022 or info.st_size > 64 * 1024 * 1024):
                raise ValueError("Unsafe deployment journal")
            stream.seek(max(0,info.st_size-1048576))
            raw=stream.read(1048576).decode("utf-8",errors="replace")
    except (OSError,ValueError,KeyError,TypeError):
        print("Deployment journal delivery unavailable; will retry",flush=True)
        return False
    delivered=True
    for row in latest_deployment_events(deployment_events(raw)[-12:]):
        sha=row["candidate"]
        # Status is scoped to the immutable candidate. No merge authority.
        state="success" if row["code"]=="update_ok" else "failure"
        rollback_target=row["previous"] if row["rollback"]=="ok" else "unknown"
        detail=(row["detail"] or row["code"])+" rollback="+rollback_target+" at="+row["finished"]
        try:
            statuses=api(token,f"/repos/{repo}/commits/{sha}/statuses?per_page={list_page_size()}")
            existing=next((s for s in statuses if s.get("context")==DEPLOY_CONTEXT and
                           (s.get("creator") or {}).get("login")=="layho"),None)
            if not existing or (existing.get("description")!=detail and
                str(existing.get("description","")).rsplit(" at=",1)[-1]<=row["finished"]):
                api(token,f"/repos/{repo}/statuses/{sha}",{"state":state,"context":DEPLOY_CONTEXT,"description":detail})
        except (OSError,ValueError,KeyError,TypeError) as exc:
            if github_backoff(exc):
                print("Deployment delivery paused for GitHub backoff; will retry", flush=True)
                return False
            delivered=False
            print("Deployment status delivery pending; will retry",flush=True)
        if state!="failure":
            continue
        try:
            # Stable event identity: a lost acknowledgement cannot create another issue.
            title=f"[BASE-DEPLOY-FAILURE {sha}]"
            found=None
            seen = 0
            size = list_page_size()
            for page in range(1,11):
                issues=api(token,f"/repos/{repo}/issues?state=all&per_page={size}&page={page}")
                seen += len(issues) if isinstance(issues, list) else 0
                found=next((i for i in issues if isinstance(i, dict) and i.get("title")==title and not i.get("pull_request") and (i.get("user") or {}).get("login")=="layho"),None)
                if found or page_complete(issues, seen, size):
                    break
            else:
                raise ValueError("Deployment failure issue pagination exhausted")
            if not found:
                body="[BASE-DEPLOY_FAILURE] "+json.dumps({"schema":1,"candidate_sha":sha,**row},sort_keys=True,separators=(",",":"))
                api(token,f"/repos/{repo}/issues",{"title":title,"body":body})
        except (OSError,ValueError,KeyError,TypeError) as exc:
            if github_backoff(exc):
                print("Deployment delivery paused for GitHub backoff; will retry", flush=True)
                return False
            delivered=False
            print("Deployment failure issue delivery pending; will retry",flush=True)
    return delivered



class DirectReceiptConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=5)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def private_receipt_file(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Unsafe direct receipt file")
        payload = stream.read(limit + 1)
        if len(payload) > limit:
            raise ValueError("Oversize direct receipt file")
        return payload


class ManagedReceipts:
    """Opt-in local terminal state with independently retried destinations."""

    def __init__(self):
        try:
            self.routes = json.loads(private_receipt_file(ROOT / "agent-service.json", 65536))
        except FileNotFoundError:
            self.routes = {}
        if not isinstance(self.routes, dict):
            raise ValueError("Invalid direct receipt routing")
        for repo, route in self.routes.items():
            if (repo not in REPOS or not isinstance(route, dict) or set(route) != {"socket", "token_file"}
                    or not all(isinstance(path, str) and Path(path).is_absolute() for path in route.values())):
                raise ValueError("Invalid direct receipt routing")

    @contextmanager
    def database(self):
        path = ROOT / "agent-service-receipts.sqlite3"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("Unsafe direct receipt database")
        finally:
            os.close(fd)
        with closing(sqlite3.connect(path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("""
                CREATE TABLE IF NOT EXISTS terminal (
                    repository TEXT NOT NULL, pr INTEGER NOT NULL,
                    head TEXT NOT NULL, base TEXT NOT NULL, merge TEXT NOT NULL, tree TEXT NOT NULL,
                    run_id TEXT NOT NULL UNIQUE, local TEXT NOT NULL, verified TEXT,
                    direct INTEGER NOT NULL DEFAULT 0, github INTEGER NOT NULL DEFAULT 0,
                    checked INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (repository, pr, head, base, merge, tree)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS fetch_attempts (
                    repository TEXT NOT NULL, pr INTEGER NOT NULL,
                    head TEXT NOT NULL, base TEXT NOT NULL, merge TEXT NOT NULL, tree TEXT NOT NULL,
                    run_id TEXT PRIMARY KEY, local TEXT NOT NULL, verified TEXT NOT NULL
                )
            """)
            yield db

    def request(self, repo, operation, data):
        route = self.routes[repo]
        token = private_receipt_file(Path(route["token_file"]), 128).decode("ascii").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            raise ValueError("Invalid direct receipt credential")
        with closing(DirectReceiptConnection(route["socket"])) as connection:
            connection.request("POST", "/v1/macci/" + operation,
                               json.dumps(data, ensure_ascii=True),
                               {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            response = connection.getresponse()
            raw = response.read(32769)
            if response.status == 404 and operation == "resolve":
                return None
            if response.status != 200 or len(raw) > 32768:
                raise ValueError("Direct receipt operation is unavailable")
            document = json.loads(raw)
            if not isinstance(document, dict):
                raise ValueError("Invalid direct receipt response")
            return document

    @staticmethod
    def key(data):
        return tuple(data[name] for name in ("repository", "pr", "head", "base", "merge", "tree"))

    def resolve(self, repo, pr, candidate, token):
        head, base, merge = candidate
        tree = api(token, f"/repos/{repo}/git/commits/{merge}").get("tree", {}).get("sha")
        if not isinstance(tree, str) or SHA.fullmatch(tree) is None:
            raise ValueError("Exact merge tree is unavailable")
        data = dict(repository=repo, pr=pr, head=head, base=base, merge=merge, tree=tree)
        with self.database() as db:
            key = self.key(data)
            match = "repository=? AND pr=? AND head=? AND base=? AND merge=? AND tree=?"
            row = db.execute(f"SELECT * FROM terminal WHERE {match}", key).fetchone()
            if row:
                if not (row["direct"] and row["github"] and row["verified"]
                        and json.loads(row["verified"])["phase"] == "fetch-failed"):
                    return None
                attempts = db.execute(f"SELECT COUNT(*) FROM fetch_attempts WHERE {match}", key).fetchone()[0]
                if attempts >= 2:
                    return None
                # Preserve the acknowledged attempt before allowing another exact fetch.
                # The worker lock serializes dispatch, and the receipt sender never archives rows.
                db.execute("INSERT INTO fetch_attempts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (*key, row["run_id"], row["local"], row["verified"]))
                db.execute("DELETE FROM terminal WHERE run_id=?", (row["run_id"],))
        result = self.request(repo, "resolve", data)
        if result is None:
            return None
        expected = {*data, "project", "environment", "task"}
        if (set(result) != expected or any(result[name] != data[name] for name in data)
                or any(not isinstance(result[name], str) or not result[name]
                       for name in ("project", "environment", "task"))):
            raise ValueError("Direct receipt service returned a different candidate")
        return result

    def persist(self, report):
        document = json.dumps(report, ensure_ascii=True, separators=(",", ":"))
        with self.database() as db:
            db.execute("""INSERT INTO terminal (repository, pr, head, base, merge, tree, run_id, local)
                          VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                       (*self.key(report), report["run_id"], document))

    def verify(self, token, report):
        repo, pr = report["repository"], report["pr"]
        latest = api(token, f"/repos/{repo}/pulls/{pr}")
        candidate = report["head"], report["base"], report["merge"]
        if (eligible(repo, latest) and latest.get("draft") is False
                and latest["head"]["sha"] == report["head"]):
            observed = current_candidate(token, repo, latest)
            if observed is None:
                # GitHub may be recalculating the merge ref. Only definitive
                # changes can invalidate the run, so defer delivery.
                branch = latest["base"]["ref"]
                base = branch_commit_sha(api(token, f"/repos/{repo}/branches/{branch}"))
                if base == report["base"]:
                    raise ValueError("GitHub merge identity is temporarily unavailable")
            elif observed == candidate:
                actual = api(token, f"/repos/{repo}/git/commits/{report['merge']}")["tree"]["sha"]
                if actual == report["tree"]:
                    return report
        return {**report, "state": "error", "phase": "ref-changed", "failures": []}

    def mirror(self, token, report):
        repo, head, base, merge = (report[name] for name in ("repository", "head", "base", "merge"))
        state, detail = report["state"], report["phase"]
        if detail != "ref-changed":
            # Recheck at the destination boundary. An old receipt must not
            # supersede a newer candidate's latest GitHub status on this head.
            if self.verify(token, report)["phase"] == "ref-changed":
                return
            statuses = api(token, f"/repos/{repo}/commits/{head}/statuses?per_page=100")
            exact = description(base, merge, detail)
            matching = next((item for item in statuses if item.get("context") == CONTEXT), None)
            if (not matching or (matching.get("creator") or {}).get("login") != "layho"
                    or (commit_status_state(matching), matching.get("description")) != (state, exact)):
                status(token, repo, head, base, merge, state, detail)
            if not finish_progress(token, repo, head, base, merge, state):
                raise ValueError("Advisory terminal receipt is pending")
        if state != "success":
            report_keys = ("repository", "pr", "head", "base", "merge", "run_id",
                           "state", "phase", "started_at", "finished_at", "failures")
            save_report({"schema": 1, **{name: report[name] for name in report_keys}})

    def flush(self, token):
        if not self.routes and not (ROOT / "agent-service-receipts.sqlite3").exists():
            return True
        with self.database() as db:
            pending = db.execute(
                "SELECT * FROM terminal WHERE NOT direct OR NOT github ORDER BY checked, rowid LIMIT 20",
            ).fetchall()
        result = True
        for row in pending:
            with self.database() as db:
                db.execute("UPDATE terminal SET checked=? WHERE run_id=?", (time.time_ns(), row["run_id"]))
            report = json.loads(row["verified"] or row["local"])
            try:
                if row["verified"] is None:
                    report = self.verify(token, report)
                    with self.database() as db:
                        db.execute("UPDATE terminal SET verified=? WHERE run_id=?",
                                   (json.dumps(report), report["run_id"]))
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                result = False
                print("Exact candidate verification pending; local MacCI result retained", flush=True)
                continue
            repo = report["repository"]
            for destination in ("direct", "github"):
                if row[destination]:
                    continue
                try:
                    if destination == "direct":
                        ack = self.request(repo, "results", report)
                        if not ack or type(ack.get("sequence")) is not int or ack["sequence"] < 1:
                            raise ValueError("Direct receipt was not durably acknowledged")
                        update = "UPDATE terminal SET direct=1 WHERE run_id=?"
                    else:
                        self.mirror(token, report)
                        update = "UPDATE terminal SET github=1 WHERE run_id=?"
                    with self.database() as db:
                        db.execute(update, (report["run_id"],))
                except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, http.client.HTTPException):
                    result = False
                    print(f"MacCI {destination} receipt delivery pending; local result retained", flush=True)
        with self.database() as db:
            return result and db.execute(
                "SELECT 1 FROM terminal WHERE NOT direct OR NOT github LIMIT 1",
            ).fetchone() is None


@contextmanager
def receipt_lock():
    # Serialize senders, not tests. Never follow symlinks or accept shared locks.
    fd = os.open(ROOT / "receipt-delivery.lock",
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Unsafe receipt delivery lock")
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def flush_managed_receipts(token):
    return ManagedReceipts().flush(token)


RECEIPT_LOCK_ATTEMPTS = 5
RECEIPT_LOCK_PAUSE = 0.4


def deliver_pending_reports(token, *, test_receipts=True):
    """Return true only when every selected channel has no outstanding failure.

    The receipt sender retries deployment status and deployment-failure issues.
    It does not post MacCI test statuses: Gitea Actions writes
    delivery-ci/exact-candidate. The retired test worker can still pass
    test_receipts=True. Another sender keeps the lock. Wait a bounded number
    of times and say why delivery did not start. An unsafe lock is not retried.
    """
    for attempt in range(RECEIPT_LOCK_ATTEMPTS):
        try:
            with receipt_lock():
                delivered = True
                if ISOLATED:
                    destinations = (flush_managed_receipts, flush_reports) if test_receipts else ()
                elif test_receipts:
                    destinations = (flush_managed_receipts, report_base_deployments, flush_reports)
                else:
                    destinations = (report_base_deployments,)
                for deliver in destinations:
                    try:
                        if deliver(token) is not True:
                            delivered = False
                    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                        delivered = False
                        print('Receipt delivery deferred; retry next tick', flush=True)
                return delivered
        except BlockingIOError:
            if attempt + 1 == RECEIPT_LOCK_ATTEMPTS:
                print(f'Receipt lock still held after {RECEIPT_LOCK_ATTEMPTS} attempts; delivery deferred', flush=True)
                # None: a peer is delivering. This is not an empty queue and not a lost receipt.
                return None
            time.sleep(RECEIPT_LOCK_PAUSE)
        except (OSError, ValueError) as exc:
            print(f'Receipt delivery lock unavailable ({type(exc).__name__}); retry next tick', flush=True)
            return False
    return False


def configure_isolated_route(path, repo):
    global ROOT, REPOS, ISOLATED
    if (not repo or not re.fullmatch(r"[a-z0-9_-]+/[a-z0-9_.-]+", repo)
            or repo in REPOS or path.resolve() != path or path == ROOT):
        raise ValueError("isolated MacCI requires a separate registered repository and root")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("isolated MacCI root must be private")
    routes = json.loads(private_receipt_file(path / "agent-service.json", 65536))
    if not isinstance(routes, dict) or set(routes) != {repo}:
        raise ValueError("isolated MacCI accepts exactly one managed repository")
    ROOT, REPOS, ISOLATED = path, {repo: {"preview"}}, True


def _signal_process_group(pid, sig):
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


def run_process_group(args, timeout, *, check=True, **popen_kwargs):
    """Run args in its own session. A timeout or worker SIGTERM reaps that session.

    Returns the exit code. check=True raises CalledProcessError when that code
    is non-zero. check=False returns the code so the caller can interpret it.
    A timeout still raises TimeoutExpired.
    """
    proc = subprocess.Popen(args, start_new_session=True, **popen_kwargs)
    _fetch_groups.append(proc.pid)
    try:
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _signal_process_group(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _signal_process_group(proc.pid, signal.SIGKILL)
                proc.wait()
            raise
        code = proc.returncode
        if check and code != 0:
            raise subprocess.CalledProcessError(code, args)
        return code
    finally:
        try:
            if proc.poll() is None:
                _signal_process_group(proc.pid, signal.SIGTERM)
                if _wait_pids([proc.pid], 5):
                    _signal_process_group(proc.pid, signal.SIGKILL)
                proc.wait(timeout=2)
        except (OSError, ChildProcessError, subprocess.TimeoutExpired):
            pass
        try:
            _fetch_groups.remove(proc.pid)
        except ValueError:
            pass


def _preflight_bytes(log):
    try:
        log.seek(0)
        return log.read()
    except (OSError, ValueError):
        return b""


def _preflight_note(output):
    text = output.decode("utf-8", errors="replace").strip()
    if text:
        print(text[-400:], flush=True)


def _preflight_defer(log):
    _preflight_note(_preflight_bytes(log))
    print("Preview integration preflight unavailable; defer new candidate", flush=True)
    return False


def advance_preview_before_test():
    """Drain an already-authorized Preview integration before spending another test.

    The coordinator exits non-zero for its normal 'gate blocked' verdicts
    (a waiting candidate is a routine state, not a failed preflight). Only an
    unreadable/absent coordinator or an unrecognized failure defers the test;
    otherwise refusing to test here deadlocks the queue (missing receipt ->
    blocked coordinator -> no dispatch -> missing receipt)."""
    coordinator = Path(__file__).resolve().with_name("merge_preview.py")
    try:
        from merge_preview import COORDINATOR_TIMEOUT_SECONDS
        # A pipe plus wait() can fill and stall the coordinator. check=False
        # returns the exit code; blocked text is read from this file. The
        # session stays on the worker reap list.
        with TemporaryFile(prefix="preview-preflight-", suffix=".log") as log:
            try:
                code = run_process_group(
                    [sys.executable, str(coordinator)],
                    COORDINATOR_TIMEOUT_SECONDS,
                    check=False,
                    stdout=log,
                    stderr=log,
                )
            except (OSError, subprocess.SubprocessError):
                return _preflight_defer(log)
            output = _preflight_bytes(log)
        if code == 0:
            return True
        _preflight_note(output)
        if b"Preview coordinator blocked" in output or b"preview gate" in output:
            return True
        print("Preview integration preflight unavailable; defer new candidate", flush=True)
        return False
    except (OSError, subprocess.SubprocessError):
        print("Preview integration preflight unavailable; defer new candidate", flush=True)
        return False


@contextmanager
def preview_test_guard(enabled):
    """Serialize legacy Preview testing with its existing merge coordinator."""
    if not enabled:
        yield True
        return
    with (ROOT / "preview-merge.lock").open("a") as stream:
        # The scheduled coordinator holds this lock for a few seconds every
        # minute; a single non-blocking attempt phase-locks the worker into
        # deferring forever. Wait a bounded window instead of losing the race.
        deadline = time.monotonic() + 30
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.5)
        yield True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--configure', action='store_true')
    parser.add_argument('--receipts-only', action='store_true', help='Attempt pending receipt delivery without Docker or candidate tests')
    parser.add_argument('--repo')
    parser.add_argument('--isolated-root', type=Path)
    parser.add_argument('--isolated-token-fd', type=int)
    parser.add_argument('--pr', type=int)
    parser.add_argument('--force', action='store_true')
    parser.add_argument('--lock-fd', type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument('--candidate', nargs=3, metavar=('HEAD', 'BASE', 'MERGE'))
    args = parser.parse_args()
    if args.isolated_root is not None:
        if args.configure or args.force or args.lock_fd is not None:
            parser.error("isolated mode requires managed dispatch")
        try:
            configure_isolated_route(args.isolated_root, args.repo)
        except (OSError, ValueError) as error:
            parser.error(str(error))
    if args.isolated_token_fd is not None and (not ISOLATED or args.isolated_token_fd < 3):
        parser.error("credential descriptor requires isolated MacCI")
    if args.repo is not None and args.repo not in REPOS:
        parser.error("repository is not registered for MacCI")
    if args.candidate is not None and (
        not args.repo or args.pr is None or not args.force or args.configure
        or not all(SHA.fullmatch(sha) for sha in args.candidate)
    ):
        parser.error('--candidate requires an explicit forced PR test and exact HEAD BASE MERGE')
    if (args.repo == 'layho/web-app-init-base-env' and args.pr is not None
            and args.lock_fd is None and args.candidate is None):
        parser.error('Preview targeted tests require a verified lock handoff or exact --candidate HEAD BASE MERGE')
    if args.receipts_only and (args.configure or (args.repo and not ISOLATED) or args.pr is not None or args.force or args.lock_fd is not None):
        parser.error('--receipts-only cannot be combined with test or configuration options')
    os.umask(0o077)
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.configure:
        token = getpass('GitHub token (PR read, commit statuses read/write): ').strip()
        if not re.fullmatch(r'[A-Za-z0-9_-]+', token):
            raise SystemExit('Invalid token format')
        api(token, '/repos/layho/web-app-init-base-env/pulls?per_page=1')
        fd = os.open(token_file(), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as out:
            out.write(token + '\n')
        print('Token saved privately. Never pass it to test containers.')
        return 0
    if args.pr is not None and (not args.repo or args.pr <= 0):
        parser.error('--pr requires --repo and a positive PR number')
    if args.lock_fd is not None and (args.configure or args.pr is None or not args.force):
        parser.error('--lock-fd requires an explicit forced PR test')
    if args.isolated_token_fd is not None:
        with os.fdopen(args.isolated_token_fd, "rb") as stream:
            token = stream.read(513).decode("ascii").strip()
    else:
        if not ISOLATED and forge_target()[0] == "gitea":
            path = GITEA_TOKEN
        else:
            path = ROOT / "github-token" if ISOLATED else token_file()
        token = private_receipt_file(path, 512).decode("ascii").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,300}", token):
        raise SystemExit("Invalid credential format")
    previous_term = signal.signal(signal.SIGTERM, _stop_fetch_sessions)
    try:
        return _test_locked(args, token)
    finally:
        signal.signal(signal.SIGTERM, previous_term)


def _test_locked(args, token):
    # Receipt-only invocations never acquire the test worker lock.
    # --receipts-only is the deployment sender. Test status stays with Actions.
    delivered = deliver_pending_reports(token, test_receipts=not args.receipts_only)
    if args.receipts_only:
        # False is an undelivered receipt. None means another sender holds the lock.
        return 1 if delivered is False else 0
    try:
        with (lock() if args.lock_fd is None else inherited_lock(args.lock_fd)):
            try:
                docker_command()
                subprocess.run(['docker', 'info', '--format', '{{.ServerVersion}}'], check=True, timeout=30)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                print('Docker unavailable; tests deferred, receipt delivery attempted', flush=True)
                return 1
            managed = ManagedReceipts()
            manual_requests = pending_preview_manual_requests() if args.pr is None and not ISOLATED else {}
            for repo in ([args.repo] if args.repo else REPOS):
                if args.pr:
                    prs = [api(token, f'/repos/{repo}/pulls/{args.pr}')]
                else:
                    prs = []
                    seen = 0
                    size = list_page_size()
                    query = "/pulls?state=open&sort=created&direction=asc"
                    for page in range(1, 11):
                        batch = api(token, f'/repos/{repo}{query}&per_page={size}&page={page}')
                        prs.extend(batch)
                        seen += len(batch) if isinstance(batch, list) else 0
                        if page_complete(batch, seen, size):
                            break
                    else:
                        raise ValueError("Open pull pagination limit exceeded")
                    prs = order_created(query, prs)
                    if repo == "layho/web-app-init-base-env":
                        numbers = {pr.get("number") for pr in prs}
                        for number in sorted({number for number, _, _ in manual_requests}):
                            if number in numbers:
                                continue
                            try:
                                prs.append(api(token, f'/repos/{repo}/pulls/{number}'))
                            except (OSError, ValueError, KeyError, TypeError):
                                continue
                for pr in prs:
                    if not eligible(repo, pr):
                        continue
                    pr = api(token, f'/repos/{repo}/pulls/{pr["number"]}')
                    explicit = bool(args.repo == repo and args.pr == pr.get("number") and args.force)
                    if not eligible(repo, pr):
                        continue
                    try:
                        candidate = current_candidate(token, repo, pr)
                    except (OSError, ValueError, KeyError, TypeError):
                        print(f'PR #{pr["number"]}: candidate unavailable; retry next tick', flush=True)
                        continue
                    if candidate is None:
                        print(f'PR #{pr["number"]}: waiting for current merge candidate', flush=True)
                        continue
                    if args.candidate is not None and tuple(args.candidate) != candidate:
                        print(f'PR #{pr["number"]}: supplied candidate changed; no test dispatched', flush=True)
                        return 1
                    head, base, expected_merge = candidate
                    managed_test = uses_managed_receipt(repo, pr, managed.routes)
                    foundation = repo == PREVIEW_REPO and not ISOLATED
                    request = manual_requests.get((pr.get("number"), head, base)) if foundation and not managed_test else None
                    request_matches = bool(request and (pr.get("user") or {}).get("login") == "layho"
                                           and request["head"] == head
                                           and request["base"] == base
                                           and request["expires_at"] > int(time.time()))
                    if not test_requested(pr, explicit=explicit or request_matches):
                        continue
                    pr = {**pr, 'base': {**pr['base'], 'sha': base}, 'merge_commit_sha': expected_merge}
                    statuses = api(token, f'/repos/{repo}/commits/{head}/statuses?per_page=100')
                    if completed(statuses, base, expected_merge) and not args.force and not request_matches:
                        reconcile_progress(token, repo, head, base, expected_merge, statuses)
                        continue
                    # Both foundation lanes share the established serialization
                    # with the one trusted Preview coordinator.
                    if foundation and not explicit and not request_matches:
                        if not advance_preview_before_test():
                            break
                    with preview_test_guard(foundation) as acquired:
                        if not acquired:
                            print("Preview integration in progress; defer test", flush=True)
                            break
                        # Recheck the live state and exact candidate immediately before
                        # dispatch. A development hold or moving ref invalidates dispatch.
                        latest = api(token, f'/repos/{repo}/pulls/{pr["number"]}')
                        if (not test_requested(latest, explicit=explicit or request_matches)
                                or current_candidate(token, repo, latest) != candidate
                                or uses_managed_receipt(repo, latest, managed.routes) != managed_test):
                            if foundation:
                                print("Preview candidate changed before dispatch; refresh next tick", flush=True)
                                break
                            continue
                        if request_matches and ((latest.get("user") or {}).get("login") != "layho"
                                                or request["expires_at"] <= int(time.time())
                                                or not claim_preview_manual_request(request, candidate, statuses)):
                            print(f'PR #{pr["number"]}: manual request already claimed or local claim unavailable', flush=True)
                            continue
                        binding = None
                        if managed_test:
                            # Managed candidates come from the project queue. Explicit
                            # Owner Draft requests stay on the ordinary lane.
                            if latest.get("draft") is not False:
                                continue
                            try:
                                binding = managed.resolve(repo, pr["number"], candidate, token)
                            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, http.client.HTTPException):
                                print("Managed MacCI candidate lookup deferred", flush=True)
                                continue
                            if binding is None:
                                continue
                        print(f'Testing {repo} PR #{pr["number"]}: {head} against {base}', flush=True)
                        status(token, repo, head, base, None, 'pending')
                        logfile = ROOT / f'{repo.replace("/", "--")}-{pr["number"]}-{head[:12]}-{base[:12]}.log'
                        run_id=uuid.uuid4().hex
                        started=time.time()
                        with logfile.open('a', encoding='utf-8') as log:
                            offset=log.tell()
                            with Progress(token,repo,head,base,expected_merge) as progress:
                                state, merge, detail = test_candidate(repo, pr, log, progress.update,
                                                                      token=token if ISOLATED else None)
                        # Restrict extraction to this attempt and a bounded tail.
                        try:
                            with logfile.open("rb") as stream:
                                stream.seek(max(offset, logfile.stat().st_size - 262144))
                                diagnostic = failure_summary(stream.read(262144).decode("utf-8", errors="replace"), detail)
                        except OSError:
                            diagnostic = []
                            print("MacCI failure summary unavailable; terminal result retained", flush=True)
                        if binding is not None:
                            if state == "success" and merge != expected_merge:
                                state, detail = "error", "ref-changed"
                            # resolve treats a stored row as finished, so a moving ref is not stored.
                            if detail != "ref-changed":
                                managed.persist({
                                    **binding, "run_id": run_id, "state": state, "phase": detail,
                                    "started_at": int(started), "finished_at": max(int(started), int(time.time())),
                                    "failures": diagnostic,
                                })
                                deliver_pending_reports(token)
                            else:
                                print(f'PR #{pr["number"]}: merge ref moved; retry next tick', flush=True)
                        else:
                            try:
                                latest = api(token, f'/repos/{repo}/pulls/{pr["number"]}')
                                unchanged = (test_requested(latest, explicit=explicit or request_matches) and current_candidate(token, repo, latest) == candidate)
                            except (OSError, ValueError, KeyError, TypeError):
                                unchanged = False
                            if not unchanged or (state == 'success' and merge != expected_merge):
                                state, detail = 'error', 'ref-changed'
                            # Both successful and failed results survive a lost network response.
                            report={"schema":1,"repository":repo,"pr":pr["number"],"head":head,"base":base,"merge":expected_merge,
                                    "run_id":run_id,"state":state,"phase":detail,"started_at":int(started),
                                    "finished_at":int(time.time()),"failures":diagnostic if detail!="ref-changed" else [],
                                    "terminal_pending":True,"explicit":bool(explicit or request_matches)}
                            save_report(report)
                            deliver_pending_reports(token)
                            if request_matches:
                                finish_preview_manual_request(request)
                    if state == "success" and foundation and latest.get("draft") is False:
                        # Run the installed trusted coordinator immediately, not candidate code.
                        coordinator = Path(__file__).resolve().with_name("merge_preview.py")
                        try:
                            from merge_preview import COORDINATOR_TIMEOUT_SECONDS
                            run_process_group([sys.executable, str(coordinator)], COORDINATOR_TIMEOUT_SECONDS)
                        except (OSError, subprocess.SubprocessError):
                            print("Preview integration trigger failed; scheduled coordinator can retry", flush=True)
                    print(f'{state}: {logfile}', flush=True)
                    return 0 if state == 'success' else 1
            print('No eligible untested PRs (development hold, already tested, closed, or outside the trusted project profile)', flush=True)
    except BlockingIOError:
        print('Another test is running; skip this tick', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
