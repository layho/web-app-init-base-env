"""Plan/create a draft foundation upgrade PR from accepted main, never merge.

Run on a trusted development host, not inside the application web process.
No writes to the installed application, launchd, or business database.
"""
import argparse
import ast
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import stat
import shlex
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler
from urllib.error import HTTPError, URLError
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory

import upgrade_plan as planner
import ownership_preflight

FOUNDATION = "layho/web-app-init-base-env"


def forge_settings():
    """Provider/base URL; GitHub remains the default for historical installs."""
    provider = os.getenv("APP_FORGE_PROVIDER", "").strip().lower()
    base = os.getenv("APP_FORGE_BASE_URL", "https://api.github.com").strip().rstrip("/")
    if provider not in {"github", "gitea"}:
        provider = "gitea" if "gitea" in base.lower() else "github"
    return provider, base


def is_gitea():
    return forge_settings()[0] == "gitea"


def forge_web_root():
    _, base = forge_settings()
    return base[:-len("/api/v1")] if base.endswith("/api/v1") else base


def canonical_forge_instance(value):
    """Canonical API base used by generation-bound application identities."""
    if not isinstance(value, str) or len(value) > 300:
        raise ValueError("Invalid forge instance")
    try:
        parts = urlsplit(value)
        if (not isinstance(value, str) or parts.scheme.lower() not in {"http", "https"}
                or not parts.hostname or parts.username is not None or parts.password is not None
                or parts.query or parts.fragment or "%" in parts.path or ".." in parts.path.split("/")):
            raise ValueError
        scheme = parts.scheme.lower()
        host = parts.hostname.encode("idna").decode("ascii").lower()
        if ":" in host:
            host = "[" + host + "]"
        port = parts.port
        if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
            host += ":" + str(port)
        path = re.sub(r"/{2,}", "/", parts.path or "").rstrip("/")
        return urlunsplit((scheme, host, path, "", ""))
    except (AttributeError, UnicodeError, ValueError):
        raise ValueError("Invalid forge instance") from None


def source_url():
    """Foundation git URL on the configured trusted forge (GitHub default)."""
    if is_gitea():
        return forge_web_root() + "/" + FOUNDATION + ".git"
    try:
        from app.forge_provider import git_remote_url
        return git_remote_url(FOUNDATION)
    except Exception:
        return "https://github.com/" + FOUNDATION + ".git"


def app_git_url(repository):
    if not REPO.fullmatch(repository):
        raise ValueError("Invalid downstream repository")
    if is_gitea():
        return forge_web_root() + "/" + repository + ".git"
    return "git@github.com:" + repository + ".git"


SOURCE_URL = source_url()
SHA = re.compile(r"[0-9a-f]{40}\Z")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")
DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,127}\Z")
VERSION = re.compile(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?\Z")
PARAMS = ("repository", "domain", "port", "label", "title")
RENDER = """import runpy,sys,json
from pathlib import Path
source,target,params=sys.argv[1:]
m=runpy.run_path(str(Path(source)/'deploy/app-init/app_init.py'))
p=json.loads(params)
m['copy_foundation'](Path(source),Path(target),p['repository'],p['title'],p['domain'],p['port'],p['label'])
"""


def run(args, *, data=None, timeout=120, env=None):
    proc = subprocess.run(args, input=data, capture_output=True, timeout=timeout,
                          env=env, check=True)
    return proc.stdout


def github_proxy():
    value = os.getenv("BASE_GITHUB_PROXY", "http://127.0.0.1:7897")
    if (not re.fullmatch(r"http://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\]):[0-9]{1,5}", value)
            or not 0 < urlsplit(value).port <= 65535):
        raise ValueError("Invalid GitHub proxy")
    return value


def github_git_config():
    return ["-c", "http.proxy=" + github_proxy(), "-c", "http.version=HTTP/1.1"]


def github_git_env(env=None):
    result = dict(os.environ if env is None else env)
    tunnel = shlex.quote("ProxyCommand=/usr/bin/nc -X connect -x " + urlsplit(github_proxy()).netloc + " %h %p")
    result.update(NO_PROXY="", no_proxy="", GIT_TERMINAL_PROMPT="0",
                  GIT_SSH_COMMAND=f"ssh -o BatchMode=yes -o HostName=ssh.github.com -o Port=443 -o {tunnel}")
    return result


def git_network_config():
    if is_gitea():
        return ["-c", "http.proxy=", "-c", "http.version=HTTP/1.1"]
    return github_git_config()


def git_network_env(env=None):
    if not is_gitea():
        return github_git_env(env)
    result = dict(os.environ if env is None else env)
    result.update(NO_PROXY="", no_proxy="", GIT_TERMINAL_PROMPT="0")
    result.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
                  GIT_CONFIG_VALUE_0="Authorization: token " + read_token())
    return result


def git(root, *args, data=None, env=None):
    network = args[0] in {"clone", "fetch", "ls-remote", "push"}
    return run(["git", "-c", "core.hooksPath=/dev/null", *(git_network_config() if network else []),
                "-C", str(root), *args], data=data, env=git_network_env(env) if network else env)


def line(root, *args):
    return git(root, *args).decode().strip()


def remote_ref(url, ref):
    output = run(["git", *git_network_config(), "ls-remote", "--refs", url, ref],
                 env=git_network_env()).decode().splitlines()
    if not output:
        return None
    if len(output) != 1:
        raise ValueError("Unexpected remote refs")
    sha, actual = output[0].split()
    if not SHA.fullmatch(sha) or actual != ref:
        raise ValueError("Invalid remote ref")
    return sha


def blob(root, sha, path):
    if not SHA.fullmatch(sha):
        raise ValueError("Unpinned commit")
    mode, kind, oid = git(root, "ls-tree", sha, "--", path).decode().split("\t", 1)[0].split()
    if kind != "blob" or mode not in ("100644", "100755"):
        raise ValueError("Not a regular tracked file")
    if int(line(root, "cat-file", "-s", oid)) > planner.MAX_FILE:
        raise ValueError("Oversized file")
    return git(root, "cat-file", "blob", oid)


def metadata(root, sha):
    value = json.loads(blob(root, sha, ".app-init.json"))
    if not isinstance(value, dict):
        raise ValueError("Invalid app metadata")
    return value


def validate_params(meta, repository):
    p = {k: meta[k] for k in PARAMS}
    if (repository == FOUNDATION or not REPO.fullmatch(repository)
            or p["repository"] != repository or not isinstance(p["domain"], str)
            or not DOMAIN.fullmatch(p["domain"])
            or type(p["port"]) is not int or not 1024 <= p["port"] <= 65535
            or not isinstance(p["label"], str) or not LABEL.fullmatch(p["label"])
            or not isinstance(p["title"], str) or not 1 <= len(p["title"]) <= 100
            or any(ord(c) < 32 for c in p["title"])):
        raise ValueError("Invalid or mismatched app generation parameters")
    return p


