"""Submit exact-SHA owner acceptance requests; the release coordinator publishes main.

The web service intentionally has no Contents-write or PR-merge credential.
"""
from datetime import datetime, timezone
import fcntl
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, Request, build_opener, HTTPRedirectHandler, ProxyHandler

from .github_budget import BudgetDeferred, TrustStoreUnavailable, describe_transport_failure, json_read, trusted_https_context
from . import api_performance
from .application_root import root as application_root

FOUNDATION_REPO = "layho/web-app-init-base-env"
OWNER = FOUNDATION_REPO.split("/", 1)[0]
# Preview web opens acceptance issues as basepreview-web. The publisher comments
# as the repository owner. publish_main already trusts this pair on Gitea.
GITEA_ISSUE_LOGINS = frozenset({OWNER, "basepreview-web"})
CONTEXT = "macmini/isolated-tests-v1"
ACTIONS_CONTEXT = "delivery-ci/exact-candidate"
ACTIONS_DESCRIPTION = re.compile(
    r"run=[0-9]{1,20} job=exact-candidate "
    r"head=([0-9a-f]{40}) base=([0-9a-f]{40}) "
    r"merge=([0-9a-f]{40}) tree=([0-9a-f]{40})\Z")
APP_ROOT = application_root(__file__)
RECEIPTS = APP_ROOT / "logs" / "release-acceptance"
ANCESTRY_CACHE = APP_ROOT / "logs" / "release-acceptance" / "ancestry-cache.json"
ANCESTRY_CACHE_LIMIT = 4096
SHA = re.compile(r"[0-9a-f]{40}\Z")


class AcceptanceError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


FORGE_DEFAULT = "https://api.github.com"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _loopback_forge(value):
    """True only for plain HTTP on a loopback host. Other bases stay rejected."""
    # urlsplit drops tabs and treats an empty ? or # as absent. Reject the
    # raw text so the base we keep is the URL that will be requested.
    if any(ord(ch) < 33 or ord(ch) == 127 or ch in "?#" for ch in value):
        return False
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    path = parsed.path or ""
    if host == "::1":
        expected = f"[::1]:{port}"
    else:
        expected = f"{host}:{port}"
    return (parsed.scheme == "http" and host in _LOOPBACK_HOSTS
            and port is not None and 1 <= port <= 65535
            and parsed.netloc == expected
            and parsed.username is None and parsed.password is None
            and not parsed.query and not parsed.fragment
            and ".." not in path.split("/")
            and (path in ("", "/") or re.fullmatch(r"/[A-Za-z0-9._/-]*", path) is not None))


def forge_base():
    """Release REST base. Only the GitHub default or a loopback Gitea is accepted."""
    value = os.getenv("APP_FORGE_BASE_URL", FORGE_DEFAULT).strip().rstrip("/")
    if value == FORGE_DEFAULT or _loopback_forge(value):
        return value
    raise AcceptanceError("GH-FORGE-CONFIG：forge 基址无效")


def forge_provider():
    explicit = os.getenv("APP_FORGE_PROVIDER", "").strip().lower()
    if explicit in {"github", "gitea"}:
        return explicit
    value = os.getenv("APP_FORGE_BASE_URL", FORGE_DEFAULT).strip().rstrip("/")
    return "gitea" if _loopback_forge(value) else "github"


def _commit_id(commit):
    """Commit identity for both dialects: GitHub uses sha, Gitea uses id."""
    if not isinstance(commit, dict):
        raise ValueError("invalid commit object")
    value = commit.get("sha") or commit.get("id")
    if not isinstance(value, str) or not value:
        raise ValueError("commit identity is missing")
    return value


def _tree_sha(commit):
    """GitHub exposes tree on the commit resource. Gitea nests it under commit."""
    if isinstance(commit, dict):
        nodes = [commit]
        inner = commit.get("commit")
        if isinstance(inner, dict):
            nodes.append(inner)
        for node in nodes:
            tree = node.get("tree")
            if isinstance(tree, dict):
                value = tree.get("sha") or tree.get("id")
            elif isinstance(tree, str):
                value = tree
            else:
                value = None
            if isinstance(value, str) and valid_sha(value):
                return value
    raise AcceptanceError("当前运行代码与测试通过的代码不一致")


def forge_headers(token):
    provider = forge_provider()
    return {"Authorization": ("token " if provider == "gitea" else "Bearer ") + token,
            "Accept": "application/json" if provider == "gitea" else "application/vnd.github+json",
            "Content-Type": "application/json", "User-Agent": "base-release-acceptance"}


def status_state(item):
    """GitHub reports 'state', Gitea reports 'status' for commit statuses."""
    if not isinstance(item, dict):
        return None
    return item.get("state") or item.get("status")


def github_token():
    """Use one configured GitHub credential for release REST and GraphQL.

    APP_GITHUB_TOKEN is the preferred single-token setting. Legacy variable
    names remain supported for existing installations, with PR token taking
    precedence to avoid selecting an old Issues-only credential.
    """
    return (os.getenv("APP_GITHUB_TOKEN", "").strip()
            or os.getenv("APP_GITHUB_PR_TOKEN", "").strip()
            or os.getenv("APP_GITHUB_FEEDBACK_TOKEN", "").strip())


_PREVIEW_HOST = re.compile(
    r"pre-[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\Z")


def _derived_preview_origin(origin):
    """A derived preview station origin. Production hosts and the foundation station stay out."""
    if not isinstance(origin, str) or not origin.startswith("https://"):
        return False
    host = origin[len("https://"):].split("/")[0].split(":")[0]
    return _PREVIEW_HOST.fullmatch(host) is not None and not host.startswith("pre-pre-")