def release(root, sha):
    version = json.loads(blob(root, sha, "app/release_notes.json"))[0]["version"]
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ValueError("Invalid foundation release")
    return {"schema": 1, "repository": FOUNDATION, "sha": sha, "version": version}


def verify_source(root, old, target):
    if not SHA.fullmatch(old) or not SHA.fullmatch(target):
        raise ValueError("Invalid source SHA")
    # Restrict both versions to the official main first-parent history, not
    # arbitrary preview or feature-branch ancestors merged into main.
    official = line(root, "rev-parse", "refs/remotes/origin/main")
    if target != official:
        raise ValueError("Upgrade target is not the fetched official main")
    history = line(root, "rev-list", "--first-parent", target).splitlines()
    if old not in history:
        raise ValueError("Old foundation is not in the official main history")
    return release(root, old), release(root, target)


def render(root, sha, target, params, folder):
    checkout = folder / ("source-" + sha)
    git(root, "worktree", "add", "--detach", str(checkout), sha)
    try:
        target.mkdir()
        run([sys.executable, "-I", "-B", "-c", RENDER, str(checkout), str(target),
             json.dumps(params, ensure_ascii=False)], timeout=90)
    finally:
        git(root, "worktree", "remove", "--force", str(checkout))


# These files existed in the verified v0.1.29 foundation source but its
# initializer did not copy them. Panel's initialization completion installed
# byte-identical copies from that immutable source. Do not treat those as
# app-authored overlapping additions when the hashes prove provenance.
PROVEN_TEMPLATE_ADOPTIONS = frozenset({
    "app/admin_settings.py",
    "app/feedback_delivery.py",
    "app/manual_pr_actions.py",
    "app/pr_conflict_controls.py",
    "app/pr_draft_controls.py",
})


# V0.2.14 and earlier initializers omitted frontend/tests. A previously
# repaired app can already contain the exact historical upstream tests.
# Adopt only these known omissions, never arbitrary application test files.
PROVEN_FRONTEND_TEST_ADOPTIONS = frozenset({
    "frontend/tests/diagnostics-page.test.mjs",
    "frontend/tests/release-page.test.mjs",
})


# V0.6.0 initially omitted these runtime dependencies from generated apps.
# A repaired downstream app may contain their exact historical official source.
PROVEN_CONTROL_PACKAGE_PREFIXES = (
    "app/control_events/", "app/control_deploy/", "app/control_identity/",
    "app/control_lifecycle/", "app/control_upgrade/",
)


def render_proven_old_source(raw, params):
    """Apply only the old generator's audited, literal template substitutions."""
    source = raw.decode("utf-8", "strict")
    for before, after in (
        ("example/web-app", params["repository"]),
        ("app.example.com", params["domain"]),
        ("com.example.webapp", params["label"]),
        (r"com\.example\.webapp", re.escape(params["label"])),
        ("web-app-foundation-ui", params["repository"].split("/")[1].lower()),
    ):
        source = source.replace(before, after)
    return source.encode("utf-8")


def adopt_verified_template_baselines(source, old_sha, params, before, after, current):
    """Return a new snapshot; never silently adopt modified application files.

    Historical provenance has already been verified against official first
    parent history. An omitted historical template file may be adopted only
    when its immutable old source, re-rendered with registered application
    parameters, is byte-for-byte identical to the tracked app main blob.
    """
    result = dict(before)
    eligible = PROVEN_TEMPLATE_ADOPTIONS | PROVEN_FRONTEND_TEST_ADOPTIONS | {"deploy/macci/preview_journal.py"} | {
        path for path in after
        if path.startswith(PROVEN_CONTROL_PACKAGE_PREFIXES) and path.endswith(".py")
    }
    for path in sorted(eligible & after.keys() & current.keys()):
        if path in result or not planner.managed(path):
            continue
        try:
            historical = render_proven_old_source(blob(source, old_sha, path), params)
        except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
            continue  # Unknown old source: leave a conflict for review.
        if historical == current[path]:
            result[path] = historical
    return result