def _derived_preview_station():
    """True only for the installer-marked derived preview process.

    Main sites keep acceptance disabled. APP_BASE_PREVIEW remains the foundation
    station and cannot be reused to open acceptance on a derived checkout.
    """
    if os.getenv("APP_BASE_PREVIEW") == "1" or os.getenv("TRACK_BRANCH") != "preview":
        return False
    port = os.getenv("APP_INIT_PORT", "")
    if not port.isdigit() or not 18000 <= int(port) < 29000:
        return False
    if not _derived_preview_origin(os.getenv("APP_PUBLIC_ORIGIN", "")):
        return False
    return bool(os.getenv("APP_FORGE_TOKEN", "").strip() or github_token())


def enabled():
    foundation = (os.getenv("APP_BASE_PREVIEW") == "1"
                  and os.getenv("APP_PUBLIC_ORIGIN") == "https://base.layho.com"
                  and bool(github_token()))
    return foundation or _derived_preview_station()


def github_http_error(exc):
    """Classify using bounded response metadata; never expose raw GitHub text."""
    headers = exc.headers or {}
    prefix = f"GH-REST-{exc.code}"
    if exc.code in (403, 429):
        if headers.get("X-RateLimit-Remaining") == "0":
            reset = headers.get("X-RateLimit-Reset", "")
            suffix = ""
            if isinstance(reset, str) and re.fullmatch(r"[0-9]{1,10}", reset):
                try:
                    suffix = "；恢复时间 " + datetime.fromtimestamp(int(reset), timezone.utc).isoformat()
                except (ValueError, OSError, OverflowError):
                    pass
            return prefix + "：GitHub API 主额度耗尽" + suffix
        retry = headers.get("Retry-After", "")
        try:
            body = json.loads(exc.read(8192))
            message = body.get("message", "") if isinstance(body, dict) else ""
        except (ValueError, OSError, TypeError):
            message = ""
        secondary = isinstance(message, str) and ("secondary rate limit" in message.lower() or "abuse detection" in message.lower())
        if exc.code == 429 or secondary or retry:
            suffix = "；建议等待 " + retry + " 秒" if isinstance(retry, str) and re.fullmatch(r"[0-9]{1,6}", retry) else ""
            return prefix + "：GitHub 请求限流" + suffix
        return prefix + "：请求被禁止，需核查对应接口权限、仓库访问或组织策略"
    if exc.code == 401:
        return prefix + "：GitHub 身份认证失败，请核查运行服务凭据"
    if exc.code in (500, 502, 503, 504):
        return prefix + "：GitHub 服务暂时异常"
    return prefix + "：GitHub 请求失败"


def _github_request(path, data=None, *, consumer="delivery"):
    token = github_token()
    if not token:
        raise AcceptanceError("GH-TOKEN-MISSING：运行服务未配置 GitHub Token")
    base = forge_base()
    loopback = _loopback_forge(base)
    provider = forge_provider()
    if loopback and provider != "gitea":
        raise AcceptanceError("GH-FORGE-CONFIG：本地 forge 必须声明 gitea")
    if not loopback and (base != FORGE_DEFAULT or provider != "github"):
        raise AcceptanceError("GH-FORGE-CONFIG：forge 基址无效")
    request = Request(base + path,
                      data=json.dumps(data).encode() if data is not None else None,
                      headers=forge_headers(token))
    # Only idempotent GET requests may be replayed. A POST might have
    # succeeded remotely even if the response was lost.
    delays = (0.5, 1.0) if data is None else ()
    handler = None
    if not loopback:
        try:
            handler = HTTPSHandler(context=trusted_https_context())
        except TrustStoreUnavailable as exc:
            raise AcceptanceError(describe_transport_failure(exc)) from None
    for attempt in range(len(delays) + 1):
        try:
            api_performance.increment("forge_requests")
            if loopback:
                # The GitHub route rejects this host and would send the token
                # through the Clash listener. Loopback stays on the machine.
                opener = build_opener(ProxyHandler({}), NoRedirect())
                with opener.open(request, timeout=8) as response:
                    return json.load(response)
            opener = build_opener(ProxyHandler({}), NoRedirect(), handler)
            return json_read(request, lambda outbound: opener.open(outbound, timeout=8),
                             consumer=consumer, critical=consumer == "delivery")
        except BudgetDeferred as exc:
            message = "GH-BUDGET：宿主 GitHub 请求延后"
            if exc.retry_at is not None:
                message += "；恢复时间 " + datetime.fromtimestamp(exc.retry_at, timezone.utc).isoformat()
            raise AcceptanceError(message) from None
        except HTTPError as exc:
            reason = github_http_error(exc)
            retryable = exc.code in (500, 502, 503, 504)
            exc.close()
            if retryable and attempt < len(delays):
                time.sleep(delays[attempt])
                continue
            if retryable and delays:
                reason += "；已尝试 " + str(attempt + 1) + " 次"
            raise AcceptanceError(reason) from None
        except (URLError, OSError, ValueError, HTTPException) as exc:
            reason = describe_transport_failure(exc)
            if attempt < len(delays):
                time.sleep(delays[attempt])
                continue
            if delays:
                reason += "；已尝试 " + str(attempt + 1) + " 次"
            raise AcceptanceError(reason) from None


def github(path, data=None, *, consumer="delivery"):
    started = time.perf_counter()
    try:
        return _github_request(path, data, consumer=consumer)
    finally:
        api_performance.record("forge_ms", (time.perf_counter() - started) * 1000)


def bound_repository():
    """Repository this process may query.

    A verified installation uses its own repository. The foundation name is
    only the fallback when this process is not a derived application. A
    derived checkout that fails verification does not inherit that name.
    """
    tracking = None
    current = None
    try:
        import app.pr_tracking as tracking
        current = tracking.target()
    except (OSError, ValueError, TypeError, KeyError, ImportError):
        tracking = None
        current = None
    if (tracking is not None and isinstance(current, tuple) and len(current) == 2
            and tracking.valid_repository(current[0])):
        return current[0]
    if _derived_install_present(tracking):
        return None
    return FOUNDATION_REPO


def _derived_install_present(tracking):
    if _derived_preview_station():
        return True
    if tracking is None:
        try:
            import app.pr_tracking as tracking
        except (ImportError, OSError):
            return True
    meta = getattr(tracking, "METADATA", None)
    if meta is None:
        return True
    try:
        if meta.is_symlink():
            return True
        return meta.is_file()
    except OSError:
        return True


class _ServingRepository:
    """Browser links read this as text. Equality stays the foundation station.

    Installed checkouts interpolate REPO into page URLs and are not replaced
    by the page overlay. A string conversion follows the verified install.
    Comparisons such as target == (REPO, "preview") keep meaning the foundation.
    """

    def _text(self):
        repo = bound_repository()
        return repo if isinstance(repo, str) else ""

    def __str__(self):
        return self._text()

    def __repr__(self):
        return repr(self._text())

    def __format__(self, spec):
        return format(self._text(), spec)

    def __eq__(self, other):
        return other == FOUNDATION_REPO

    def __hash__(self):
        return hash(FOUNDATION_REPO)

    def __add__(self, other):
        return self._text() + other

    def __radd__(self, other):
        return other + self._text()

    def split(self, *args):
        return self._text().split(*args)

    def lower(self):
        return self._text().lower()


REPO = _ServingRepository()


def api(path, data=None, *, consumer="delivery"):
    repo = bound_repository()
    if not isinstance(repo, str):
        raise AcceptanceError("GH-REPO：当前安装没有已验证的应用仓库")
    return github(f"/repos/{repo}{path}", data, consumer=consumer)


def valid_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def ref(name):
    sha = _commit_id(api(f"/branches/{name}")["commit"])
    if not valid_sha(sha):
        raise AcceptanceError("GitHub 分支 SHA 无效")
    return sha


def _status_login(status):
    creator = status.get("creator") if isinstance(status, dict) else None
    if not isinstance(creator, dict):
        return None
    login = creator.get("login") or creator.get("username") or creator.get("user_name")
    return login if isinstance(login, str) and login else None


def actions_binding(status):
    """Exact head/base/merge/tree written by delivery-ci, or None."""
    if not isinstance(status, dict) or status.get("context") != ACTIONS_CONTEXT:
        return None
    description = status.get("description")
    match = ACTIONS_DESCRIPTION.fullmatch(description) if isinstance(description, str) else None
    return match.groups() if match else None