def preserve_verified_panel_auth_tests(source, old_sha, target_sha, repository,
                                       before, after, current):
    """Preserve Panel-owned application tests when upstream test source is unchanged.

    A newer app-init renderer converts foundation-only assertions into app
    assertions. The already-customized Panel test has its own valid application
    expectations; treating the renderer rewrite as source code change leads
    to an artificial three-way conflict. Never skip a real source test change.
    """
    path = "tests/test_auth.py"
    if (repository != "layho/macmini-office-app-panel"
            or path not in before or path not in after or path not in current):
        return before, after
    try:
        # Both immutable foundation commits have identical test source;
        # only the generator's transformation policy differs.
        if blob(source, old_sha, path) != blob(source, target_sha, path):
            return before, after
        local = current[path].decode("utf-8", "strict")
        parsed = ast.parse(local, filename=path)
        names = {node.name for node in parsed.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        if "test_project_info_exposes_versioned_design_to_signed_in_users" not in names:
            return before, after
        # Make sure this is the known application-specific test, not a
        # foundation acceptance test or an unrelated file.
        required = (
            'assert guide["scope"] == "application"',
            'assert data["development_loop"]',
            'assert data["name"] == "macmini-office-app-panel"',
        )
        if any(value not in local for value in required):
            return before, after
        if 'assert guide["scope"] == "foundation"' in local:
            return before, after
    except (ValueError, UnicodeError, SyntaxError, OSError, subprocess.SubprocessError):
        return before, after
    # The upstream test *source* has not changed, so retain the application's
    # already-committed test instead of overwriting it with re-rendered text.
    # No test file is staged, no app file is touched, and the SHA provenance
    # remains pinned to the entire official release.
    return ({k: v for k, v in before.items() if k != path},
            {k: v for k, v in after.items() if k != path})


def legacy_check(app, app_sha, old_generated, repository, params):
    """Adopt only a reproducible original initialization, never a guessed SHA."""
    roots = line(app, "rev-list", "--max-parents=0", app_sha).splitlines()
    if len(roots) != 1:
        raise ValueError("Legacy history is ambiguous")
    root = roots[0]
    entries = git(app, "ls-tree", "-rz", root).split(b"\0")
    generated = {p.relative_to(old_generated).as_posix(): p.read_bytes()
                 for p in old_generated.rglob("*") if p.is_file()}
    original = {}
    for entry in entries:
        if not entry:
            continue
        fields, raw_path = entry.split(b"\t", 1)
        mode, kind, oid = fields.decode().split()
        path = raw_path.decode()
        if mode not in ("100644", "100755") or kind != "blob" or path not in generated:
            raise ValueError("Legacy initialization contains unexpected files")
        if int(line(app, "cat-file", "-s", oid)) > planner.MAX_FILE:
            raise ValueError("Oversized legacy blob")
        original[path] = git(app, "cat-file", "blob", oid)
    if original != generated:
        raise ValueError("Legacy initialization does not exactly reproduce")
    initial = json.loads(original[".app-init.json"])
    initial.setdefault("title", json.loads(original["app/project_info.json"])["name"])
    if validate_params(initial, repository) != params:
        raise ValueError("Legacy generation parameters changed")
    return root


_AUTH_GUIDE_TEST = "test_project_info_exposes_versioned_design_to_signed_in_users"
_GUIDE_SUBSCRIPT_KEYS = {"development_loop", "operating_guide", "app_development_loop"}
_SCOPE_ASSERT = re.compile(r'^assert guide\["scope"\] == "(application|foundation)"$')
_SECTION_LEN_EQ = re.compile(r'^assert len\(guide\["sections"\]\) == (\d+)$')
_SECTION_LEN_GE = re.compile(r'^assert len\(guide\["sections"\]\) >= (\d+)$')
_SECTION_IDS_EQ = re.compile(r'^assert \{([^{}]*)\} == \{row\["id"\] for row in guide\["sections"\]\}$')
_SECTION_IDS_SUB = re.compile(r'^assert \{([^{}]*)\} <= \{row\["id"\] for row in guide\["sections"\]\}$')
_LOOP_IDS_SUB = re.compile(r'^assert \{([^{}]*)\} <= \{row\["id"\] for row in data\["development_loop"\]\}$')
_NO_PUBLISH_MAIN = ('assert data["development_loop"] and all(row["id"] != "publish-main" '
                    'for row in data["development_loop"])')
_SECTION_STEPS = 'assert all(section["steps"] for section in guide["sections"])'
_HOST_PORT_STEP = ('assert any("8018" in step["detail"] for section in guide["sections"] '
                   'for step in section["steps"])')


def _compact_assert(source, node):
    text = ast.get_source_segment(source, node)
    if text is None:
        return None
    return " ".join(text.split())


def _assertion_checks_guide(node):
    """Ignore a title string that merely contains the word guide.

    app_init substitutes the application title into assert data["name"].
    Only a real guide, development-loop, or project_info read is a contract.
    """
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id == "guide":
            return True
        if isinstance(child, ast.Subscript):
            key = child.slice
            if isinstance(key, ast.Constant) and key.value in _GUIDE_SUBSCRIPT_KEYS:
                return True
        if _reads_project_info(child):
            return True
    return False


def _reads_project_info(node):
    """The path is a guide contract only as the file joined onto Path, not as a title."""
    if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Div):
        return False
    right = node.right
    return isinstance(right, ast.Constant) and right.value == "app/project_info.json"


def _string_set(body):
    found = re.findall(r'"([^"\\]*)"', body)
    leftover = re.sub(r'"[^"\\]*"', "", body)
    if re.sub(r"[\s,]", "", leftover):
        return None
    return set(found)


def _guide_sections(document):
    guide = document.get("operating_guide")
    if not isinstance(guide, dict):
        return None, None
    sections = guide.get("sections")
    if not isinstance(sections, list) or not all(isinstance(row, dict) for row in sections):
        return guide, None
    return guide, sections


def _section_ids(sections):
    if sections is None or any(not isinstance(row.get("id"), str) for row in sections):
        return None
    return {row["id"] for row in sections}


def _loop_rows(document):
    loop = document.get("development_loop")
    if not isinstance(loop, list) or not all(isinstance(row, dict) for row in loop):
        return None
    return loop


def _guide_assert_holds(text, document):
    """True or False for a known guide assertion. None when it is not one of them."""
    guide, sections = _guide_sections(document)
    scope = _SCOPE_ASSERT.fullmatch(text)
    if scope:
        return isinstance(guide, dict) and guide.get("scope") == scope.group(1)
    length_eq = _SECTION_LEN_EQ.fullmatch(text)
    if length_eq:
        return sections is not None and len(sections) == int(length_eq.group(1))
    length_ge = _SECTION_LEN_GE.fullmatch(text)
    if length_ge:
        return sections is not None and len(sections) >= int(length_ge.group(1))
    for pattern, exact in ((_SECTION_IDS_EQ, True), (_SECTION_IDS_SUB, False)):
        matched = pattern.fullmatch(text)
        if not matched:
            continue
        expected = _string_set(matched.group(1))
        actual = _section_ids(sections)
        if expected is None:
            return None
        if actual is None:
            return False
        return actual == expected if exact else expected <= actual
    loop_ids = _LOOP_IDS_SUB.fullmatch(text)
    if loop_ids:
        expected = _string_set(loop_ids.group(1))
        rows = _loop_rows(document)
        if expected is None:
            return None
        if rows is None or any(not isinstance(row.get("id"), str) for row in rows):
            return False
        return expected <= {row["id"] for row in rows}
    if text == _NO_PUBLISH_MAIN:
        rows = _loop_rows(document)
        if not rows:
            return False
        return all(isinstance(row.get("id"), str) and row["id"] != "publish-main" for row in rows)
    if text == _SECTION_STEPS:
        return sections is not None and all(row.get("steps") for row in sections)
    if text == _HOST_PORT_STEP:
        if sections is None:
            return False
        for section in sections:
            steps = section.get("steps")
            if not isinstance(steps, list):
                continue
            for step in steps:
                detail = step.get("detail") if isinstance(step, dict) else None
                if isinstance(detail, str) and "8018" in detail:
                    return True
        return False
    if text.startswith('assert "app_development_loop" not in json.loads('):
        return "app_development_loop" not in document
    if text.startswith('assert "app_development_loop" in json.loads('):
        return "app_development_loop" in document
    return None