def _status_time(status):
    raw = status.get("created_at") if isinstance(status, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _latest_actions_status(statuses):
    """Newest exact-candidate row. A higher numeric id beats a later clock.

    Rows without an id keep timestamp order, so an older success still cannot
    hide a newer failure. Display contexts are not this context and are ignored.
    """
    floor = datetime(1970, 1, 1, tzinfo=timezone.utc)

    def rank(item):
        ident = item.get("id")
        return (ident if type(ident) is int else -1, _status_time(item) or floor)

    chosen = None
    for item in statuses:
        if not isinstance(item, dict) or item.get("context") != ACTIONS_CONTEXT:
            continue
        if chosen is None or rank(item) > rank(chosen):
            chosen = item
    return chosen


def test_evidence(candidate):
    commit = api(f"/git/commits/{candidate}")
    parents = [_commit_id(p) for p in commit["parents"]]
    if len(parents) != 2 or not all(valid_sha(p) for p in parents):
        label = "Gitea Actions" if forge_provider() == "gitea" else "MacCI"
        raise AcceptanceError(f"当前版本缺少经过 {label} 验证的合并候选")
    base, head = parents
    statuses = api(f"/commits/{head}/statuses?per_page=100")
    if not isinstance(statuses, list) or any(not isinstance(status, dict) for status in statuses):
        raise AcceptanceError("测试回执原始状态响应无效，请刷新后重试")
    if forge_provider() == "gitea":
        return _actions_evidence(candidate, commit, base, head, statuses)
    return _legacy_evidence(commit, base, head, parents, statuses)


def _legacy_evidence(commit, base, head, parents, statuses):
    latest = next((s for s in statuses if s.get("context") == CONTEXT), None)
    if not latest:
        raise AcceptanceError("当前候选尚无有效 MacCI 成功回执")
    login = _status_login(latest)
    if not login:
        raise AcceptanceError("MacCI 回执缺少创建者身份，请核对原始状态和 MacCI 凭据")
    if login != OWNER:
        raise AcceptanceError("MacCI 回执创建者不可信，请使用可信 MacCI 身份重新测试")
    if status_state(latest) != "success":
        raise AcceptanceError("当前候选尚无有效 MacCI 成功回执")
    description = latest.get("description")
    match = re.fullmatch(r"base=([0-9a-f]{40}) merge=([0-9a-f]{40}) passed", description) if isinstance(description, str) else None
    if not match or match[1] != base:
        raise AcceptanceError("测试回执与候选基线不一致")
    tested = api(f"/git/commits/{match[2]}")
    if [_commit_id(p) for p in tested["parents"]] != parents or _tree_sha(tested) != _tree_sha(commit):
        raise AcceptanceError("当前运行代码与测试通过的代码不一致")
    return {"test_head": head, "test_base": base, "tested_merge": match[2], "tree": _tree_sha(commit)}


def _actions_evidence(candidate, commit, base, head, statuses):
    """Trust a Gitea Actions exact-candidate receipt only when every SHA matches.

    Gitea does not record a creator on the status this workflow posts. A present
    creator must still be the repository owner. A missing creator is not enough
    on its own: head, base, merge and tree have to bind the merge commit.
    """
    latest = _latest_actions_status(statuses)
    if not latest:
        raise AcceptanceError("当前候选尚无有效 Gitea Actions 精确候选成功回执")
    if _status_time(latest) is None:
        raise AcceptanceError("测试回执原始状态响应无效，请刷新后重试")
    login = _status_login(latest)
    if login is not None and login != OWNER:
        raise AcceptanceError("精确候选回执创建者不可信，请使用可信身份重新测试")
    if status_state(latest) != "success":
        raise AcceptanceError("当前候选尚无有效 Gitea Actions 精确候选成功回执")
    binding = actions_binding(latest)
    if binding is None:
        raise AcceptanceError("精确候选回执与候选基线不一致")
    desc_head, desc_base, desc_merge, desc_tree = binding
    if desc_head != head or desc_base != base or desc_merge != candidate:
        raise AcceptanceError("精确候选回执与候选基线不一致")
    tested = api(f"/git/commits/{desc_merge}")
    if [_commit_id(p) for p in tested["parents"]] != [base, head]:
        raise AcceptanceError("当前运行代码与测试通过的代码不一致")
    if _tree_sha(tested) != desc_tree or _tree_sha(commit) != desc_tree:
        raise AcceptanceError("当前运行代码与测试通过的代码不一致")
    return {"test_head": head, "test_base": base, "tested_merge": desc_merge, "tree": desc_tree}


def features(baseline, candidate, *, consumer="delivery"):
    """Aggregate the effective changes between the published Main and the
    accepted candidate, by pull request. Bounded; never blocks acceptance on
    a transient compare failure (reported as unavailable instead).

    Submit keeps the delivery consumer. A read-only page may pass another
    consumer so refreshing the list does not spend the acceptance write budget.
    """
    try:
        comparison = api(f"/compare/{baseline}...{candidate}", consumer=consumer)
    except (AcceptanceError, KeyError, TypeError, OSError):
        return {"features": [], "features_unavailable": True}
    commits = comparison.get("commits") if isinstance(comparison, dict) else None
    if not isinstance(commits, list):
        return {"features": [], "features_unavailable": True}
    index = _gitea_pull_index(consumer)
    known_gitea = set(index.values())
    seen, items = set(), []
    for commit in commits:
        if not isinstance(commit, dict):
            continue
        message = commit.get("commit") or {}
        text = message.get("message") if isinstance(message, dict) else None
        if not isinstance(text, str):
            continue
        lines = text.splitlines()
        title = (lines[0][:160] if lines else "").strip()
        if not title:
            continue
        match = re.search(r"Merge pull request #([0-9]{1,7})\b", title) or re.search(r"\(#([0-9]{1,7})\)", title)
        number = int(match[1]) if match else None
        github_style = re.search(r"Merge pull request #([0-9]{1,7}) from ", title) is not None
        sha = commit.get("sha") or commit.get("id")
        source = None
        if number is None and isinstance(sha, str) and sha in index:
            number = index[sha]
            source = "gitea"
        elif number is None and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha):
            # Coordinator merges name the head sha, not the pull request.
            found = _associated_pull(sha, consumer)
            if found is not None:
                number = found
                source = "gitea" if forge_provider() == "gitea" else "github"
        if source is None and number is None and re.search(r"暂缓|待迁移|历史导入", title):
            source = "legacy_import"
        elif source is None and number is None:
            source = "unlinked"
        elif source is None and (github_style or forge_provider() != "gitea" or number not in known_gitea):
            # "Merge pull request #N from ..." and unknown (#N) titles are GitHub history.
            source = "github"
        elif source is None:
            source = "gitea"
        key = (source, number) if number is not None else title
        if key in seen:
            continue
        seen.add(key)
        item = {"pr": number, "title": title, "source": source}
        url = _feature_url(source, number)
        if url:
            item["url"] = url
        items.append(item)
        if len(items) >= 50:
            break
    return {"features": items}


def _feature_url(source, number):
    if type(number) is not int or number <= 0:
        return None
    repo = bound_repository()
    if not isinstance(repo, str):
        return None
    if source == "github":
        # These numbers are historical GitHub pulls, not the serving repository.
        return f"https://github.com/{FOUNDATION_REPO}/pull/{number}"
    if source != "gitea":
        return None
    base = forge_base().rstrip("/")
    if base == FORGE_DEFAULT:
        root, kind = "https://github.com", "pull"
    elif base.endswith("/api/v1"):
        root, kind = base[:-len("/api/v1")], "pulls"
    else:
        root, kind = base, "pulls"
    return root.rstrip("/") + f"/{repo}/{kind}/{number}"


def _gitea_pull_index(consumer):
    """Map recent Gitea head and merge SHAs to pull numbers. Bounded to two pages."""
    index = {}
    if forge_provider() != "gitea":
        return index
    for state in ("open", "closed"):
        try:
            rows = api(f"/pulls?state={state}&limit=50", consumer=consumer)
        except (AcceptanceError, KeyError, TypeError, OSError):
            continue
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or type(row.get("number")) is not int or row["number"] <= 0:
                continue
            head = row.get("head") if isinstance(row.get("head"), dict) else {}
            for key in (head.get("sha"), row.get("merge_commit_sha")):
                if isinstance(key, str) and re.fullmatch(r"[0-9a-f]{40}", key):
                    index.setdefault(key, row["number"])
    return index