def auth_test_accepts_guide(test_source, project_info):
    """Whether the committed auth test accepts this project_info document.

    True means every recognized guide assertion holds. False means one fails.
    None means the test or document cannot be checked, so the guide is not safe
    to add to the commit.
    """
    if not isinstance(test_source, (bytes, bytearray)) or not isinstance(project_info, (bytes, bytearray)):
        return None
    try:
        source = bytes(test_source).decode("utf-8")
        tree = ast.parse(source)
        document = json.loads(project_info)
    except (UnicodeError, SyntaxError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    function = next((node for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and node.name == _AUTH_GUIDE_TEST), None)
    if function is None:
        return True
    for child in function.body:
        if not isinstance(child, ast.Assert):
            continue
        if not _assertion_checks_guide(child):
            continue
        text = _compact_assert(source, child)
        if text is None:
            return None
        verdict = _guide_assert_holds(text, document)
        if verdict is None:
            return None
        if not verdict:
            return False
    return True


def _committed_auth_test(app, app_sha, decisions):
    """Return the auth test this commit will contain, and whether it changes."""
    path = "tests/test_auth.py"
    for decision in decisions or ():
        if (getattr(decision, "path", None) == path
                and decision.action in ("add", "replace", "merge")
                and isinstance(decision.result, (bytes, bytearray))):
            proposed = bytes(decision.result)
            try:
                current = blob(app, app_sha, path)
            except ValueError:
                current = None
            return proposed, proposed != current
    try:
        return blob(app, app_sha, path), False
    except ValueError:
        return None, False


def _forced_guide(current, old_rendered, new_rendered):
    """Apply changed foundation guide keys even when the app edited them.

    Used only to ask whether the committed test would pass. Never published.
    """
    try:
        app = json.loads(current)
        old = json.loads(old_rendered)
        new = json.loads(new_rendered)
    except (UnicodeError, json.JSONDecodeError, TypeError):
        return None
    if not all(isinstance(doc, dict) for doc in (app, old, new)):
        return None
    for key in planner.GUIDE_KEYS:
        if key not in new:
            continue
        if key in old and old[key] == new[key]:
            continue
        app[key] = new[key]
    return (json.dumps(app, ensure_ascii=False, indent=2) + "\n").encode()


def foundation_guide(app, app_sha, old_dir, new_dir, decisions=()):
    """Return guide bytes to add, None to leave the file untouched, or False.

    False is only a guide the application no longer matches when the auth test
    changed in this same commit and that test requires the new guide. A document
    that cannot be rewritten, a key the foundation did not change, and a new
    guide the committed test would reject are left untouched.
    """
    old_path = Path(old_dir) / "app/project_info.json"
    new_path = Path(new_dir) / "app/project_info.json"
    if not old_path.is_file() or not new_path.is_file():
        return None
    try:
        current = blob(app, app_sha, "app/project_info.json")
    except ValueError:
        return None
    old_bytes = old_path.read_bytes()
    new_bytes = new_path.read_bytes()
    refreshed = planner.refresh_project_guide(current, old_bytes, new_bytes)
    test_bytes, test_updated = _committed_auth_test(app, app_sha, decisions)
    if refreshed is None:
        if not test_updated or test_bytes is None:
            return None
        forced = _forced_guide(current, old_bytes, new_bytes)
        if forced is None:
            return None
        if (auth_test_accepts_guide(test_bytes, current) is False
                and auth_test_accepts_guide(test_bytes, forced) is True):
            return False
        return None
    if refreshed == current:
        return None
    if test_bytes is None or auth_test_accepts_guide(test_bytes, refreshed) is not True:
        return None
    return refreshed


def create_commit(app, app_sha, decisions, meta, target, project_info=None):
    for d in decisions:
        if d.action == "keep":
            if d.result is not None:
                raise ValueError("Unresolved plan; refusing to create commit")
            continue
        if d.action not in ("add", "replace", "merge") or d.result is None:
            raise ValueError("Unresolved plan; refusing to create commit")
    for d in decisions:
        if planner.app_owned(d.path) and not (d.path in planner.MODULE_SEEDS and d.action == "add" and d.local is None and not git(app, "ls-tree", app_sha, "--", d.path)):
            raise ValueError("Refusing to overwrite application-owned module: " + d.path)
    # Isolated Git index: no materialization of app code or working tree writes.
    with TemporaryDirectory(prefix="base-upgrade-index-") as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"))
        git(app, "read-tree", app_sha, env=env)
        files = {d.path: d.result for d in decisions if d.action != "keep"}
        updated = dict(meta, foundation=target)
        files[".app-init.json"] = (json.dumps(updated, ensure_ascii=False, indent=2) + "\n").encode()
        if project_info is not None:
            if not isinstance(project_info, bytes) or not project_info or len(project_info) > planner.MAX_FILE:
                raise ValueError("Unsafe project guide")
            files["app/project_info.json"] = project_info
        for path, content in files.items():
            oid = git(app, "hash-object", "-w", "--stdin", data=content).decode().strip()
            current = git(app, "ls-tree", app_sha, "--", path).decode()
            mode = current.split()[0] if current else "100644"
            if mode not in ("100644", "100755"):
                raise ValueError("Unsafe app file mode")
            git(app, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}", env=env)
        tree = git(app, "write-tree", env=env).decode().strip()
        return git(app, "-c", "user.name=Foundation Upgrade", "-c",
                   "user.email=app-init@localhost", "commit-tree", tree,
                   "-p", app_sha, "-m", "chore: upgrade foundation to " + target["sha"], env=env).decode().strip()


TOKEN_FILE = Path.home() / ".local/share/macmini-foundation-upgrades/github-token"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def valid_token(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_]{20,300}", value) is not None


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


def token_path():
    if is_gitea():
        configured = os.getenv("APP_FORGE_TOKEN_FILE", "").strip()
        if configured:
            return Path(configured)
    return shared_token_path() or TOKEN_FILE


def read_token():
    fd = os.open(token_path(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="ascii") as f:
        info = os.fstat(f.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 512):
            raise ValueError("Unsafe scheduler token file")
        token = f.read().strip()
    if not valid_token(token):
        raise ValueError("Invalid scheduler token")
    return token


AUTH_NAME = "auto-merge-authorization.json"
_EXACT_CONTEXT = "delivery-ci/exact-candidate"
_EXACT_RECEIPT = re.compile(
    r"\bhead=([0-9a-f]{40}) base=([0-9a-f]{40}) merge=([0-9a-f]{40}) tree=([0-9a-f]{40})")


def auto_merge_authorization_path():
    """Persistent app authorization lives beside the scheduler, not in source."""
    return TOKEN_FILE.parent / AUTH_NAME


def _write_private_json(path, data):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    blob = json.dumps(data, ensure_ascii=False, sort_keys=True).encode()
    if len(blob) > 65536:
        raise ValueError("Auto-merge authorization is too large")
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        name = Path(temporary.name)
        try:
            os.fchmod(temporary.fileno(), 0o600)
            temporary.write(blob)
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary.close()
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


@contextmanager
def _auto_merge_authorization_lock(path):
    """Serialize legacy and generation-bound edits to the same grant file."""
    lock_path = Path(path).with_suffix(Path(path).suffix + ".lock")
    lock_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise ValueError("Unsafe auto-merge authorization lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield


def _read_auto_merge_authorization(path):
    current = {"schema": 1, "forges": {"github": [], "gitea": []}}
    if not (path.exists() or path.is_symlink()):
        return current
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_size > 65536):
        raise ValueError("Unsafe auto-merge authorization file")
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        raise ValueError("Auto-merge authorization is unreadable") from None
    if not (isinstance(loaded, dict) and loaded.get("schema") in {1, 2}
            and isinstance(loaded.get("forges"), dict)):
        raise ValueError("Auto-merge authorization is invalid")
    current = loaded
    forges = current.get("forges")
    for name in ("github", "gitea"):
        rows = forges.get(name, [])
        if not isinstance(rows, list) or len(rows) > 200:
            raise ValueError("Auto-merge authorization is invalid")
        if any(not isinstance(item, str) or not REPO.fullmatch(item)
               or item.lower() == FOUNDATION.lower() for item in rows):
            raise ValueError("Auto-merge authorization is invalid")
    if current["schema"] == 2:
        apps = current.get("applications")
        if not isinstance(apps, list) or len(apps) > 1000:
            raise ValueError("Auto-merge lifecycle authorization is invalid")
        seen = set()
        for row in apps:
            if not isinstance(row, dict):
                raise ValueError("Auto-merge lifecycle authorization is invalid")
            identity, generation = row.get("identity"), row.get("registration_generation")
            if (not isinstance(identity, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(identity.get("app_id", "")))
                    or identity.get("provider") not in {"github", "gitea"}
                    or not isinstance(identity.get("forge_instance"), str)
                    or not isinstance(identity.get("repository"), str)
                    or not REPO.fullmatch(identity["repository"])
                    or identity.get("environment") != "main"
                    or type(generation) is not int or generation < 1
                    or row.get("state") not in {"active", "revoked"}):
                raise ValueError("Auto-merge lifecycle authorization is invalid")
            if (identity["repository"] != identity["repository"].lower()
                    or identity["environment"] != "main"
                    or canonical_forge_instance(identity["forge_instance"]) != identity["forge_instance"]
                    or identity["app_id"] != hashlib.sha256(
                        f"app-init-lifecycle-v1\n{identity['provider']}\n{identity['forge_instance']}\n{identity['repository']}".encode()
                    ).hexdigest()):
                raise ValueError("Auto-merge lifecycle authorization identity is invalid")
            key = (identity["app_id"], identity["environment"], generation)
            if key in seen:
                raise ValueError("Duplicate auto-merge lifecycle authorization")
            seen.add(key)
    return current


def persisted_auto_merge_repos(forge, forge_instance=None, *, include_lifecycle=True):
    """Repos granted by app-init. A missing or unsafe file adds nothing.

    Historical seeds stay in the merge modules, so this file cannot revoke an
    existing authorization and cannot drop one when it is absent.
    """
    if forge not in {"github", "gitea"}:
        return frozenset()
    path = auto_merge_authorization_path()
    try:
        data = _read_auto_merge_authorization(path)
    except (OSError, ValueError):
        return frozenset()
    rows = data["forges"].get(forge, [])
    granted = {item for item in rows if isinstance(item, str)}
    if include_lifecycle and data.get("schema") == 2:
        try:
            wanted_instance = canonical_forge_instance(
                forge_instance if forge_instance is not None else forge_settings()[1])
        except ValueError:
            return frozenset()
        granted.update(row["identity"]["repository"] for row in data["applications"]
                       if row["identity"]["provider"] == forge
                       and row["identity"]["forge_instance"] == wanted_instance
                       and row["state"] == "active")
    return frozenset(item for item in granted
                     if REPO.fullmatch(item) and item.lower() != FOUNDATION.lower())


def grant_auto_merge(repo, forge=None):
    """Record one new app. Seeds are not stored here and are not removed."""
    if forge is None:
        forge = forge_settings()[0]
    if (forge not in {"github", "gitea"} or not isinstance(repo, str) or not REPO.fullmatch(repo)
            or repo.lower() == FOUNDATION.lower()):
        raise ValueError("Invalid auto-merge authorization")
    path = auto_merge_authorization_path()
    with _auto_merge_authorization_lock(path):
        current = _read_auto_merge_authorization(path)
        forges = current["forges"]
        if repo not in forges[forge]:
            forges[forge].append(repo)
            forges[forge].sort()
        if len(forges[forge]) > 200:
            raise ValueError("Auto-merge authorization is too large")
        _write_private_json(path, current)
    return repo


def set_lifecycle_auto_merge(identity, generation, state):
    """Set one generation-bound app grant without touching legacy seeds or rows."""
    if (not isinstance(identity, dict) or identity.get("provider") not in {"github", "gitea"}
            or not isinstance(identity.get("app_id"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", identity["app_id"])
            or not isinstance(identity.get("forge_instance"), str)
            or not isinstance(identity.get("repository"), str)
            or not REPO.fullmatch(identity["repository"])
            or identity["repository"].lower() == FOUNDATION.lower()
            or identity.get("environment") not in {"main", "preview"}
            or type(generation) is not int or generation < 1 or state not in {"active", "revoked"}):
        raise ValueError("Invalid lifecycle auto-merge authorization")
    if (identity["repository"] != identity["repository"].lower()
            or identity.get("environment") != "main"
            or canonical_forge_instance(identity["forge_instance"]) != identity["forge_instance"]
            or identity["app_id"] != hashlib.sha256(
                f"app-init-lifecycle-v1\n{identity['provider']}\n{identity['forge_instance']}\n{identity['repository']}".encode()
            ).hexdigest()):
        raise ValueError("Lifecycle auto-merge identity mismatch")
    path = auto_merge_authorization_path()
    with _auto_merge_authorization_lock(path):
        current = _read_auto_merge_authorization(path)
        current["schema"] = 2
        apps = current.setdefault("applications", [])
        match = None
        for row in apps:
            same_identity = (row["identity"]["app_id"] == identity["app_id"]
                             and row["identity"]["environment"] == identity["environment"])
            if same_identity and row["registration_generation"] == generation:
                if row["identity"] != identity:
                    raise ValueError("Lifecycle authorization identity mismatch")
                match = row
            elif same_identity and row["registration_generation"] > generation:
                raise ValueError("Lifecycle authorization generation is stale")
            elif same_identity and row["registration_generation"] < generation and state == "active":
                row["state"] = "revoked"
        if match is None:
            if state == "revoked":
                return "already_revoked"
            if len(apps) >= 1000:
                raise ValueError("Auto-merge lifecycle authorization is too large")
            match = {"identity": identity, "registration_generation": generation, "state": state}
            apps.append(match)
        else:
            match["state"] = state
        _write_private_json(path, current)
    return state


_foundation_total = None


def foundation_api(path):
    """Read one foundation commit or its statuses. No other endpoint is accepted."""
    global _foundation_total
    _foundation_total = None
    if not re.fullmatch(
            r"/repos/layho/web-app-init-base-env/(?:commits/[0-9a-f]{40}/statuses(?:\?limit=50&page=[1-8])?|git/commits/[0-9a-f]{40})",
            path):
        raise ValueError("Unsupported foundation read")
    provider, base = forge_settings()
    scheme = "token " if provider == "gitea" else "Bearer "
    request = Request(base + path, headers={
        "Authorization": scheme + read_token(), "Accept": "application/json",
        "User-Agent": "foundation-upgrade-scheduler"})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with github_open(request, lambda outbound: opener.open(outbound, timeout=20)) as response:
            header = response.headers.get("X-Total-Count")
            if isinstance(header, str) and header.isdigit():
                _foundation_total = int(header)
            raw = response.read(1024 * 1024 + 1)
    except HTTPError as exc:
        raise ValueError("Foundation read HTTP " + str(exc.code)) from None
    except (URLError, OSError, ValueError):
        raise ValueError("Foundation read failed") from None
    if len(raw) > 1024 * 1024:
        raise ValueError("Oversized foundation response")
    return json.loads(raw)


def complete_pages(fetch, *, limit=50, max_pages=8):
    """Return every row, or None when the response may still be truncated.

    A short page is not the end: only an empty page or an equal X-Total-Count
    finishes the list. A declared total that the rows do not match is refused.
    A later page must identify every row by an integer id or a filename.
    """
    collected = []
    seen = set()
    total = None
    for page in range(1, max_pages + 1):
        body, page_total = fetch(page)
        if not isinstance(body, list) or any(not isinstance(item, dict) for item in body):
            return None
        if page_total is not None:
            if type(page_total) is not int or page_total < 0 or page_total > limit * max_pages:
                return None
            if total is None:
                total = page_total
            elif total != page_total:
                return None
        if not body:
            if total is not None and len(collected) != total:
                return None
            break
        identities = []
        for item in body:
            identifier = item.get("id")
            filename = item.get("filename")
            if type(identifier) is int:
                identities.append(("id", identifier))
            elif (isinstance(filename, str) and 0 < len(filename) <= 4096
                    and "\n" not in filename and "\x00" not in filename):
                identities.append(("file", filename))
            else:
                identities.append(None)
        named = [item for item in identities if item is not None]
        if len(named) != len(set(named)) or any(item in seen for item in named):
            return None
        if page > 1 and any(item is None for item in identities):
            return None
        seen.update(named)
        collected.extend(body)
        if total is not None and len(collected) > total:
            return None
        if total is not None and len(collected) == total:
            break
    else:
        if total is None or len(collected) != total:
            return None
    if total is not None and len(collected) != total:
        return None
    return collected


def latest_status(rows):
    """Newest status row. False when several rows do not identify a newest one."""
    if not rows:
        return None
    if any(type(row.get("id")) is not int for row in rows):
        return rows[0] if len(rows) == 1 else False
    return max(rows, key=lambda row: row["id"])


def _status_value(row):
    if not isinstance(row, dict):
        return None
    value = row.get("status")
    if not isinstance(value, str):
        value = row.get("state")
    return value if isinstance(value, str) else None


def _exact_rows(sha):
    """Complete status list, or None when the sha or the pages cannot be proved."""
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        return None

    def fetch(page):
        global _foundation_total
        _foundation_total = None
        body = foundation_api(
            "/repos/" + FOUNDATION + "/commits/" + sha + "/statuses?limit=50&page=" + str(page))
        return body, _foundation_total

    try:
        return complete_pages(fetch)
    except (OSError, ValueError, TypeError):
        return None


def _unbuilt_candidate(row):
    """A skipped publish row with no merge tree is not an exact-candidate result."""
    if not isinstance(row, dict) or _status_value(row) == "success":
        return False
    description = row.get("description") or ""
    if _EXACT_RECEIPT.search(description):
        return False
    return "merge=none" in description and "tree=none" in description


def exact_candidate_state(sha):
    """Newest exact-candidate result: success, other, absent, or unreadable."""
    rows = _exact_rows(sha)
    if rows is None:
        return "unreadable"
    exact = [row for row in rows
             if row.get("context") == _EXACT_CONTEXT and not _unbuilt_candidate(row)]
    latest = latest_status(exact)
    if latest is False:
        return "unreadable"
    if not isinstance(latest, dict):
        return "absent"
    if _status_value(latest) != "success":
        return "other"
    match = _EXACT_RECEIPT.search(latest.get("description") or "")
    if match and match.group(1) == sha:
        return "success"
    return "other"


def exact_candidate_receipt(sha):
    """True only when the newest exact-candidate row is a success for this sha."""
    return exact_candidate_state(sha) == "success"


def _commit_tree(commit):
    if not isinstance(commit, dict):
        return None
    nested = commit.get("commit") if isinstance(commit.get("commit"), dict) else {}
    for source in (commit, nested):
        tree = source.get("tree")
        if isinstance(tree, dict) and isinstance(tree.get("sha"), str) and SHA.fullmatch(tree["sha"]):
            return tree["sha"]
    return None


def _commit_parents(commit):
    rows = commit.get("parents") if isinstance(commit, dict) else None
    if not isinstance(rows, list):
        return []
    parents = []
    for item in rows[:2]:
        sha = item.get("sha") if isinstance(item, dict) else None
        if isinstance(sha, str) and SHA.fullmatch(sha):
            parents.append(sha)
    return parents


def foundation_commit(sha):
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise ValueError("Invalid SHA")
    commit = foundation_api("/repos/" + FOUNDATION + "/git/commits/" + sha)
    if not isinstance(commit, dict):
        raise ValueError("Invalid foundation commit")
    return commit


def _receipt_names_tip(parent, tip, tip_tree):
    """Authorize a diverged preview merge only when the parent receipt names it.

    The parent's own tree differs after a real merge. The recorded merge commit
    and tree are the same evidence the preview gate already accepted.
    """
    rows = _exact_rows(parent)
    if rows is None:
        return False
    exact = [row for row in rows
             if isinstance(row, dict) and row.get("context") == _EXACT_CONTEXT
             and not _unbuilt_candidate(row)]
    latest = latest_status(exact)
    if not isinstance(latest, dict) or _status_value(latest) != "success":
        return False
    match = _EXACT_RECEIPT.search(latest.get("description") or "")
    if match is None:
        return False
    head, _base, merge, tree = match.groups()
    return head == parent and merge == tip and tree == tip_tree


def preview_tip_authorized(sha):
    """Use a parent receipt only when this tip has no completed exact-candidate row."""
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        return False
    state = exact_candidate_state(sha)
    if state == "success":
        return True
    if state != "absent":
        return False
    try:
        tip = foundation_commit(sha)
        tip_tree = _commit_tree(tip)
        if tip_tree is None:
            return False
        for parent in _commit_parents(tip):
            if _commit_tree(foundation_commit(parent)) == tip_tree and exact_candidate_state(parent) == "success":
                return True
            if _receipt_names_tip(parent, sha, tip_tree):
                return True
    except (OSError, ValueError, TypeError):
        return False
    return False


def github(path, *, query=None, payload=None, token=None):
    if not (path == "/user" or re.fullmatch(r"/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pulls", path)):
        raise ValueError("Unsupported GitHub API path")
    token = read_token() if token is None else token
    if not valid_token(token):
        raise ValueError("Invalid scheduler token")
    provider, base = forge_settings()
    url = base + path
    if query:
        url += "?" + urlencode(query)
    scheme = "token " if provider == "gitea" else "Bearer "
    req = Request(url, data=json.dumps(payload).encode() if payload is not None else None,
                  headers={"Authorization": scheme + token, "Accept": "application/vnd.github+json",
                           "User-Agent": "foundation-upgrade-scheduler", "Content-Type": "application/json"})
    try:
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with github_open(req, lambda outbound: opener.open(outbound, timeout=20), critical=payload is not None) as response:
            return json.loads(response.read(8 * 1024 * 1024 + 1))
    except HTTPError as exc:
        raise ValueError("GitHub API returned HTTP " + str(exc.code)) from None
    except (URLError, OSError, ValueError):
        raise ValueError("GitHub API request failed") from None


def github_open(outbound, opener, *, critical=False):
    if not is_gitea():
        outbound.set_proxy(urlsplit(github_proxy()).netloc, "http")
    outbound.add_unredirected_header("Host", urlsplit(outbound.full_url).netloc)
    if os.getenv("BASE_GITHUB_BUDGET_ENABLED") != "true":
        return opener(outbound)
    # The installed scheduler lives outside the repository. Its optional
    # budget client is served by the root-installed runtime generation.
    local = Path(__file__).resolve().parents[2]
    root = Path("/usr/local/libexec/base-agent")
    if (local / "deploy" / "app-init").resolve() == Path(__file__).resolve().parent:
        release = local
    else:
        release = (root / "current").resolve(strict=True)
        if release.parent != root or not re.fullmatch(r"[0-9a-f]{64}", release.name):
            raise OSError("invalid installed GitHub budget client")
        for path in (release / "app" / "github_budget.py", release / "app" / "__init__.py",
                     release / "app" / "agent_service_client.py", release / "app", release, *release.parents):
            info = path.lstat()
            if info.st_uid != 0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
                raise OSError("unsafe installed GitHub budget client")
    sys.path.insert(0, str(release))
    try:
        from app.github_budget import open_github
        return open_github(outbound, opener, consumer="upgrade", critical=critical)
    finally:
        sys.path.remove(str(release))


def pull_rows(repository, *, state="open", branch=None, token=None):
    if not REPO.fullmatch(repository):
        raise ValueError("Invalid PR repository")
    query = {"base": "main", "state": state, "per_page": 100}
    if branch:
        query["head"] = repository.split("/")[0] + ":" + branch
    rows = []
    for page in range(1, 11):
        data = github("/repos/" + repository + "/pulls",
                      query={**query, "page": page}, token=token)
        if not isinstance(data, list) or len(data) > 100:
            raise ValueError("Invalid PR list")
        for item in data:
            head = item.get("head") or {}
            repo = (head.get("repo") or {}).get("full_name")
            if repo != repository or (branch and head.get("ref") != branch):
                continue
            rows.append({"number": item["number"],
                         "state": "MERGED" if item.get("merged_at") else item["state"].upper(),
                         "url": item["html_url"], "headRefName": head["ref"],
                         "baseRefName": item["base"]["ref"]})
        if len(data) < 100:
            return rows
    raise ValueError("PR list incomplete")


def prs(repository, branch):
    return pull_rows(repository, state="all", branch=branch)


def reuse_or_publish(app, repository, app_url, app_sha, target, commit, report):
    branch = "base-upgrade/" + target["sha"]
    full_ref = "refs/heads/" + branch
    existing = prs(repository, branch)
    if existing:
        if len(existing) != 1:
            raise ValueError("Ambiguous previous upgrade PRs")
        return {"state": "existing_pr", "pr": existing[0]}
    if remote_ref(SOURCE_URL, "refs/heads/main") != target["sha"]:
        raise ValueError("Official foundation advanced; replan")
    if remote_ref(app_url, "refs/heads/main") != app_sha:
        raise ValueError("Application main advanced; replan")
    # Avoid stacking different target upgrade PRs, including a new one created during planning.
    open_rows = pull_rows(repository)
    if any(p.get("headRefName", "").startswith("base-upgrade/") for p in open_rows):
        raise ValueError("Another upgrade is pending")
    prior = remote_ref(app_url, full_ref)
    if prior is not None:
        # Recover a previously pushed branch when the PR creation was interrupted.
        git(app, "fetch", "--no-tags", app_url, full_ref)
        if line(app, "rev-parse", "FETCH_HEAD") != prior:
            raise ValueError("Upgrade branch changed; inspect existing branch")
        if (line(app, "show", "-s", "--format=%P", prior) != app_sha
                or line(app, "rev-parse", prior + "^{tree}") != line(app, "rev-parse", commit + "^{tree}")):
            raise ValueError("Existing upgrade branch differs; never overwrite")
    else:
        git(app, "push", app_url, commit + ":" + full_ref)
    body = ("Foundation upgrade from verified official main. Draft only; requires app review and regression.\n\n"
            + json.dumps(report, ensure_ascii=False, indent=2))
    # Gitea encodes draft state in the WIP title and uses /pulls/ URLs.
    title = "chore: upgrade foundation v" + target["version"]
    if is_gitea():
        title = "WIP: " + title
    result = github("/repos/" + repository + "/pulls", payload={
        "title": title, "head": branch, "base": "main", "draft": True, "body": body,
    })
    url = result["html_url"]
    expected = forge_web_root() + "/" + repository + ("/pulls/" if is_gitea() else "/pull/")
    if not (isinstance(url, str) and url.startswith(expected)
            and re.fullmatch(r"[1-9]\d*", url[len(expected):])):
        raise ValueError("Invalid created PR URL")
    return {"state": "draft_created", "url": url}



def verify_upgrade_inventory(app, app_sha, target_sha, before, after, decisions):
    """Check exact tracked paths, including business files outside the planner."""
    entries = git(app, "ls-tree", "-rz", app_sha).split(b"\0")
    observed = []
    modes = {}
    for entry in entries:
        if not entry:
            continue
        fields, raw = entry.split(b"\t", 1)
        path = raw.decode("utf-8", "strict")
        mode, kind, oid = fields.decode("ascii").split()
        observed.append(path)
        modes[path] = mode
    template = sorted(set(before) | set(after) | {d.path for d in decisions if d.path in planner.MODULE_SEEDS and d.action == "add" and d.local is None})
    changes = [{"path": d.path, "op": "add" if d.local is None else "modify",
                "symlink": modes.get(d.path, "100644") not in {"100644", "100755"}}
               for d in decisions if d.action in {"add", "replace", "merge"}]
    result = ownership_preflight.check({
        "baseline_sha": app_sha, "candidate_sha": target_sha,
        "kind": "foundation-upgrade",
        "policy": {"schema": 1, "origin": "trusted-caller", "foundation": template,
                   "app": [], "protected": sorted(planner.PROTECTED)},
        "template_paths": template, "observed_files": observed, "changes": changes,
    })
    for d in decisions:
        if planner.app_owned(d.path) and not (d.path in planner.MODULE_SEEDS and d.action == "add" and d.local is None and d.path not in modes):
            result["errors"].append("application-owned path cannot be upgraded: " + d.path)
    # Detect file/directory collisions and case-folded parent aliases, not just
    # full filename collisions. Never stage into an existing business tree alias.
    occupied = {}
    for path in sorted(set(observed) | set(template)):
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            occupied.setdefault(prefix.casefold(), set()).add(prefix)
    for change in changes:
        path = change["path"]
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            if len(occupied.get(prefix.casefold(), ())) > 1:
                result["errors"].append("case-insensitive path alias: " + prefix)
            if i < len(parts) and prefix in modes:
                result["errors"].append("tracked file blocks parent directory: " + prefix)
        if any(p.startswith(path + "/") for p in observed):
            result["errors"].append("tracked directory blocks file: " + path)
    if result["errors"]:
        result["ok"] = False
    # Only retain diagnostics, not the complete business-file inventory.
    return {"ok": result["ok"], "authoritative": False,
            "errors": result["errors"],
            "rejected": [d for d in result["decisions"] if d["verdict"] == "reject"]}


def coordinate(repository, legacy_base=None, create_pr=False, *, expected_target=None, expected_app=None,
               approved_review=None):
    """approved_review: paths the operator explicitly reviewed for this target.

    A reviewed host file is applied (replace) only for the exact target it was
    approved against; every other review decision still blocks the plan."""
    if not REPO.fullmatch(repository) or repository.lower() == FOUNDATION.lower():
        raise ValueError("Invalid downstream repository")
    app_url = app_git_url(repository)
    with TemporaryDirectory(prefix="foundation-upgrade-") as tmp:
        folder = Path(tmp)
        source, app = folder / "foundation", folder / "app"
        git(source.parent, "clone", "--no-checkout", "--single-branch", "--branch", "main", SOURCE_URL, str(source))
        git(app.parent, "clone", "--no-checkout", "--single-branch", "--branch", "main", app_url, str(app))
        app_sha = line(app, "rev-parse", "refs/remotes/origin/main")
        target_sha = line(source, "rev-parse", "refs/remotes/origin/main")
        if (expected_target is not None and target_sha != expected_target) or (expected_app is not None and app_sha != expected_app):
            raise ValueError("Pinned source or application changed; replan")
        meta = metadata(app, app_sha)
        registered = meta.get("foundation")
        if registered:
            if legacy_base is not None or not isinstance(registered, dict):
                raise ValueError("Conflicting registered provenance")
            old_sha = registered["sha"]
            params = validate_params(meta, repository)
        else:
            if not legacy_base:
                raise ValueError("Unregistered foundation; supply verified legacy base")
            old_sha = legacy_base
            roots = line(app, "rev-list", "--max-parents=0", app_sha).splitlines()
            if len(roots) != 1:
                raise ValueError("Legacy history ambiguous")
            initial = json.loads(blob(app, roots[0], "app/project_info.json"))
            meta.setdefault("title", initial["name"])
            params = validate_params(meta, repository)
        old, target = verify_source(source, old_sha, target_sha)
        if registered and registered != old:
            raise ValueError("Registered source version does not match official history")
        if old == target and registered:
            return {"state": "current", "app_sha": app_sha, "foundation": target}
        old_dir, new_dir = folder / "old", folder / "new"
        render(source, old_sha, old_dir, params, folder)
        legacy_root = None if registered else legacy_check(app, app_sha, old_dir, repository, params)
        render(source, target_sha, new_dir, params, folder)
        before, after = planner.generated_snapshot(old_dir), planner.generated_snapshot(new_dir)
        actual, current = planner.tracked_snapshot(app, app_sha, before.keys() | after.keys())
        before = adopt_verified_template_baselines(source, old_sha, params, before, after, current)
        before, after = preserve_verified_panel_auth_tests(
            source, old_sha, target_sha, repository, before, after, current)
        decisions = planner.plan(before, after, current)
        approved = approved_review if isinstance(approved_review, (set, frozenset, list, tuple)) else ()
        approved = {str(path) for path in approved if isinstance(path, str)}
        for decision in decisions:
            if decision.action == "review" and decision.path in approved:
                decision.action = "replace"
                decision.reason = "operator reviewed for this target"
        seeds = planner.module_seed_snapshot(new_dir)
        observed_modes = {}
        for entry in git(app, "ls-tree", "-rz", app_sha).split(b"\0"):
            if entry:
                fields, raw = entry.split(b"\t", 1)
                observed_modes[raw.decode("utf-8", "strict")] = fields.decode("ascii").split()[0]
        decisions.extend(planner.module_seed_decisions(seeds, observed_modes))
        inventory = verify_upgrade_inventory(app, app_sha, target_sha, before, after, decisions)
        summary = {"schema": 1, "app_sha": actual, "from": old, "target": target,
                   "legacy_verified_root": legacy_root,
                   "changes": [d.summary() for d in decisions],
                   "ownership_preflight": inventory,
                   "blocked": not inventory["ok"] or any(d.action in ("conflict", "review") for d in decisions)}
        guide = foundation_guide(app, app_sha, old_dir, new_dir, decisions)
        if guide is False:
            summary["blocked"] = True
            summary["reason"] = "customized_foundation_guide"
        if summary["blocked"] or not create_pr:
            return {"state": "blocked" if summary["blocked"] else "planned", **summary}
        commit = create_commit(app, app_sha, decisions, meta, target,
                               project_info=guide if isinstance(guide, bytes) else None)
        result = reuse_or_publish(app, repository, app_url, app_sha, target, commit, summary)
        return {**summary, **result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--legacy-base", help="Exact official source SHA reproducing initial app")
    parser.add_argument("--create-pr", action="store_true", help="Publish only a draft PR when plan is clean")
    args = parser.parse_args()
    try:
        print(json.dumps(coordinate(args.repo, args.legacy_base, args.create_pr), ensure_ascii=False, indent=2))
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        # Never echo credentials, raw command output, or private file contents.
        print("Upgrade stopped: " + (str(exc) if type(exc) is ValueError else type(exc).__name__), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