def _associated_pull(sha, consumer):
    try:
        related = api(f"/commits/{sha}/pulls?per_page=1", consumer=consumer)
    except (AcceptanceError, KeyError, TypeError, OSError):
        related = None
    if isinstance(related, list) and related and isinstance(related[0], dict):
        found = related[0].get("number")
        if type(found) is int and found > 0:
            return found
    if forge_provider() != "gitea":
        return None
    try:
        one = api(f"/commits/{sha}/pull", consumer=consumer)
    except (AcceptanceError, KeyError, TypeError, OSError):
        return None
    if isinstance(one, dict) and type(one.get("number")) is int and one["number"] > 0:
        return one["number"]
    return None


def _ancestry_key(ancestor, descendant):
    repo = bound_repository()
    if not isinstance(repo, str):
        repo = ""
    identity = (forge_provider(), forge_base(), repo, ancestor, descendant)
    return "|".join(identity)


def _ancestry_cache_read(key):
    try:
        data = json.loads(ANCESTRY_CACHE.read_text(encoding="utf-8"))
        entries = data.get("entries")
        if data.get("schema") != 1 or not isinstance(entries, dict):
            return None
        value = entries.get(key)
        return value if type(value) is bool else None
    except (OSError, ValueError, TypeError):
        return None


def _ancestry_cache_write(key, value):
    if type(value) is not bool:
        return
    ANCESTRY_CACHE.parent.mkdir(parents=True, exist_ok=True)
    lock_path = ANCESTRY_CACHE.with_suffix(".lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(ANCESTRY_CACHE.read_text(encoding="utf-8"))
            entries = data.get("entries") if data.get("schema") == 1 else {}
            if not isinstance(entries, dict):
                entries = {}
        except (OSError, ValueError, TypeError):
            entries = {}
        entries[key] = value
        if len(entries) > ANCESTRY_CACHE_LIMIT:
            entries = dict(list(entries.items())[-ANCESTRY_CACHE_LIMIT:])
        payload = json.dumps({"schema": 1, "entries": entries}, separators=(",", ":"))
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=ANCESTRY_CACHE.parent,
                                prefix=ANCESTRY_CACHE.name + ".", suffix=".tmp", delete=False) as temp:
            try:
                temp.write(payload)
                temp.flush()
                os.fsync(temp.fileno())
                os.replace(temp.name, ANCESTRY_CACHE)
            finally:
                if os.path.exists(temp.name):
                    os.unlink(temp.name)


def _compare_request(path):
    """Compare on this installation's repository.

    The foundation client always calls the foundation repository. A derived
    app must ask its own forge repository, or a commit that exists only there
    stays an unknown ancestor.
    """
    repo = None
    try:
        import app.pr_tracking as pr_tracking
        current = pr_tracking.target()
        if isinstance(current, tuple) and current and pr_tracking.valid_repository(current[0]):
            repo = current[0]
    except (OSError, ValueError, TypeError, KeyError):
        repo = None
    if isinstance(repo, str) and repo != FOUNDATION_REPO:
        return github(f"/repos/{repo}{path}")
    return api(path)


def _gitea_compare_contains(ancestor, descendant):
    """Resolve Gitea's directional compare response, which omits status.

    Query commits reachable from the proposed ancestor but absent from the
    descendant. Zero proves containment. A nonzero count disproves it both
    for diverged histories and when the ancestor is ahead. The opposite
    direction can enumerate the entire release history for a closed PR.
    Malformed or unavailable responses remain unknown.
    """
    reverse = _compare_request(f"/compare/{descendant}...{ancestor}")
    reverse_status = reverse.get("status") if isinstance(reverse, dict) else None
    if reverse_status in {"ahead", "diverged"}:
        return False
    if reverse_status in {"behind", "identical"}:
        return True
    if not isinstance(reverse, dict) or type(reverse.get("total_commits")) is not int or reverse["total_commits"] < 0:
        return None
    return reverse["total_commits"] == 0


def contains(ancestor, descendant):
    if ancestor == descendant:
        return True
    if not valid_sha(ancestor) or not valid_sha(descendant):
        raise AcceptanceError("GH-ANCESTRY：无法确认提交祖先关系")
    key = _ancestry_key(ancestor, descendant)
    cached = _ancestry_cache_read(key)
    if cached is not None:
        return cached
    if forge_provider() == "gitea":
        # Gitea compare has no merge-base status. Exit 1 is the only negative
        # answer; a missing object or a timeout must not look like "not published".
        started = time.perf_counter()
        api_performance.increment("git_subprocesses")
        try:
            result = subprocess.run(
                ["git", "-C", str(APP_ROOT), "merge-base", "--is-ancestor",
                 ancestor, descendant], capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            result = None
        finally:
            api_performance.record("git_ms", (time.perf_counter() - started) * 1000)
        if result is not None and result.returncode == 1:
            _ancestry_cache_write(key, False)
            return False
        if result is not None and result.returncode == 0:
            _ancestry_cache_write(key, True)
            return True
        # The local checkout may not contain old Preview/Main objects. Ask the
        # configured Gitea instance for the same exact relation; only a valid
        # determinate response is cacheable.
        relation = _gitea_compare_contains(ancestor, descendant)
        if relation is not None:
            _ancestry_cache_write(key, relation)
            return relation
        raise AcceptanceError("GH-ANCESTRY：无法确认提交祖先关系")
    comparison = api(f"/compare/{ancestor}...{descendant}")
    state = comparison.get("status")
    if state in {"ahead", "identical"}:
        _ancestry_cache_write(key, True)
        return True
    if state in {"behind", "diverged"}:
        _ancestry_cache_write(key, False)
        return False
    raise AcceptanceError("GH-ANCESTRY：无法确认提交祖先关系")


SUPERSEDED_MARKER = "[BASE_SUPERSEDED] "


def superseded(issue_number):
    """True when the publisher closed this acceptance as baseline-changed.

    Only an owner comment carrying the exact marker counts; a silent close or
    a foreign comment never re-opens acceptance.
    """
    if type(issue_number) is not int or issue_number <= 0:
        return False
    try:
        current = api(f"/issues/{issue_number}")
        if current.get("state") != "closed":
            return False
        comments = api(f"/issues/{issue_number}/comments")
        return any(_trusted_comment(c)
                   and (c.get("body") or "").startswith(SUPERSEDED_MARKER)
                   for c in comments if isinstance(c, dict))
    except (AcceptanceError, KeyError, TypeError, OSError):
        return False


def receipt_path(sha):
    if not valid_sha(sha):
        raise AcceptanceError("无效候选 SHA")
    return RECEIPTS / (sha + ".json")


def load_receipt(sha):
    try:
        return json.loads(receipt_path(sha).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        raise AcceptanceError("本机验收记录读取失败") from None


def reader_acl_uid():
    """The MacCI target declares the publisher's reader uid; None when absent.

    Reading /private/etc/basepreview/macci-target.json is best-effort and
    bounded; a malformed file simply leaves receipts unshared (fail closed).
    """
    try:
        target = Path("/private/etc/basepreview/macci-target.json")
        data = json.loads(target.read_text(encoding="utf-8"))
        reader = data.get("reader_uid")
        return reader if isinstance(reader, int) and 0 <= reader < 2**32 else None
    except (OSError, ValueError, TypeError):
        return None


def grant_receipt_reader(path, reader_uid):
    """Grant the pinned reader read access to one receipt file (Darwin ACL)."""
    if reader_uid is None or reader_uid == os.getuid():
        return
    if sys.platform != "darwin":
        return
    try:
        import pwd
        name = pwd.getpwuid(reader_uid).pw_name
        subprocess.run(["/bin/chmod", "+a", f"user:{name} allow read", str(path)],
                       capture_output=True, text=True, timeout=10, check=True,
                       stdin=subprocess.DEVNULL)
    except (OSError, KeyError, subprocess.SubprocessError):
        # The publisher then reports a missing receipt honestly; never fake
        # readability and never widen permissions.
        return


def save_receipt(sha, data):
    path = receipt_path(sha)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=RECEIPTS, delete=False) as temp:
        try:
            json.dump(data, temp, ensure_ascii=False)
            temp.close()
            os.replace(temp.name, path)
            grant_receipt_reader(path, reader_acl_uid())
        finally:
            if os.path.exists(temp.name):
                os.unlink(temp.name)


def state(sha):
    if not enabled() or not valid_sha(sha):
        return {"enabled": False, "state": "unavailable"}
    try:
        receipt = load_receipt(sha)
        main = ref("main")
        publication = {"main_sha": main, "is_published": contains(sha, main)}
        if not receipt:
            return {"enabled": True, "state": "not_requested", **publication}
        issue = receipt.get("issue")
        if receipt.get("decision") == "rejected":
            return {"enabled": True, "state": "rejected", "issue": issue,
                    "reason": receipt.get("reason"), "attachments": receipt.get("attachments", []), **publication}
        if publication["is_published"]:
            return {"enabled": True, "state": "published", "issue": issue, **publication}
        if type(issue) is int and issue > 0:
            current = api(f"/issues/{issue}")
            if current.get("state") == "closed":
                # Closing follows the publisher's push. A ref read before the
                # issue lookup can still describe the previous Main tip.
                latest = ref("main")
                if latest != main:
                    publication = {"main_sha": latest, "is_published": contains(sha, latest)}
                    if publication["is_published"]:
                        return {"enabled": True, "state": "published", "issue": issue, **publication}
            if current.get("state") == "closed" and superseded(issue):
                return {"enabled": True, "state": "not_requested", "baseline_carried": True, **publication}
            return {"enabled": True, "state": "blocked" if current.get("state") == "closed" else "queued", "issue": issue, **publication}
        return {"enabled": True, "state": "blocked", **publication}
    except (AcceptanceError, KeyError, TypeError, OSError):
        return {"enabled": True, "state": "unknown"}


def acceptance_readiness(running_sha, version, latest_version, deployments):
    """Read-only UI gate; unknown GitHub state must not enable acceptance."""
    result = {"ready": False, "reason": "正在核对候选版本与发布状态"}
    if not enabled() or not valid_sha(running_sha):
        return {**result, "reason": "当前环境未启用验收或缺少有效运行 SHA"}
    if version != latest_version:
        return {**result, "reason": "运行版本与最新版本记录不一致"}
    if not deployments or deployments[0].get("sha") != running_sha or deployments[0].get("code") not in {"install_ok", "update_ok"}:
        return {**result, "reason": "当前运行提交尚无对应的本机成功部署回执"}
    try:
        candidate = ref("preview")
    except (AcceptanceError, KeyError, TypeError, OSError):
        forge = "Gitea" if forge_provider() == "gitea" else "GitHub"
        return {**result, "reason": f"无法确认 {forge} 最新 preview，验收已锁定，请刷新重试"}
    if candidate != running_sha:
        return {**result, "reason": "preview 已更新，当前页面仍是旧版，请等待自动部署后刷新", "preview_sha": candidate}
    try:
        test_evidence(running_sha)
    except AcceptanceError as exc:
        text = str(exc).strip() or "当前版本的测试回执未通过"
        return {**result, "reason": text, "preview_sha": candidate}
    except (OSError, ValueError, KeyError, TypeError):
        return {**result, "reason": "无法核对当前版本的测试回执，验收已锁定，请刷新重试", "preview_sha": candidate}
    return {"ready": True, "reason": "", "preview_sha": candidate}


def _record_login(record):
    if not isinstance(record, dict):
        return None
    user = record.get("user")
    if not isinstance(user, dict):
        return None
    login = user.get("login")
    return login if isinstance(login, str) and login else None


def _is_pull_request(issue):
    """GitHub omits pull_request on issues. Gitea sends null; a dict is a PR."""
    if not isinstance(issue, dict):
        return True
    if forge_provider() == "gitea":
        return isinstance(issue.get("pull_request"), dict)
    return "pull_request" in issue


def _trusted_issue(issue):
    """GitHub keeps the OWNER association. Gitea trusts the web and owner logins.

    A null association is not a GitHub grant. A missing login is not a Gitea grant.
    """
    if _is_pull_request(issue):
        return False
    if forge_provider() == "gitea":
        return _record_login(issue) in GITEA_ISSUE_LOGINS
    return issue.get("author_association") == "OWNER"


def _trusted_comment(comment):
    """Publisher comments. Gitea has no association, so the owner login is enough."""
    if not isinstance(comment, dict):
        return False
    if forge_provider() == "gitea":
        return _record_login(comment) == OWNER
    return (comment.get("author_association") == "OWNER"
            and _record_login(comment) == OWNER)


def _trusted_evidence_issue(issue):
    """Collected evidence stays owner-authored on GitHub, including the login."""
    if not _trusted_issue(issue):
        return False
    if forge_provider() == "gitea":
        return True
    return _record_login(issue) == OWNER


def find_issue(title, payload):
    # On a lost POST response, reuse the exact trusted issue instead of
    # emitting a second release authorization for the same running candidate.
    for page in range(1, 6):
        items = api(f"/issues?state=all&sort=created&direction=desc&per_page=100&page={page}")
        for issue in items:
            if issue.get("title") == title and _trusted_issue(issue):
                if issue.get("body") != payload:
                    # A publisher-superseded baseline record no longer holds the
                    # candidate; a fresh authorization for the new baseline is
                    # allowed. Any other divergence stays an operator error.
                    if issue.get("state") == "closed" and superseded(issue.get("number")):
                        continue
                    raise AcceptanceError("该候选已有不同发布基线的验收记录，请联系开发人员")
                return issue
        if len(items) < 100:
            break
    return None


def submit(sha, version, deployed):
    if not enabled():
        raise AcceptanceError("仅基座验收站允许发起正式发布")
    if not valid_sha(sha) or sha != os.getenv("APP_RUNNING_SHA") or not deployed:
        raise AcceptanceError("当前版本已变化或本机部署尚未通过，请刷新后验收")
    RECEIPTS.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (RECEIPTS / "request.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = load_receipt(sha)
        if existing:
            current = state(sha)
            # A replay of the owner's already persisted confirmation is
            # idempotent even if the status lookup is temporarily unavailable.
            # The exact-SHA receipt is the durable fact; Forge publication
            # state remains unknown until its normal projection recovers.
            if current.get("state") == "unknown":
                saved = local_submission(sha)
                if saved:
                    return {"enabled": True, "state": "queued", "issue": saved.get("issue"),
                            "authorization_recorded": True}
            # A publisher-superseded baseline record permits one fresh
            # authorization for the same running candidate; everything else
            # keeps the original single-release semantics.
            if not (current.get("state") == "not_requested"
                    and isinstance(existing.get("issue"), int)
                    and superseded(existing["issue"])):
                return current
        if ref("preview") != sha:
            raise AcceptanceError("preview 已有新候选，请检查更新并重新验收")
        main = ref("main")
        if contains(sha, main):
            save_receipt(sha, {"issue": None, "decision": "accepted", "at": datetime.now(timezone.utc).isoformat()})
            return {"enabled": True, "state": "published", "issue": None, "main_sha": main, "is_published": True}
        if not contains(main, sha):
            raise AcceptanceError("main 与候选存在分歧，禁止直接发布")
        evidence = test_evidence(sha)
        # Serialize the user confirmation and bind both release refs to it.
        title = f"[BASE-ACCEPTANCE {sha}]"
        payload = "[BASE_ACCEPTANCE] " + json.dumps(
            {"schema": 1, "candidate_sha": sha, "expected_main_sha": main,
             "version": version, **evidence, **features(main, sha)},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        found = find_issue(title, payload)
        if ref("preview") != sha or ref("main") != main:
            raise AcceptanceError("发布基线发生变化，请刷新并重新验收")
        if not found:
            found = api("/issues", {"title": title, "body": payload})
        issue = found.get("number")
        if type(issue) is not int or issue <= 0:
            raise AcceptanceError("GitHub 未返回有效验收单号")
        # Record when this owner actually confirmed, not when a previously
        # discovered/reused issue was originally created. Snapshot freshness
        # is compared against this durable authorization timestamp.
        save_receipt(sha, {"issue": issue, "decision": "accepted",
                           "at": datetime.now(timezone.utc).isoformat(),
                           "test_head": evidence["test_head"]})
        return {"enabled": True, "state": "queued", "issue": issue}

def reject(sha, version, reason, images):
    from app import feedback_attachments
    if not enabled() or sha != os.getenv("APP_RUNNING_SHA") or not valid_sha(sha) or len(reason)<5:
        raise AcceptanceError("拒绝理由或候选SHA无效")
    RECEIPTS.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (RECEIPTS/"request.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        old=load_receipt(sha)
        if old and old.get("decision") != "rejected":
            raise AcceptanceError("已经提交验收通过，不能并发拒绝")
        if ref("preview") != sha or contains(sha,ref("main")):
            raise AcceptanceError("候选已变化或已经正式发布")
        # Reject cannot coexist with an earlier publication authorization even
        # if an earlier HTTP response or local receipt was lost.
        for page in range(1,6):
            issues=api(f"/issues?state=open&per_page=100&page={page}")
            if any(i.get("title")==f"[BASE-ACCEPTANCE {sha}]" and _trusted_issue(i) for i in issues):
                raise AcceptanceError("当前候选已有正式发布授权，拒绝并发变更")
            if len(issues)<100:
                break
        else:
            raise AcceptanceError("无法完整核对发布授权")
        if old:
            return state(sha)
        title=f"[BASE-REJECTION {sha}]"
        existing=feedback_attachments.listing("rejection",sha)
        attachments=existing or (feedback_attachments.save("rejection",sha,images) if images else [])
        # GitHub gets the reason and authenticated evidence locator, never image bytes.
        public = os.getenv("APP_PUBLIC_ORIGIN", "")
        if not (_derived_preview_station() and _derived_preview_origin(public)):
            public = "https://base.layho.com"
        payload="[BASE_REJECTION] "+json.dumps({"schema":1,"candidate_sha":sha,"version":version,"reason":reason,
                    "attachments":[{"id":x["id"],"url": public+x["url"]} for x in attachments]},ensure_ascii=False,sort_keys=True)
        found=find_issue(title,payload)
        if ref("preview") != sha or contains(sha,ref("main")):
            raise AcceptanceError("候选已变化，拒绝记录未授权任何合并")
        if not found:
            found=api("/issues",{"title":title,"body":payload})
        issue=found.get("number")
        if type(issue) is not int or issue<=0:
            raise AcceptanceError("GitHub 未返回修复任务编号")
        save_receipt(sha,{"decision":"rejected","issue":issue,"reason":reason,"attachments":attachments,"at":found.get("created_at") or datetime.now(timezone.utc).isoformat()})
        return state(sha)

def local_decision(sha, head):
    """Fast local evidence only. Legacy receipts are recovered by the worker."""
    if not enabled() or not valid_sha(sha) or not valid_sha(head):
        return None
    try:
        receipt = load_receipt(sha)
        if not receipt or not isinstance(receipt.get("at"), str):
            return None
        if receipt.get("decision") == "accepted" and receipt.get("test_head") == head:
            return {"decision":"accepted","at":receipt["at"],"issue":receipt.get("issue"),"candidate_sha":sha}
        if receipt.get("decision") == "rejected":
            return {"decision":"rejected","at":receipt["at"],"issue":receipt.get("issue"),"candidate_sha":sha}
    except (AcceptanceError, OSError, ValueError, TypeError):
        pass
    return None


def local_submission(sha):
    """Return the durable owner submission for one exact running SHA.

    This is deliberately local-only: ordinary GETs may reconcile the persisted
    authorization receipt, but must never call Forge to reconstruct acceptance
    state.  The receipt is written only after the authenticated submit path has
    created/reused the exact trusted acceptance issue.
    """
    if not enabled() or not valid_sha(sha):
        return None
    try:
        receipt = load_receipt(sha)
    except (AcceptanceError, OSError, ValueError, TypeError):
        return None
    if not isinstance(receipt, dict) or receipt.get("decision") != "accepted":
        return None
    issue = receipt.get("issue")
    if issue is not None and (type(issue) is not int or issue <= 0):
        return None
    at = receipt.get("at")
    if not isinstance(at, str):
        return None
    try:
        stamp = datetime.fromisoformat(at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return {"decision": "accepted", "state": "published" if issue is None else "queued",
            "issue": issue, "accepted_at": stamp.astimezone(timezone.utc).isoformat(),
            "authorization_recorded": True}


def collect_release_evidence(issue, comments):
    """Validate an owner-authored exact-candidate acceptance/rejection issue."""
    if not _trusted_evidence_issue(issue):
        return None
    title = re.fullmatch(r"\[BASE-(ACCEPTANCE|REJECTION) ([0-9a-f]{40})\]", issue.get("title") or "")
    if not title:
        return None
    kind, sha = title.groups()
    marker = "[BASE_ACCEPTANCE] " if kind == "ACCEPTANCE" else "[BASE_REJECTION] "
    body = issue.get("body") or ""
    if not body.startswith(marker):
        return None
    try:
        data = json.loads(body[len(marker):])
        at = datetime.fromisoformat(issue["created_at"].replace("Z","+00:00"))
        if at.tzinfo is None:
            return None
        if not isinstance(data,dict) or data.get("schema") != 1 or data.get("candidate_sha") != sha:
            return None
        if type(issue.get("number")) is not int:
            return None
        out={"decision":"accepted" if kind=="ACCEPTANCE" else "rejected","candidate_sha":sha,
             "at":at.isoformat(),"issue":issue["number"]}
        if kind=="REJECTION":
            return out if isinstance(data.get("reason"),str) and len(data["reason"].strip())>=5 else None
        keys={"schema","candidate_sha","expected_main_sha","version","test_head","test_base","tested_merge","tree"}
        if set(data)!=keys or not all(valid_sha(data[k]) for k in keys-{"schema","version"}):
            return None
        out["test_head"]=data["test_head"]
        # Publication has a separate trusted receipt and must match the candidate.
        for c in comments:
            if not _trusted_comment(c):
                continue
            if c.get("updated_at")!=c.get("created_at"):
                continue
            text=c.get("body") or ""
            if not text.startswith("[BASE_PUBLISHED] "):
                continue
            event=json.loads(text[len("[BASE_PUBLISHED] "):])
            if event=={"candidate_sha":sha,"main_sha":sha,"executor":"macci-main-publish"}:
                stamp=datetime.fromisoformat(c["created_at"].replace("Z","+00:00"))
                if stamp.tzinfo and stamp>=at:
                    out["published_at"]=stamp.isoformat()
        return out
    except (ValueError,KeyError,TypeError,AttributeError):
        return None
