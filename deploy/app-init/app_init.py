"""Create an application from the shared foundation and install it on macOS."""
import argparse
from email.parser import BytesHeaderParser
from contextlib import contextmanager
from getpass import getpass
import hashlib
import html
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


SOURCE = Path(__file__).resolve().parents[2]
if str(SOURCE) not in sys.path:
    sys.path.insert(0, str(SOURCE))
APP_INIT_DIR = Path(__file__).resolve().parent
if str(APP_INIT_DIR) not in sys.path:
    sys.path.insert(0, str(APP_INIT_DIR))
from app.github_budget import github_environment, github_proxy_url, github_request_route

REPO_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}"
DOMAIN_PATTERN = r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
SERVICE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
APP_VERIFY_STUB = '"""Application quality gate: exact-candidate CI carries the real checks."""\nimport hashlib, json\nfrom dataclasses import dataclass\n\n\n@dataclass(frozen=True)\nclass RuleResult:\n    rule: str\n    state: str\n    detail: str = ""\n    repair: str = ""\n    duration: float = 0.0\n\n\nclass Snapshot:\n    def __init__(self, version, rules, digest):\n        self.version = version\n        self.rules = rules\n        self.digest = digest\n\n    @classmethod\n    def load(cls, path):\n        raw = open(path, "rb").read()\n        data = json.loads(raw)\n        return cls(int(data.get("version", 1)), list(data.get("rules", [])), hashlib.sha256(raw).hexdigest())\n\n\ndef run(snapshot):\n    return [RuleResult("R-APP-CI", "pass", "exact-candidate CI is the application quality gate")]\n\n\ndef necessary_failures(results, snapshot):\n    return [item for item in results if item.state in {"fail", "failed"}]\n\n\ndef evidence(context, results, *, rules_digest, duration):\n    return {"schema": 1, "context": context, "rules_digest": rules_digest,\n            "duration": duration, "results": [item.__dict__ for item in results]}\n'
APP_VERIFY_SNAPSHOT = '{"version": 1, "rules": []}\n'
AUTOMATION_INSTALLER = Path(__file__).with_name("app_automation_install.py")


def need(condition, message):
    if not condition:
        raise RuntimeError(message)


def record_init_progress(root, stage, state, detail=None):
    """Persist resumable stage evidence without storing credentials or input secrets."""
    import datetime

    logs = Path(root) / "logs"
    logs.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = logs / "app-init-progress.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = {"schema": 1, "stages": {}}
    if not isinstance(payload, dict) or not isinstance(payload.get("stages"), dict):
        raise RuntimeError("app-init progress journal is invalid; preserve it for diagnosis")
    stamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
    item = {"state": state, "updated_at": stamp}
    if detail:
        item["detail"] = re.sub(r"(?i)(token|password|secret|authorization)(\s*[:=]\s*)[^\s,;]+",
                                r"\1\2[redacted]", str(detail))[:500]
    payload["stages"][stage] = item
    payload["updated_at"] = stamp
    staged = path.with_suffix(".staging")
    with staged.open("w", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(staged, 0o600)
    staged.replace(path)
    print(json.dumps({"app_init_stage": stage, "state": state, **({"detail": item["detail"]} if detail else {})},
                     ensure_ascii=False), flush=True)


def git(path, *args, github_login=False, forge_token=None):
    command = ["git", "-C", path]
    env = None
    if args[0] in {"clone", "fetch", "ls-remote", "push"}:
        if _forge_provider() == "gitea":
            # Local Gitea is reached directly; GitHub proxy/SSH transports do
            # not apply to a LAN/Loopback forge. The one-shot credential helper
            # keeps the token out of the remote URL and repository config.
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
            if forge_token:
                env["APP_FORGE_TOKEN"] = forge_token
            if env.get("APP_FORGE_TOKEN"):
                command += [
                    "-c", "credential.helper=",
                    "-c", "credential.helper=!f() { echo username=x-access-token; echo password=${APP_FORGE_TOKEN}; }; f",
                ]
        else:
            env = github_environment()
            command += ["-c", "http.version=HTTP/1.1", "-c", "http.proxy=" + github_proxy_url()]
            env["GIT_SSH_COMMAND"] = github_ssh_command()
    if github_login and _forge_provider() == "github":
        # The gh helper only serves GitHub; a Gitea deployment uses the
        # credential store configured by configure_service_git instead.
        command += ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    return subprocess.check_output([*command, *args], text=True, **({"env": env} if env is not None else {})).strip()


def github_ssh_command():
    proxy = urlsplit(github_proxy_url()).netloc
    tunnel = f"/usr/bin/nc -X connect -x {proxy} %h %p"
    return "ssh -o BatchMode=yes -o HostName=ssh.github.com -o Port=443 -o " + shlex.quote("ProxyCommand=" + tunnel)


def _forge_provider():
    provider = os.getenv("APP_FORGE_PROVIDER", "").strip().lower()
    if provider not in {"github", "gitea"}:
        base = os.getenv("APP_FORGE_BASE_URL", "")
        provider = "gitea" if "gitea" in base.lower() else "github"
    return provider


def _forge_api_base():
    return os.getenv("APP_FORGE_BASE_URL", "https://api.github.com").strip().rstrip("/")


def _canonical_forge_instance(value):
    """Normalize the API base exactly as the public lifecycle services do."""
    if not isinstance(value, str) or not value or "%" in value or "?" in value or "#" in value:
        raise RuntimeError("Forge API base is invalid for lifecycle registration")
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        host = parsed.hostname.encode("idna").decode("ascii").lower() if parsed.hostname else ""
        port = parsed.port
    except (ValueError, UnicodeError, AttributeError):
        raise RuntimeError("Forge API base is invalid for lifecycle registration") from None
    if (scheme not in {"http", "https"} or not host or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or not parsed.netloc):
        raise RuntimeError("Forge API base is invalid for lifecycle registration")
    if port is not None and not 1 <= port <= 65535:
        raise RuntimeError("Forge API base port is invalid for lifecycle registration")
    path_parts = [part for part in parsed.path.split("/") if part]
    if any(part in {".", ".."} for part in path_parts):
        raise RuntimeError("Forge API base path is invalid for lifecycle registration")
    path = "/" + "/".join(path_parts) if path_parts else ""
    if port == (80 if scheme == "http" else 443):
        port = None
    rendered_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    netloc = rendered_host + (f":{port}" if port is not None else "")
    return urlunsplit((scheme, netloc, path, "", ""))


def _lifecycle_identity(repository, environment, *, provider=None, forge_instance=None):
    provider = provider or _forge_provider()
    if provider not in {"github", "gitea"} or environment not in {"main", "preview"}:
        raise RuntimeError("Forge lifecycle identity is invalid")
    if not re.fullmatch(REPO_PATTERN, str(repository)):
        raise RuntimeError("Forge lifecycle repository is invalid")
    canonical = _canonical_forge_instance(forge_instance or _forge_api_base())
    lowered_repo = repository.lower()
    app_id = hashlib.sha256(
        f"app-init-lifecycle-v1\n{provider}\n{canonical}\n{lowered_repo}".encode("utf-8")
    ).hexdigest()
    return {"app_id": app_id, "provider": provider, "forge_instance": canonical,
            "repository": lowered_repo, "environment": environment}


GITEA_TOKEN_FILES = (
    "~/.config/v080-gitea/token",
    "~/.config/gitea/token",
    "~/.config/app-init/gitea-token",
)


def configured_gitea_token():
    """Reuse a host-provisioned forge token; never prompt for one by default."""
    for variable in ("APP_FORGE_TOKEN", "APP_GITHUB_FEEDBACK_TOKEN", "APP_INIT_TOKEN"):
        value = os.getenv(variable, "").strip()
        if value:
            return value
    for raw in GITEA_TOKEN_FILES:
        path = Path(raw).expanduser()
        try:
            details = path.lstat()
            if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid()
                    or stat.S_IMODE(details.st_mode) & 0o077 or details.st_size > 200):
                continue
            value = path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            continue
        if re.fullmatch(r"[A-Za-z0-9_-]{20,300}", value):
            return value
    return ""


def configure_github_transport(root, remote):
    if _forge_provider() == "gitea":
        # The local Gitea is reached directly; no proxy or SSH tunnel applies.
        git(root, "config", "--local", "http.proxy", "")
        return
    git(root, "config", "--local", "http.proxy", github_proxy_url())
    git(root, "config", "--local", "http.version", "HTTP/1.1")
    if remote.startswith("git@github.com:"):
        git(root, "config", "--local", "core.sshCommand", github_ssh_command())


def require_github_push(repository, install):
    if _forge_provider() == "gitea":
        token = (os.getenv("APP_FORGE_TOKEN", "").strip()
                 or os.getenv("APP_GITHUB_FEEDBACK_TOKEN", "").strip())
        need(bool(token), "需要目标仓库 Token（APP_FORGE_TOKEN）")
        import urllib.request
        req = urllib.request.Request(f"{_forge_api_base()}/repos/{repository}",
                                     headers={"Authorization": "token " + token})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=20) as reply:
                data = json.loads(reply.read(1_000_000))
        except Exception:
            need(False, f"无法读取目标仓库 {repository}（请确认仓库已创建且 Token 有写权限）")
        permissions = data.get("permissions") if isinstance(data, dict) else None
        need(isinstance(permissions, dict) and permissions.get("push") is True,
             f"当前 Token 无法推送到 {repository}，请确认仓库已创建且该账号有写权限")
        return
    if not shutil.which("gh"):
        need(install and shutil.which("brew"), "请安装 GitHub CLI（gh）后重试")
        subprocess.run(["brew", "install", "gh"], check=True)
    command = ["gh", "api", "--hostname", "github.com", f"repos/{repository}", "--jq", ".permissions.push"]

    def can_push():
        result = subprocess.run(command, capture_output=True, text=True, env=github_environment())
        return result.returncode == 0 and result.stdout.strip() == "true"

    if not can_push():
        print(f"请在浏览器登录对 {repository} 有推送权限的 GitHub 账户。", flush=True)
        subprocess.run(["gh", "auth", "login", "--hostname", "github.com",
                        "--git-protocol", "https", "--web"], check=True, env=github_environment())
        need(can_push(), f"当前 GitHub 账户无法推送到 {repository}，请确认仓库已经创建且该账号有写权限")


def configure_service_git(root, repository, token, proxy):
    credential_file = root / ".git" / "app-init-credentials"
    if _forge_provider() == "gitea":
        host = urlsplit(_forge_api_base()).netloc
        scheme = urlsplit(_forge_api_base()).scheme
        username = repository.split("/")[0]
        entry = f"protocol={scheme}\nhost={host}\npath={repository}.git\nusername={username}\npassword={token}\n\n"
    else:
        entry = f"protocol=https\nhost=github.com\npath={repository}.git\nusername=x-access-token\npassword={token}\n\n"
    subprocess.run(
        ["git", "credential-store", "--file", str(credential_file), "store"],
        input=entry, text=True, check=True,
    )
    credential_file.chmod(0o600)
    git(root, "config", "--local", "--replace-all", "credential.helper", "")
    git(root, "config", "--local", "--add", "credential.helper", "store --file=" + shlex.quote(str(credential_file)))
    git(root, "config", "--local", "credential.useHttpPath", "true")
    if proxy:
        git(root, "config", "--local", "http.proxy", proxy)


def foundation_provenance(source):
    """Record the immutable source of the newly generated application."""
    sha = git(source, "rev-parse", "HEAD")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Invalid foundation commit SHA")
    if git(source, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("Foundation checkout is not clean")
    version = json.loads((source / "app/release_notes.json").read_text(encoding="utf-8"))[0]["version"]
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?", version):
        raise ValueError("Invalid foundation version")
    return {"schema": 1, "repository": "layho/web-app-init-base-env", "sha": sha, "version": version}


def copy_foundation(source, target, repository, title, domain, port, label):
    foundation = foundation_provenance(source)
    paths = [
        ".gitignore", "requirements.txt", "app/__init__.py", "app/auth.py", "app/db.py",
        "app/development_tasks.py", "app/application_root.py", "app/issue_poll.py", "app/foundation_version.py", "app/upgrade_status.py", "app/feedback_progress.py",
        "app/admin_credentials.py", "app/admin_settings.py", "app/forge_provider.py", "app/agent_branch_link.py", "app/page_contract.py", "app/feedback_delivery.py", "app/feedback_queue.py", "app/manual_pr_actions.py",
        "app/preview_macci_target.py",
        "app/pr_conflict_controls.py", "app/pr_draft_controls.py", "app/hostops.py", "app/host_resources.py", "app/agent_pool.py", "app/api_performance.py", "app/api_query_snapshot.py", "app/agent_service_client.py", "app/host_service_console.py", "app/hostops_tasks.py", "app/integration_diagnostics.py", "app/integration_queue.py", "app/module_sdk.py", "app_modules/__init__.py", "app_modules/registry.py",
        "app/pr_tracking.py", "app/request_limits.py", "app/feedback_attachments.py", "app/release_acceptance.py", "app/github_budget.py", "app/main.py", "app/models.py", "app/operations.py", "app/network_center.py", "app/notification_view.py",
        "migrations/002_admin_sessions.sql", "migrations/003_feedback.sql",
        "migrations/004_admin_users.sql", "migrations/005_feedback_task_fields.sql",
        "app/feedback_tasks.py",
        "scripts/apply_migrations.py", "scripts/hash_admin_password.py", "scripts/sync_feedback.py",
        "scripts/sync_development_tasks.py", "deploy/macmini/manage.sh", "deploy/macmini/acceptance.py",
        "deploy/macmini/acceptance.sh", "deploy/macmini/release.py", "app/control_routes_w11.py", "tests/test_auth.py",
        "deploy/macci/preview_journal.py", "deploy/macci/merge_refresh.py",
        ".gitea/workflows/delivery-ci.yml",
        "app/verify.py", "app/verify_rules_snapshot.json", "app/platform_adapter.py",
        "tests/test_deploy_script.py", "tests/test_development_tasks.py", "tests/test_issue_poll.py", "tests/test_feedback.py",
        "tests/test_feedback_issue_body.py", "tests/test_foundation_version.py", "tests/test_upgrade_status.py", "tests/test_feedback_progress.py", "tests/test_release_acceptance.py",
        "tests/test_uvicorn_shutdown.py", "tests/test_request_limits.py", "tests/test_hostops_gateway.py", "tests/test_host_service_console.py", "tests/test_hostops_tasks.py", "tests/test_module_sdk.py", "tests/test_integration_queue.py", "tests/test_integration_diagnostics.py",
    ]
    for package in (
        "app/control_joint", "app/control_authz", "app/control_board",
        "app/control_diagnostics", "app/control_scheduler", "app/control_delivery",
        "app/control_events", "app/control_deploy", "app/control_identity",
        "app/control_lifecycle", "app/control_upgrade",
    ):
        paths += [
            path.relative_to(source).as_posix()
            for path in sorted((source / package).rglob("*.py"))
            if path.is_file()
        ]
    paths += [path.relative_to(source).as_posix() for path in sorted((source / "frontend/src").rglob("*")) if path.is_file()]
    paths += [path.relative_to(source).as_posix() for path in sorted((source / "frontend/tests").rglob("*.mjs")) if path.is_file()]
    paths += [f"frontend/{path}" for path in ("index.html", "package.json", "package-lock.json", "tsconfig.json", "vite.config.ts")]
    for name in paths:
        file = target / name
        file.parent.mkdir(parents=True, exist_ok=True)
        content = (source / name).read_text(encoding="utf-8")
        for old, new in (
            ("example/web-app", repository), ("app.example.com", domain),
            ("com.example.webapp", label), (r"com\.example\.webapp", re.escape(label)),
            ("web-app-foundation-ui", repository.split("/")[1].lower()),
        ):
            content = content.replace(old, new)
        if name in {"app/auth.py", "deploy/macmini/manage.sh", "deploy/macmini/release.py", "frontend/vite.config.ts"}:
            content = content.replace("18080", str(port))
        elif name == "frontend/src/main.tsx":
            content = content.replace("'Web App Foundation'", json.dumps(title, ensure_ascii=False))
        elif name == "frontend/index.html":
            content = content.replace("Web App Foundation", html.escape(title))
        elif name in {"app/main.py", "tests/test_auth.py"}:
            content = content.replace('"Web App Foundation"', json.dumps(title, ensure_ascii=False))
        if name == "tests/test_development_tasks.py":
            # This assertion exercises the foundation's own deploy/app-init copy,
            # which is intentionally not part of a generated application.
            content = re.sub(
                r"\ndef test_upgrade_source_url_is_provider_aware\(.*?(?=\ndef |\Z)",
                "\n", content, flags=re.S)
        if name == "tests/test_auth.py":
            # Upgrades preserve each app's project_info.json. Check what the
            # authenticated API serves against that file, including older guides.
            pattern = (
                r"(^def test_project_info_exposes_versioned_design_to_signed_in_users\(client\):\n"
                r"(?:    [^\n]*\n|\n)*?    data = response\.json\(\)\n)"
                r'(?:    [^\n]*\n)*?    assert all\(row\["acceptance"\] for row in data\["tasks"\]\)\n'
            )
            replacement = r'''\g<1>    info_file = Path(__file__).resolve().parents[1] / "app/project_info.json"
    expected = json.loads(info_file.read_text(encoding="utf-8"))
    design_keys = {"name", "summary", "architecture", "workflow", "tasks",
                   "operating_guide", "development_loop"}
    assert {key: data[key] for key in design_keys & data.keys()} == {
        key: expected[key] for key in design_keys & expected.keys()
    }
'''
            content, count = re.subn(pattern, replacement, content, flags=re.M)
            need(count == 1, "无法安全转换项目说明接口测试")
        if name == "tests/test_release_acceptance.py":
            old = r"def test_accept_endpoint_persists_exact_sha_before_refresh\(.*?(?=\n(?:@pytest\.mark|def )|\Z)"
            replacement = '''def test_application_rejects_foundation_release_acceptance(github, monkeypatch):
    from types import SimpleNamespace
    from fastapi import HTTPException, Response
    from app import main

    monkeypatch.setattr(main.auth, "authorize_session", lambda *_args: None)
    monkeypatch.setattr(main.release_acceptance, "enabled", lambda: False)
    request = SimpleNamespace(headers={"origin": "https://base.layho.com"})
    with pytest.raises(HTTPException) as error:
        main.accept_release(main.ReleaseAcceptanceIn(sha=RUNNING, version=main.app.version),
                            request, Response(), None)
    assert error.value.status_code == 403
    assert github[2] == []
    assert main.release_acceptance.load_receipt(RUNNING) is None
'''
            content, count = re.subn(old, replacement, content, count=1, flags=re.S)
            need(count == 1, "无法将基座发布验收测试安全转换为应用拒绝契约")
        file.write_text(content, encoding="utf-8")
    # The foundation image lock digest includes the foundation package name.
    # A generated application has its own package name, so compare only the
    # presence of the manifests and let the exact candidate test/build decide.
    workflow = target / ".gitea/workflows/delivery-ci.yml"
    if workflow.is_file():
        lines = []
        # Main is a test target only for this application's own upgrade PRs.
        # The scheduler separately verifies provenance and authorizes publishing.
        upgrade_gate = (
            'or ((pr.get("base") or {}).get("ref") != "preview" and not ('
            '\n    (pr.get("base") or {}).get("ref") == "main"'
            '\n    and (pr.get("base") or {}).get("sha") == sys.argv[2]'
            f'\n    and ((pr["base"].get("repo") or {{}}).get("full_name")) == {repository!r}'
            f'\n    and ((pr["head"].get("repo") or {{}}).get("full_name")) == {repository!r}'
            '\n    and re.fullmatch(r"base-upgrade/[0-9a-f]{40}", (pr["head"].get("ref") or "").removesuffix("-" + sys.argv[2]))))):'
        )
        for line in workflow.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped == 'or (pr.get("base") or {}).get("ref") != "preview"):':
                indent = line[:len(line) - len(line.lstrip())]
                lines.extend(indent + part for part in upgrade_gate.splitlines())
            elif stripped == "import json, subprocess, sys":
                lines.append(line.replace("import json,", "import json, re,"))
            elif stripped.startswith("candidate=$(cat requirements.txt frontend/package-lock.json"):
                lines.append("          test -s requirements.txt -a -s frontend/package-lock.json")
                lines.append('          echo "application dependency manifests present; exact candidate tested below"')
            elif 'test "$candidate" = "${V080_DEP_LOCK_SHA}"' in line:
                continue
            elif 'echo "dependency locks match the prebuilt image"' in line:
                continue
            else:
                lines.append(line)
        workflow.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (target / "app/verify.py").write_text(APP_VERIFY_STUB, encoding="utf-8")
    (target / "app/verify_rules_snapshot.json").write_text(APP_VERIFY_SNAPSHOT, encoding="utf-8")
    project = json.loads((source / "app/project_info.json").read_text(encoding="utf-8"))
    project.update(name=title, summary="应用基座已初始化。可在意见反馈登记需求。", tasks=[])
    # Keep the distinct app workflow. The foundation's preview → acceptance
    # → main publication flow must never be presented as an app deployment flow.
    project["development_loop"] = project.pop("app_development_loop", [])
    project["operating_guide"] = project.pop("application_guide", {})
    need(project["operating_guide"].get("scope") == "application",
         "Downstream application guide is missing or has wrong scope")
    (target / "app/project_info.json").write_text(json.dumps(project, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    notes = [{"version": "0.1.0", "title": "应用初始化", "changes": ["创建登录、工作台和应用基座。"],
              "validation": "验证登录、运行版本、自动更新和反馈同步。"}]
    (target / "app/release_notes.json").write_text(json.dumps(notes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    metadata = {
        "repository": repository, "domain": domain, "port": port, "label": label,
        "title": title, "foundation": foundation, "runtime_mode": "single",
    }
    from dual_environment import environment_plan
    metadata["environments"] = environment_plan(metadata)["environments"]
    (target / ".app-init.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    (target / "README.md").write_text(f"# {title}\n\n应用基座。开发需求通过意见反馈登记。\n", encoding="utf-8")
    # Upgrade planning also renders this template, without calling seed().
    # Validate the new template before either initialization or upgrade proceeds.
    validate_generated_application(target)


def sync_rollback_test_fix(root):
    path = "tests/test_deploy_script.py"
    if git(root, "rev-parse", "--abbrev-ref", "HEAD") != "main":
        return
    old = git(root, "rev-parse", "HEAD")
    if not git(root, "ls-tree", old, "--", path):
        return
    if git(root, "rev-parse", f"{old}:{path}") != "82c7012bca039e0cc0a75ce10eecde4a257f04aa":
        return
    git(root, "fetch", "--quiet", "origin", "refs/heads/main")
    new = git(root, "rev-parse", "FETCH_HEAD")
    if git(root, "diff", "--name-only", old, new) == path and (
        git(root, "rev-parse", f"{new}:{path}") == git(SOURCE, "rev-parse", f"HEAD:{path}")
    ):
        need(not git(root, "status", "--porcelain", "--", path), "回滚测试文件有本地修改，无法自动同步")
        git(root, "merge", "--ff-only", new)
        print(f"已同步部署回滚测试修复，应用 SHA：{new}", flush=True)



def validate_generated_application(target):
    """Fail before first remote push if generated Python is invalid or imports are missing.

    This is a fast static gate, not a substitute for isolated pytest/build.
    """
    import ast

    app_dir = target / "app"
    required = (app_dir / "main.py", target / "requirements.txt",
                target / "frontend/src/main.tsx", target / "frontend/package.json",
                target / "app/project_info.json", target / "app/release_notes.json")
    for path in required:
        need(path.is_file(), f"生成应用缺少必要文件：{path.relative_to(target)}")
    for folder in ("app", "scripts", "tests"):
        for path in sorted((target / folder).rglob("*.py")):
            relative = path.relative_to(target)
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(relative))
            except (SyntaxError, UnicodeError) as exc:
                raise RuntimeError(f"生成应用 Python 语法错误：{relative}: {exc}") from None
            # Resolve absolute project-local imports in runtime, scripts and tests.
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [entry.name for entry in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    names = [node.module] if node.module else []
                for name in names:
                    if name.startswith(("app.", "app_modules.", "scripts.", "deploy.macci.", "deploy.macmini.")):
                        module = target.joinpath(*name.split("."))
                        need(module.with_suffix(".py").is_file() or (module / "__init__.py").is_file(),
                             f"生成应用缺少本地模块：{relative} -> {name}")
                if folder != "app" or not isinstance(node, ast.ImportFrom) or node.level == 0:
                    continue
                package = path.parent
                for _ in range(node.level - 1):
                    package = package.parent
                if node.module:
                    module = package.joinpath(*node.module.split("."))
                    need(module.with_suffix(".py").is_file() or (module / "__init__.py").is_file(),
                         f"生成应用缺少本地模块：{relative} -> {node.module}")
                else:
                    for item in node.names:
                        module = package / item.name
                        need(module.with_suffix(".py").is_file() or (module / "__init__.py").is_file(),
                             f"生成应用缺少本地模块：{relative} -> {item.name}")
    print("生成应用静态检查通过：必要文件、Python 语法与本地导入", flush=True)


def seed(source, remote, target, repository, title, domain, port, label, *, github_login=False):
    refs = git(source, "ls-remote", remote, github_login=github_login)
    if refs:
        git(source, "clone", "--branch", "main", remote, target, github_login=github_login)
    else:
        git(source, "clone", remote, target, github_login=github_login)
        git(target, "symbolic-ref", "HEAD", "refs/heads/main")
        copy_foundation(source, target, repository, title, domain, port, label)
        validate_generated_application(target)
        git(target, "add", ".")
        git(target, "-c", "user.name=App Init", "-c", "user.email=app-init@localhost",
            "commit", "--no-gpg-sign", "-m", "Initialize application foundation")
        if git(source, "ls-remote", remote, github_login=github_login):
            raise RuntimeError("仓库在初始化期间出现提交，请检查后重试")
        git(target, "push", "-u", "origin", "main", github_login=github_login)
        # Preview is the tested integration branch for app development. The
        # first commit is shared with main until an app PR is merged.
        git(target, "push", "origin", "main:refs/heads/preview", github_login=github_login)
    return json.loads((target / ".app-init.json").read_text(encoding="utf-8"))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def forge_remote(repository):
    """Return the provider's Git remote URL for a repository."""
    if _forge_provider() == "gitea":
        parsed = urlsplit(_forge_api_base())
        return f"{parsed.scheme}://{parsed.netloc}/{repository}.git"
    return f"https://github.com/{repository}.git"


def forge_web(repository):
    if _forge_provider() == "gitea":
        parsed = urlsplit(_forge_api_base())
        return f"{parsed.scheme}://{parsed.netloc}/{repository}"
    return f"https://github.com/{repository}"


def forge_api(method, path, token, data=None, *, allow_missing=False):
    """Call the configured forge API directly (no GitHub proxy for Gitea)."""
    url = _forge_api_base() + path
    headers = {"Accept": "application/json", "Authorization": "token " + token}
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = Request(url, data=body, headers=headers, method=method)
    try:
        with build_opener(ProxyHandler({})).open(req, timeout=20) as reply:
            raw = reply.read()
            return json.loads(raw) if raw else {}
    except HTTPError:
        if allow_missing:
            return None
        raise


def forge_provider_identity(token):
    data = forge_api("GET", "/user", token)
    login = data.get("login") if isinstance(data, dict) else None
    need(isinstance(login, str) and login, "无法读取代码平台当前账号")
    return login


def ensure_forge_repository(repository, token):
    """Create a Gitea repository when the one-click target does not exist yet."""
    if _forge_provider() != "gitea":
        return
    existing = forge_api("GET", "/repos/" + repository, token, allow_missing=True)
    if existing is not None:
        return
    owner, name = repository.split("/", 1)
    identity = forge_api("GET", "/user", token)
    login = identity.get("login") if isinstance(identity, dict) else None
    need(isinstance(login, str) and login, "无法读取代码平台当前账号")
    if login.lower() == owner.lower():
        endpoint = "/user/repos"
    else:
        owner_info = forge_api("GET", "/users/" + owner, token, allow_missing=True)
        if owner_info is None:
            raise RuntimeError(
                f"代码平台账号/组织 {owner} 不存在：请检查仓库地址是否为 {login}/{name}")
        if isinstance(owner_info, dict) and owner_info.get("is_organization"):
            endpoint = f"/orgs/{owner}/repos"
        elif identity.get("is_admin"):
            endpoint = f"/admin/users/{owner}/repos"
        else:
            raise RuntimeError(
                f"当前 Token 账号 {login} 无权在 {owner} 下创建仓库；请使用该账号/组织有权限的 Token")
    try:
        forge_api("POST", endpoint, token, {
            "name": name, "private": True, "auto_init": False,
            "default_branch": "main", "description": "应用基座初始化",
        })
    except HTTPError as error:
        raise RuntimeError(
            f"无法创建代码平台仓库 {repository}（HTTP {error.code}）；请检查仓库 owner、权限和 Token") from None
    print(f"已创建代码平台仓库 {repository}", flush=True)


def forge_issue_url(repository, number):
    return f"{forge_web(repository)}/issues/{number}"


def request(method, url, *, token=None, data=None, headers=None):
    request_headers = {"User-Agent": "application-initializer", **(headers or {})}
    if token:
        request_headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        request_headers["Content-Type"] = "application/json"
    req = Request(url, data=json.dumps(data).encode() if data is not None else None,
                  headers=request_headers, method=method)
    try:
        handlers = [NoRedirect()]
        if urlsplit(url).hostname == "api.github.com":
            github_request_route(req)
            handlers.append(ProxyHandler({}))
        with build_opener(*handlers).open(req, timeout=8) as response:
            return json.load(response), response.headers
    except HTTPError as exc:
        raise RuntimeError(f"{method} {url} 返回 HTTP {exc.code}") from None


def cloudflare(config, method, path, data=None):
    url = "https://api.cloudflare.com/client/v4" + path
    attempts = 3 if method.upper() == "GET" else 1
    for attempt in range(attempts):
        try:
            payload, _ = request(method, url, token=config["api_token"], data=data)
            break
        except URLError as error:
            if attempt + 1 == attempts:
                reason = type(error.reason).__name__
                raise RuntimeError(
                    f"Cloudflare {method.upper()} transport failed after {attempts} attempt(s) ({reason})"
                ) from None
            time.sleep(0.5 * (2 ** attempt))
    need(payload["success"], f"Cloudflare 请求失败：{method} {path}")
    return payload["result"]


def map_domain(config, domain, port, *, apply=False):
    if not apply:
        return _map_domain(config, domain, port, apply=False)
    resource_root = app_init_resource_root(Path.home())
    with shared_resource_lock(resource_root / "cloudflare-tunnel.lock"):
        return _map_domain(config, domain, port, apply=True)


def _map_domain(config, domain, port, *, apply=False):
    zone = config["zone_id"]
    tunnel = config["tunnel_id"]
    tunnel_path = f"/accounts/{config['account_id']}/cfd_tunnel/{tunnel}/configurations"
    dns_path = f"/zones/{zone}/dns_records"
    alias = f"{tunnel}.cfargotunnel.com"
    service = f"http://127.0.0.1:{port}"
    records = cloudflare(config, "GET", f"{dns_path}?{urlencode({'name': domain})}")
    need(isinstance(records, list), "Cloudflare DNS 响应格式不正确")
    need(not records or (len(records) == 1 and records[0].get("type") == "CNAME"
                         and records[0].get("content", "").rstrip(".") == alias and records[0].get("proxied")),
         f"{domain} 的 DNS 记录已指向其他服务")
    remote = cloudflare(config, "GET", tunnel_path)["config"]
    ingress = remote.get("ingress", [])
    need(ingress and not ingress[-1].get("hostname") and not ingress[-1].get("path"), "Tunnel 缺少最终兜底规则")
    assigned = [rule for rule in ingress if rule.get("hostname") == domain]
    if assigned:
        need(len(assigned) == 1 and assigned[0].get("service") == service and not assigned[0].get("path"),
             f"{domain} 已映射到其他回源")
    ingress_created = not assigned
    dns_created = not records
    if apply and ingress_created:
        cloudflare(config, "PUT", tunnel_path, {"config": {
            **remote, "ingress": [{"hostname": domain, "service": service}, *ingress],
        }})
    if apply and dns_created:
        cloudflare(config, "POST", dns_path, {"type": "CNAME", "name": domain, "content": alias, "proxied": True})
    return {"dns_created": dns_created, "ingress_created": ingress_created}


def private_json(path):
    need(not path.is_symlink() and path.stat().st_uid == os.getuid()
         and not stat.S_IMODE(path.stat().st_mode) & 0o077, f"配置文件必须由当前用户持有且权限为 600：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def existing_admin_credentials():
    """Read credentials for an existing-install resume without exposing secrets."""
    username = os.getenv("APP_INIT_USERNAME", "").strip()
    if not username:
        username = input("已有管理员用户名：").strip()
    need(0 < len(username) <= 128, "已有管理员用户名不能为空")

    credential_file = os.getenv("APP_INIT_PASSWORD_FILE", "").strip()
    if credential_file:
        path = Path(credential_file).expanduser()
        try:
            info = path.lstat()
        except OSError:
            raise RuntimeError("管理员凭据文件不可用") from None
        need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
             and info.st_nlink == 1 and not stat.S_IMODE(info.st_mode) & 0o077
             and info.st_size <= 512, "管理员凭据文件必须是当前用户持有的私有普通文件")
        try:
            password = path.read_text(encoding="ascii").rstrip("\r\n")
        except (OSError, UnicodeError):
            raise RuntimeError("管理员凭据文件不可读取") from None
    else:
        password = getpass("已有管理员密码（隐藏输入）：")
    need(12 <= len(password) <= 256, "已有管理员密码长度无效")
    return username, password


def load_cloudflare_config(path):
    existing = path.exists() or path.is_symlink()
    if existing:
        config = private_json(path)
    else:
        config = {
            "account_id": input("Cloudflare 账户 ID：").strip(),
            "zone_id": input("Cloudflare 区域 ID：").strip(),
            "tunnel_id": input("这台 Mac 的 Cloudflare 隧道 ID：").strip(),
            "api_token": getpass("Cloudflare API 令牌（隐藏输入）：").strip(),
        }
    patterns = {
        "account_id": r"[0-9a-f]{32}",
        "zone_id": r"[0-9a-f]{32}",
        "tunnel_id": r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
        "api_token": r"[A-Za-z0-9_-]+",
    }
    for key, pattern in patterns.items():
        value = config.get(key)
        need(isinstance(value, str) and re.fullmatch(pattern, value), f"Cloudflare {key} 格式不正确")
    if not existing:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(config, out, indent=2)
            out.write("\n")
    return config


def shell_config(path, values):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as out:
        for key, value in values.items():
            out.write(f"{key}={shlex.quote(value)}\n")


def pg_bin():
    binary = shutil.which("initdb")
    candidates = [Path(binary).parent] if binary else []
    for prefix in (Path("/opt/homebrew/opt"), Path("/usr/local/opt")):
        candidates += [path / "bin" for path in sorted(prefix.glob("postgresql*"), reverse=True)]
    for path in candidates:
        if all(os.access(path / command, os.X_OK) for command in ("initdb", "postgres", "pg_isready")):
            return path
    raise RuntimeError("找不到 PostgreSQL 的 initdb、postgres 或 pg_isready")


def check_dependencies(install):
    formulas = []
    node_check = (
        'let [a,b]=process.versions.node.split(".").map(Number);'
        'process.exit(((a===20&&b>=19)||(a===22&&b>=12)||a>=24)?0:1)'
    )
    node = shutil.which("node", path=SERVICE_PATH)
    if not node or not shutil.which("npm", path=SERVICE_PATH) or subprocess.run([node, "-e", node_check]).returncode:
        formulas.append("node")
    try:
        pg_bin()
    except RuntimeError:
        formulas.append("postgresql@17")
    if formulas:
        command = ["brew", "install", *formulas]
        need(install, "缺少兼容的依赖，请用 --install-deps 重试，或运行 " + shlex.join(command))
        need(shutil.which("brew"), "请先安装 Homebrew，然后重试 --install-deps")
        subprocess.run(command, check=True)
        check_dependencies(install=False)


LAUNCH_DAEMONS = Path("/Library/LaunchDaemons")


def run_sudo(args, *, capture=False, noninteractive=False, timeout=None):
    """Legacy administrator path uses only terminal authentication or a status probe."""
    options = {"capture_output": True} if capture else {}
    if timeout is not None:
        options["timeout"] = timeout
    if noninteractive:
        return subprocess.run(["/usr/bin/sudo", "-n", *args], text=True,
                              check=False, **options)
    return subprocess.run(["sudo", *args], text=True, check=False, **options)


def install_job(root, label, args, *, interval=None, keepalive=False, watch=None, track="main", port=None):
    plist = LAUNCH_DAEMONS / f"{label}.plist"
    legacy_preview = None
    payload = {
        "Label": label, "ProgramArguments": [str(arg) for arg in args],
        "UserName": pwd.getpwuid(os.getuid()).pw_name, "WorkingDirectory": str(root), "RunAtLoad": True,
        "StandardOutPath": str(root / "logs" / f"{label}.out"),
        "StandardErrorPath": str(root / "logs" / f"{label}.err"),
        "EnvironmentVariables": {
            "HOME": str(Path.home()), "PATH": SERVICE_PATH,
            "APP_INIT_SYSTEM_SERVICE": "1",
            "GIT_SSH_COMMAND": "ssh -o BatchMode=yes",
        },
    }
    if track != "main":
        payload["EnvironmentVariables"]["TRACK_BRANCH"] = track
    if keepalive:
        payload["KeepAlive"] = True
        payload["ThrottleInterval"] = 10
    if interval:
        payload["StartInterval"] = interval
    if watch:
        payload["WatchPaths"] = [str(watch)]
    if port is not None:
        need(track == "preview" and type(port) is int and 18000 <= port < 29000,
             "应用 Preview 端口配置无效")
        legacy_preview = plistlib.dumps(payload)
        payload["EnvironmentVariables"]["APP_INIT_PORT"] = str(port)
    legacy = plistlib.dumps(payload)
    if label.endswith(".db"):
        payload["EnvironmentVariables"]["LC_ALL"] = "C"
    expected = plistlib.dumps(payload)
    write_plist = True
    if plist.exists():
        current = plist.read_bytes()
        allowed = (legacy, expected) if legacy_preview is None else (legacy, expected, legacy_preview)
        need(current in allowed, f"已存在不同内容的服务配置：{plist.name}")
        write_plist = current != expected
        active = subprocess.run(["/bin/launchctl", "print", f"system/{label}"],
                                capture_output=True, timeout=15)
        if active.returncode == 0:
            if not write_plist:
                return
            installed = run_sudo(["launchctl", "bootout", f"system/{label}"])
            need(installed.returncode == 0, "无法停止旧服务")
    if write_plist:
        with TemporaryDirectory() as directory:
            temporary = Path(directory) / "job.plist"
            temporary.write_bytes(expected)
            installed = run_sudo(["install", "-o", "root", "-g", "wheel", "-m", "644",
                                  str(temporary), str(plist)])
            need(installed.returncode == 0, "无法安装系统服务配置")
    bootstrapped = run_sudo(["launchctl", "bootstrap", "system", str(plist)])
    need(bootstrapped.returncode == 0, "无法注册系统服务")


def wait_for(description, check, timeout=120, *, error_log=None):
    print(f"正在验证{description}（最长 {timeout} 秒）…", flush=True)
    end = time.monotonic() + timeout
    next_update = time.monotonic() + 15
    last_error = ""
    while time.monotonic() < end:
        try:
            if check():
                print(f"通过：{description}", flush=True)
                return
            last_error = ""
        except (OSError, RuntimeError, ValueError) as exc:
            last_error = f"（{exc}）"
        if time.monotonic() >= next_update:
            print(f"仍在等待{description}{last_error}…", flush=True)
            next_update = time.monotonic() + 15
        time.sleep(2)
    detail = f"；请运行 tail -n 40 {shlex.quote(str(error_log))}" if error_log else "，请检查应用目录下的 logs"
    raise RuntimeError(f"{description}未通过{last_error}{detail}")


def version_matches(origin, sha):
    version, _ = request("GET", f"{origin}/api/version")
    return version.get("running_sha") == sha


def public_curl_resolve(url):
    """Resolve a new public hostname independently of the system DNS cache."""
    match = re.match(r"https://([^/]+)/", url)
    if not match:
        return []
    host = match.group(1).split(":")[0]
    try:
        answer = subprocess.run(["/usr/bin/dig", "+short", "@1.1.1.1", host],
                                text=True, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    for line in answer.stdout.splitlines():
        value = line.strip()
        if re.fullmatch(r"[0-9.]+", value):
            return ["--resolve", f"{host}:443:{value}"]
    return []


def public_request(method, url, *, data=None, headers=None):
    # Use the Mac's curl TLS stack. Keep credentials out of process arguments.
    with TemporaryDirectory() as directory:
        head = Path(directory) / "response-headers"
        outgoing = Path(directory) / "request-headers"
        fields = {"Content-Type": "application/json", **(headers or {})}
        need(all("\r" not in v and "\n" not in v for v in fields.values()), "请求头格式异常")
        outgoing.write_text("".join(f"{k}: {v}\n" for k, v in fields.items()))
        cmd = ["/usr/bin/curl", "--disable", "--silent", "--proto", "=https", "--max-time", "30",
               "--retry", "3", "--retry-delay", "1", "--retry-all-errors",
               "--noproxy", "*", "--dump-header", str(head), "--header", "@" + str(outgoing),
               *public_curl_resolve(url), "--request", method]
        if data is not None:
            cmd += ["--data-binary", "@-"]
        response = subprocess.run([*cmd, url], input=json.dumps(data).encode() if data is not None else b"",
                                  capture_output=True)
        need(response.returncode == 0, f"{url} 连接失败，curl 错误码 {response.returncode}")
        block = head.read_bytes().replace(b"\r\n", b"\n").strip().split(b"\n\n")[-1]
        status, _, raw_headers = block.partition(b"\n")
        code = int(status.split()[1])
        need(200 <= code < 300, f"{url} 返回 HTTP {code}")
        try:
            return json.loads(response.stdout), BytesHeaderParser().parsebytes(raw_headers)
        except (ValueError, UnicodeError):
            raise RuntimeError(f"{url} 返回内容无法解析为 JSON") from None


def verify_login(origin, username, password):
    from http.cookies import SimpleCookie

    headers = {"Origin": origin}
    result, response_headers = public_request("POST", f"{origin}/api/login",
                                       data={"username": username, "password": password}, headers=headers)
    need(result.get("authenticated") is True, "公网登录未通过")
    cookies = SimpleCookie()
    for value in response_headers.get_all("Set-Cookie", []):
        cookies.load(value)
    cookies = {key: cookie for key, cookie in cookies.items() if key == "webapp_session"}
    need(cookies and all(cookie["secure"] and cookie["httponly"] for cookie in cookies.values()), "公网 Cookie 属性不正确")
    headers["Cookie"] = "; ".join(f"{name}={cookie.value}" for name, cookie in cookies.items())
    session, _ = public_request("GET", f"{origin}/api/session", headers=headers)
    need(session.get("username") == username, "公网会话恢复未通过")
    headers["X-CSRF-Token"] = session["csrf_token"]
    return headers


def verify_feedback(root, origin, headers, repository, token):
    receipt = root / "logs" / "init-feedback-id"
    if receipt.exists():
        feedback_id = int(receipt.read_text(encoding="utf-8"))
    else:
        result, _ = public_request("POST", f"{origin}/api/v1/feedback", headers=headers, data={
            "category": "acceptance", "message": "应用初始化验收：检查代码平台 Issues 同步。",
        })
        feedback_id = result["id"]
        receipt.write_text(str(feedback_id), encoding="utf-8")

    synced = None

    def check():
        nonlocal synced
        records, _ = public_request("GET", f"{origin}/api/v1/feedback", headers=headers)
        for record in records:
            if record["id"] == feedback_id and record["status"] == "synced":
                synced = record["github_issue_number"]
                return type(synced) is int and synced > 0
        return False

    wait_for("代码平台反馈同步", check)
    path = f"/repos/{repository}/issues/{synced}"
    if _forge_provider() == "gitea":
        issue = forge_api("GET", path, token)
    else:
        issue, _ = request("GET", "https://api.github.com" + path, token=token)
    expected = [f"Source: {urlsplit(origin).hostname} admin feedback",
                f"Internal feedback ID: {feedback_id}", "Category: acceptance"]
    need(isinstance(issue, dict) and not issue.get("pull_request")
         and type(issue.get("number")) is int and issue["number"] == synced
         and isinstance(issue.get("body"), str) and issue["body"].splitlines()[:3] == expected,
         "目标仓库 Issue 与应用来源或反馈 ID 不一致")
    return forge_issue_url(repository, synced)


def deploy(root, meta, password, username, token, config, *, track="main", hostops=None):
    port, label, domain = meta["port"], meta["label"], meta["domain"]
    need(track in ("main", "preview"), "不支持的部署分支")
    need(git(root, "branch", "--show-current") == track, f"本地应用必须位于 {track} 分支")
    need(not git(root, "status", "--porcelain", "--untracked-files=no"), "本地应用含未提交的修改")
    if hostops is not None:
        _verify_hostops_deployment_plan(meta, track, hostops)

    def register_service(role, args, **options):
        service_label = f"{label}.{role}"
        if hostops is None:
            install_job(root, service_label, args, track=track, **options)
        else:
            _install_hostops_service(meta, track, hostops, role)
        record_app_resource(root, meta, "launchd", {"label": service_label, "environment": track})

    sys.path.insert(0, str(APP_INIT_DIR))
    try:
        import port_reservation
        resource_root = app_init_resource_root(Path.home())
        owner = label.removesuffix(".preview") if track == "preview" else label
        try:
            port_reservation.reserve(resource_root, port, owner, track)
        except port_reservation.PortError as error:
            raise RuntimeError(f"{track} 端口无法安全预留：{error}") from None
    finally:
        sys.path.pop(0)
    record_app_resource(root, meta, "port", {"port": port, "label": owner, "environment": track})
    postgres = pg_bin()
    env = {**os.environ, "APP_INIT_SYSTEM_SERVICE": "1", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes",
           "GIT_TERMINAL_PROMPT": "0", "TRACK_BRANCH": track}
    if track == "preview":
        need(18000 <= port < 29000, "应用 Preview 端口配置无效")
        env["APP_INIT_PORT"] = str(port)
    env.pop("SSH_AUTH_SOCK", None)
    if _forge_provider() == "gitea":
        env["NO_PROXY"] = "localhost,127.0.0.1,::1"
        env["no_proxy"] = "localhost,127.0.0.1,::1"
    access = subprocess.run(["git", "-C", root, "ls-remote", "origin", f"refs/heads/{track}"],
                            env=env, capture_output=True, text=True)
    need(access.returncode == 0 and access.stdout,
         f"后台无法拉取 {track}，请检查仓库读权限和代理。HTTPS 模式的仓库令牌需要 Contents 读取权限")
    domain_probe = map_domain(config, domain, port)
    dns_identity = {"hostname": domain, "zone_id": config.get("zone_id"),
                    "tunnel_id": config.get("tunnel_id"),
                    "target": f"{config.get('tunnel_id')}.cfargotunnel.com"}
    ingress_identity = {"hostname": domain, "service": f"http://127.0.0.1:{port}",
                        "account_id": config.get("account_id"), "tunnel_id": config.get("tunnel_id")}
    if not domain_probe.get("dns_created") and app_resource_state(root, meta, "cloudflare_dns", dns_identity) == "planned":
        record_app_resource(root, meta, "cloudflare_dns", dns_identity, "preserved", "external")
    if not domain_probe.get("ingress_created") and app_resource_state(
            root, meta, "cloudflare_ingress", ingress_identity) == "planned":
        record_app_resource(root, meta, "cloudflare_ingress", ingress_identity, "preserved", "external")
    repository = meta["repository"]
    if _forge_provider() == "gitea":
        forge_api("GET", "/repos/" + repository + "/issues?limit=1", token)
    else:
        request("GET", f"https://api.github.com/repos/{repository}/issues?per_page=1", token=token)
    logs = root / "logs"
    logs.mkdir(exist_ok=True)
    # Use an independent Unix socket directory with a short path.
    socket_dir = Path("/private/tmp") / label
    cluster = root / ".postgres"
    if not (cluster / "PG_VERSION").is_file():
        subprocess.run([postgres / "initdb", "-D", cluster, "-A", "trust", "-U", "app_owner"], check=True)
    if not socket_dir.exists():
        socket_dir.mkdir(mode=0o700)
    need(not socket_dir.is_symlink() and socket_dir.stat().st_uid == os.getuid()
         and not stat.S_IMODE(socket_dir.stat().st_mode) & 0o077, "数据库 socket 目录不安全")

    # macOS clears its temporary directory on boot. Recreate the private socket
    # directory from the database job, before starting the foreground server.
    start_db = [
        "/bin/bash", "-c",
        'umask 077; mkdir -p "$1" && exec "$2" -D "$3" -h "" -k "$1"',
        "app-init-postgres", socket_dir, postgres / "postgres", cluster,
    ]
    if hostops is None:
        print("正在注册数据库系统服务。如出现 sudo 的 Password:，请输入当前 Mac 管理员的登录密码。", flush=True)
    register_service("db", start_db, keepalive=True)
    wait_for("数据库启动", lambda: subprocess.run(
        [postgres / "pg_isready", "-h", socket_dir, "-U", "app_owner", "-d", "postgres"], capture_output=True,
    ).returncode == 0, error_log=logs / f"{label}.db.err")

    if not (root / ".env").exists():
        salt = os.urandom(16)
        rounds = 310_000
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
        shell_config(root / ".env", {
            "DATABASE_URL": f"postgresql+psycopg://app_owner@/postgres?{urlencode({'host': str(socket_dir)})}",
            "APP_ADMIN_USERNAME": username,
            "APP_ADMIN_PASSWORD_HASH": f"pbkdf2_sha256${rounds}${salt.hex()}${digest.hex()}",
            "APP_PUBLIC_ORIGIN": f"https://{domain}", "APP_COOKIE_SECURE": "true",
            "APP_ALLOW_LOCAL_DEV": "false", "APP_GITHUB_FEEDBACK_TOKEN": token,
            "APP_FORGE_PROVIDER": _forge_provider(),
            "APP_FORGE_BASE_URL": _forge_api_base(),
            "APP_FORGE_TOKEN": token,
        })

    settings = root / ".env"
    need(not settings.is_symlink() and settings.stat().st_uid == os.getuid()
         and not stat.S_IMODE(settings.stat().st_mode) & 0o077, "应用 .env 文件必须由当前用户持有且权限为 600")
    current_settings = {}
    for line in settings.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            current_settings[key] = value.strip().strip("\"'")
    need(current_settings.get("APP_PUBLIC_ORIGIN") == f"https://{domain}",
         "已有 .env 的应用域名与本次初始化不一致；未覆盖现有凭据或数据")
    need(current_settings.get("APP_FORGE_PROVIDER", _forge_provider()) == _forge_provider()
         and current_settings.get("APP_FORGE_BASE_URL", _forge_api_base()) == _forge_api_base(),
         "已有 .env 的代码平台与本次初始化不一致；需要人工核对后迁移")
    manager = root / "deploy/macmini/manage.sh"
    if not (root / "frontend/dist/index.html").exists():
        venv = root / ".venv"
        if not os.access(venv / "bin/python", os.X_OK):
            subprocess.run([sys.executable, "-m", "venv", venv], check=True)
        subprocess.run(["bash", manager, "prepare"], env=env, check=True)
    register_service("web", ["/bin/bash", manager, "serve"], keepalive=True,
                     port=port if track == "preview" else None)
    sha = git(root, "rev-parse", "HEAD")
    wait_for("本机服务", lambda: version_matches(f"http://127.0.0.1:{port}", sha))
    subprocess.run(["bash", manager, "verify"], env=env, check=True)
    signal = logs / "update-request"
    signal.touch(exist_ok=True)
    register_service("updater", ["/bin/bash", manager, "update"], interval=300, watch=signal,
                     port=port if track == "preview" else None)
    register_service("feedback", ["/bin/bash", manager, "feedback"], interval=60,
                     port=port if track == "preview" else None)
    mapping = map_domain(config, domain, port, apply=True)
    if mapping.get("dns_created"):
        record_app_resource(root, meta, "cloudflare_dns", dns_identity)
    if mapping.get("ingress_created"):
        record_app_resource(root, meta, "cloudflare_ingress", ingress_identity)
    verify_public(root, domain, sha, username, password, repository, token)


def verify_public(root, domain, sha, username, password, repository, token):
    origin = f"https://{domain}"

    def check_sha():
        version, _ = public_request("GET", f"{origin}/api/version")
        actual = version.get("running_sha") if isinstance(version, dict) else None
        observed = actual if isinstance(actual, str) and re.fullmatch("[a-f0-9]{40}", actual) else "缺少有效 SHA"
        need(observed == sha, f"期望 {sha}，公网返回 {observed}")
        return True

    wait_for("公网 SHA 核对", check_sha)
    headers = verify_login(origin, username, password)
    try:
        issue = verify_feedback(root, origin, headers, repository, token)
    finally:
        # Logout is best-effort; a slow first authenticated request must not
        # turn a fully verified installation into a failed initialization.
        try:
            public_request("POST", f"{origin}/api/logout", data={}, headers=headers)
        except RuntimeError:
            pass
    print(f"PASS {origin} 登录、会话与运行 SHA {sha}；反馈验收 {issue}", flush=True)


@contextmanager
def initialization_lock(path):
    import fcntl

    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("另一项应用初始化正在执行") from None
        yield


def application_lock_path(apps, repository):
    identity = hashlib.sha256(repository.lower().encode("utf-8")).hexdigest()[:16]
    return Path(apps) / f".init-{identity}.lock"


@contextmanager
def shared_resource_lock(path):
    """Serialize mutations to one shared host resource across app-init processes."""
    import fcntl

    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent_info = path.parent.lstat()
    need(stat.S_ISDIR(parent_info.st_mode) and parent_info.st_uid == os.getuid()
         and not stat.S_IMODE(parent_info.st_mode) & 0o077,
         "共享资源锁目录权限或文件类型不安全")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(fd)
        need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
             and not stat.S_IMODE(info.st_mode) & 0o077,
             "共享资源锁权限或文件类型不安全")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def find_port(start):
    for port in range(start, 29000):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("没有可用的应用端口")


def registered_application_ports(home, repository=None):
    occupied = set()
    for apps_root in (Path(home) / "Projects" / "app-init", Path(home) / "Applications" / "app-init"):
        if not apps_root.is_dir():
            continue
        for metadata_path in apps_root.glob("*/.app-init.json"):
            try:
                owner = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(owner, dict) or owner.get("repository") == repository:
                continue
            if type(owner.get("port")) is int:
                occupied.add(owner["port"])
            for environment in (owner.get("environments") or {}).values():
                if isinstance(environment, dict) and type(environment.get("port")) is int:
                    occupied.add(environment["port"])
    return occupied


def app_init_resource_root(home):
    return Path(home) / "Projects" / "app-init" / ".host-resources"


def _resource_manifest_root(root, meta):
    root = Path(root)
    if meta.get("environment") == "preview" and root.name.endswith("-preview"):
        return root.with_name(root.name[:-len("-preview")])
    return root


def record_app_resource(root, meta, kind, identity, state="present", disposition=None):
    """Persist actual app-init side effects in the shared app resource registry."""
    sys.path.insert(0, str(APP_INIT_DIR))
    try:
        import application_resources
        manifest_root = _resource_manifest_root(root, meta)
        if not application_resources.manifest_path(manifest_root).is_file():
            return None
        return application_resources.record(manifest_root, resource=identity, kind=kind,
                                             resource_state=state, disposition=disposition)
    finally:
        sys.path.pop(0)


def app_resource_state(root, meta, kind, identity):
    sys.path.insert(0, str(APP_INIT_DIR))
    try:
        import application_resources
        data = application_resources.load_manifest(_resource_manifest_root(root, meta))
        row = next((item for item in data["resources"]
                    if item["kind"] == kind and item["identity"] == identity), None)
        return row.get("state") if row else None
    finally:
        sys.path.pop(0)


def initialize_app_resource_manifest(root, meta, preview_meta, config):
    sys.path.insert(0, str(APP_INIT_DIR))
    try:
        import application_resources
        preview_meta = dict(preview_meta, root=str(preview_checkout_directory(root)))
        return application_resources.create_manifest(
            root, meta, provider=_forge_provider(), preview_meta=preview_meta,
            cloudflare={key: config.get(key) for key in ("account_id", "zone_id", "tunnel_id")} if config else {})
    finally:
        sys.path.pop(0)


def revise_app_resource_ports(root, main_port, preview_port):
    sys.path.insert(0, str(APP_INIT_DIR))
    try:
        import application_resources
        return application_resources.revise_planned_environment_ports(root, main_port, preview_port)
    finally:
        sys.path.pop(0)


def find_environment_ports(start, *, home=None, repository=None, resource_root=None, label=None):
    """Find a free main/preview port pair while preserving the established gap."""
    from dual_environment import PORT_GAP
    registered = registered_application_ports(home or Path.home(), repository)
    if resource_root is not None:
        from port_reservation import inventory
        registered.update(int(item["port"]) for item in inventory(resource_root)
                          if type(item.get("port")) is int and item.get("app") != label)
    for port in range(start, 26000):
        if (port not in registered and port + PORT_GAP not in registered
                and probe_port(port) == "free" and probe_port(port + PORT_GAP) == "free"):
            return port, port + PORT_GAP
    raise RuntimeError("没有可用的 Main/Preview 端口对")


def reserve_environment_ports(home, repository, label, port, preview_port):
    """Atomically reserve both ports using the existing host reservation registry."""
    from port_reservation import PortError, release, reserve

    resource_root = app_init_resource_root(home)
    created = []
    try:
        for value, environment in ((port, "main"), (preview_port, "preview")):
            before = resource_root / "port-reservations" / f"{value}.json"
            existed = before.exists()
            reserve(resource_root, value, label, environment)
            if not existed:
                created.append(value)
    except PortError as error:
        for value in created:
            release(resource_root, value, label)
        raise RuntimeError(f"端口对预留失败，请重新检查 Main/Preview 端口：{error}") from None
    return resource_root


def reserve_main_port(home, label, port):
    """Reserve the formal port only. A single-runtime app does not take a Preview port."""
    from port_reservation import PortError, reserve

    try:
        reserve(app_init_resource_root(home), port, label, "main")
    except PortError as error:
        raise RuntimeError(f"Main 端口预留失败：{error}") from None


def select_and_reserve_environment_ports(home, repository, label, start, config, domain, *, before_reserve=None):
    from port_reservation import release

    resource_root = app_init_resource_root(home)
    cursor = start
    while cursor < 26000:
        port, preview_port = find_environment_ports(
            cursor, home=home, repository=repository, resource_root=resource_root, label=label)
        # Persist this exact candidate before creating its reservation entries;
        # if a competing app wins the race, the next candidate is journaled first.
        if before_reserve is not None:
            before_reserve(port, preview_port)
        try:
            reserve_environment_ports(home, repository, label, port, preview_port)
        except RuntimeError:
            cursor = port + 1
            continue
        try:
            map_domain(config, domain, port)
            map_domain(config, preview_domain(domain), preview_port)
        except Exception:
            release(resource_root, port, label, environment="main")
            release(resource_root, preview_port, label, environment="preview")
            raise
        return port, preview_port
    raise RuntimeError("无法原子保留 Main/Preview 端口对")


def preview_checkout_directory(root):
    return root.with_name(root.name + "-preview")


def prepare_preview_checkout(root, remote, *, github_login=False, token=None):
    """Create or validate the isolated checkout tracking this app's Preview ref."""
    preview_root = preview_checkout_directory(root)
    if preview_root.exists():
        need(not preview_root.is_symlink() and preview_root.is_dir(), "Preview 目录不是安全的普通目录")
        need(git(preview_root, "remote", "get-url", "origin") == remote, "Preview 仓库地址不匹配")
        need(git(preview_root, "branch", "--show-current") == "preview", "Preview 工作区分支不是 preview")
        need(not git(preview_root, "status", "--porcelain", "--untracked-files=no"),
             "Preview 工作区含有未提交的跟踪文件；保留现状并检查后重试")
        # A prior initialization may have stopped after creating this checkout.
        # Reconcile only by fast-forward so recovery never discards local work.
        git(preview_root, "fetch", "--no-tags", "origin",
            "refs/heads/preview:refs/remotes/origin/preview",
            github_login=github_login, forge_token=token)
        try:
            git(preview_root, "merge-base", "--is-ancestor", "HEAD", "origin/preview")
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                "本地 Preview 分支不是远端 preview 的祖先；拒绝覆盖并保留工作区供核查") from exc
        if git(preview_root, "rev-parse", "HEAD") != git(preview_root, "rev-parse", "origin/preview"):
            git(preview_root, "merge", "--ff-only", "origin/preview")
    else:
        refs = git(root, "ls-remote", "origin", "refs/heads/preview")
        need(bool(refs), "应用仓库缺少 preview 分支；保留现状并检查仓库后重试")
        git(root.parent, "clone", "--branch", "preview", "--single-branch", remote, preview_root,
            github_login=github_login)
    main_meta = json.loads((root / ".app-init.json").read_text(encoding="utf-8"))
    preview_meta = json.loads((preview_root / ".app-init.json").read_text(encoding="utf-8"))
    need(isinstance(main_meta, dict) and isinstance(preview_meta, dict)
         and all(preview_meta.get(key) == main_meta.get(key)
                 for key in ("repository", "domain", "label", "port")),
         "Main 与 Preview 应用身份配置不一致；保留两个工作区供核查")
    return preview_root


def preview_metadata(meta):
    from dual_environment import PORT_GAP
    preview = (meta.get("environments") or {}).get("preview") or {}
    port = preview.get("port", meta["port"] + PORT_GAP)
    return dict(meta, domain=preview.get("domain", preview_domain(meta["domain"])),
                port=port, label=meta["label"] + ".preview", environment="preview")


def completed_main_checkpoint(root, meta):
    """Reuse a completed Main install only when its recorded and live SHAs agree."""
    path = Path(root) / "logs" / "app-init-progress.json"
    try:
        progress = json.loads(path.read_text(encoding="utf-8"))
        stage = progress.get("stages", {}).get("main_deployment", {})
        recorded = stage.get("detail")
        if stage.get("state") != "complete" or not re.fullmatch(r"[a-f0-9]{40}", recorded or ""):
            return None
        if git(root, "branch", "--show-current") != "main":
            return None
        if git(root, "status", "--porcelain", "--untracked-files=no"):
            return None
        if git(root, "rev-parse", "HEAD") != recorded:
            return None
        port = meta.get("port")
        if type(port) is not int or not version_matches(f"http://127.0.0.1:{port}", recorded):
            return None
        return recorded
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        return None


def deploy_application_environments(root, meta, password, username, token, config, remote,
                                    *, github_login=False, hostops=None):
    """Reconcile both isolated app environments through the existing deploy path."""
    main_sha = completed_main_checkpoint(root, meta)
    if main_sha:
        print(f"复用已验证的 Main 检查点 {main_sha}", flush=True)
    else:
        record_init_progress(root, "main_deployment", "running")
        scope = {} if hostops is None else {"hostops": hostops["main"]}
        deploy(root, meta, password, username, token, config, track="main", **scope)
        record_init_progress(root, "main_deployment", "complete", git(root, "rev-parse", "HEAD"))
    if meta.get("runtime_mode") == "single":
        return root, dict(meta, environment="main")
    preview_root = prepare_preview_checkout(root, remote, github_login=github_login, token=token)
    preview_meta = preview_metadata(meta)
    configure_github_transport(preview_root, remote)
    if _forge_provider() == "gitea":
        configure_service_git(preview_root, meta["repository"], token, "")
    elif remote == f"https://github.com/{meta['repository']}.git":
        configure_service_git(preview_root, meta["repository"], token, github_proxy_url())
    record_init_progress(root, "preview_deployment", "running")
    scope = {} if hostops is None else {"hostops": hostops["preview"]}
    deploy(preview_root, preview_meta, password, username, token, config, track="preview", **scope)
    record_init_progress(root, "preview_deployment", "complete",
                         git(preview_root, "rev-parse", "HEAD"))
    return preview_root, preview_meta


def probe_port(port):
    """Return free/in-use/unknown; never claim a conflict the host forbids."""
    import errno

    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", int(port)))
        except OSError as error:
            return "in-use" if error.errno == errno.EADDRINUSE else "unknown"
        return "free"


def preview_domain(domain):
    """Project the pre- namespace from the production domain, never reverse."""
    domain = str(domain).strip().lower().rstrip(".")
    need(re.fullmatch(DOMAIN_PATTERN, domain), "域名格式不正确")
    need(not domain.startswith(("pre-", "pre.")), "正式域名不能以 pre- 开头")
    return "pre-" + domain


def plan_initialization(home, repository, title, domain):
    """Project a new application initialization without writing anything.

    Returns the derived configuration the interactive installer would use,
    plus the conflicts observable without privileged access. Blocking
    conflicts mark resources owned by another application that the installer
    must refuse to overwrite; informational entries require review only.
    """
    repository = str(repository).strip().lower()
    need(re.fullmatch(REPO_PATTERN, repository), "仓库格式应为 owner/repo")
    domain = str(domain).strip().lower().rstrip(".")
    need(re.fullmatch(DOMAIN_PATTERN, domain), "域名格式不正确")
    need(not domain.startswith(("pre-", "pre.")), "正式域名不能以 pre- 开头")
    title = (str(title).strip() if title else repository.split("/")[1])
    need(bool(title) and len(title) <= 128, "应用显示名称不能为空")

    label = "com.appinit." + hashlib.sha256(repository.encode()).hexdigest()[:12]
    candidate_port = 18000 + int(label.rsplit(".", 1)[-1], 16) % 8000
    pre_domain = "pre-" + domain
    slug = repository.replace("/", "--")
    preferred = Path(home) / "Projects" / "app-init" / slug
    legacy = Path(home) / "Applications" / "app-init" / slug

    conflicts = []
    existing = None
    owned_ports = set()
    if preferred.exists() and legacy.exists():
        conflicts.append({"kind": "directory", "blocking": True,
                          "detail": f"新旧两处应用目录同时存在：{preferred} / {legacy}"})
    else:
        existing = preferred if preferred.exists() else (legacy if legacy.exists() else None)
        if existing is not None:
            metadata = {}
            metadata_path = existing / ".app-init.json"
            if metadata_path.is_file():
                try:
                    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    metadata = {}
                if not isinstance(metadata, dict):
                    metadata = {}
                if metadata.get("repository") == repository:
                    if type(metadata.get("port")) is int:
                        owned_ports.add(metadata["port"])
                    for row in (metadata.get("environments") or {}).values():
                        if isinstance(row, dict) and type(row.get("port")) is int:
                            owned_ports.add(row["port"])
            if metadata.get("repository") and metadata.get("repository") != repository:
                conflicts.append({"kind": "directory", "blocking": True,
                                  "detail": f"目录 {existing} 已属于 {metadata.get('repository')}，不可复用"})
            elif metadata.get("domain") and metadata.get("domain") != domain:
                conflicts.append({"kind": "domain", "blocking": True,
                                  "detail": f"目录 {existing} 已绑定域名 {metadata.get('domain')}，与输入不一致"})
    preview_directory = (existing or preferred).with_name((existing or preferred).name + "-preview")
    if preview_directory.exists():
        preview_meta_path = preview_directory / ".app-init.json"
        try:
            preview_owner = json.loads(preview_meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            preview_owner = {}
        if not isinstance(preview_owner, dict) or preview_owner.get("repository") != repository:
            conflicts.append({"kind": "directory", "blocking": True,
                              "detail": f"Preview 目录 {preview_directory} 无法确认属于目标仓库"})
    port_states = {}
    reserved_ports = {}
    app_roots = (Path(home) / "Projects" / "app-init", Path(home) / "Applications" / "app-init")
    for apps_root in app_roots:
        if apps_root.is_dir():
            for metadata_path in apps_root.glob("*/.app-init.json"):
                try:
                    owner = json.loads(metadata_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(owner, dict) and owner.get("repository") != repository:
                    for environment, details in (owner.get("environments") or {}).items():
                        if environment in ("main", "preview") and isinstance(details, dict):
                            if type(details.get("port")) is int:
                                reserved_ports[details["port"]] = owner.get("repository")
                    if type(owner.get("port")) is int:
                        reserved_ports[owner["port"]] = owner.get("repository")
    from dual_environment import PORT_GAP
    from port_reservation import reservation as port_reservation, reservation_matches
    resource_root = app_init_resource_root(home)
    for environment, port in (("main", candidate_port), ("preview", candidate_port + PORT_GAP)):
        state = probe_port(port)
        port_states[environment] = {"port": port, "status": state}
        reserved = port_reservation(resource_root, port)
        owned_reservation = reservation_matches(reserved, label, environment)
        if reserved is not None and not owned_reservation:
            conflicts.append({"kind": "port", "blocking": True,
                              "detail": f"{environment} 端口 {port} 已预留给 {reserved.get('app')}"})
        elif port in reserved_ports:
            conflicts.append({"kind": "port", "blocking": True,
                              "detail": f"{environment} 端口 {port} 已由 {reserved_ports[port]} 配置"})
        elif state == "in-use" and port not in owned_ports \
                and not owned_reservation:
            conflicts.append({"kind": "port", "blocking": True,
                              "detail": f"{environment} 端口 {port} 已被占用"})
        elif state == "unknown":
            conflicts.append({"kind": "port", "blocking": False,
                              "detail": f"{environment} 端口 {port} 无法探测，安装时重新核对"})
    return {
        "schema": 1,
        "repository": repository,
        "title": title,
        "domain": domain,
        "preview_domain": pre_domain,
        "label": label,
        "install_directory": str(existing or preferred),
        "preview_install_directory": str(preview_directory),
        "reuse_existing": existing is not None,
        "forge_provider": _forge_provider(),
        "environments": {
            "main": {"domain": domain, "port": port_states["main"]["port"],
                     "port_status": port_states["main"]["status"],
                     "database": f"{label}_main", "workspace": f"{label}-main"},
            "preview": {"domain": pre_domain, "port": port_states["preview"]["port"],
                        "port_status": port_states["preview"]["status"],
                        "database": f"{label}_preview", "workspace": f"{label}-preview"},
        },
        "services": [f"{label}.{service}" for service in ("web", "db", "updater", "feedback")]
                    + [f"{label}.preview.{service}" for service in ("web", "db", "updater", "feedback")],
        "conflicts": conflicts,
    }


def enroll_foundation_scheduler(root, meta):
    """Register an initialized app only with an already installed local scheduler."""
    source = Path.home() / ".local/share/macmini-foundation-upgrades/runtime/upgrade_scheduler.py"
    if not isinstance(meta.get("foundation"), dict) or not source.is_file() or source.is_symlink():
        print("基座自动升级调度器未接入；保留现有应用，不影响部署。", flush=True)
        return False
    try:
        if source.stat().st_uid != os.getuid() or source.stat().st_mode & 0o077:
            raise RuntimeError("Unsafe scheduler runtime")
        import application_resources
        identity = _lifecycle_identity(meta["repository"], "main")
        journal = application_resources.lifecycle_registration(root, "scheduler/main", identity)
        application_resources.record_lifecycle(root, "scheduler/main", state="registering")
        command = [sys.executable, str(source), "lifecycle", "register",
                   "--app-id", identity["app_id"], "--provider", identity["provider"],
                   "--forge-instance", identity["forge_instance"], "--repo", identity["repository"],
                   "--environment", "main", "--registration-request-id", journal["registration_request_id"],
                   "--mode", "create"]
        registered = subprocess.run(command, check=False, timeout=30, cwd=root,
                                    capture_output=True, text=True)
        if registered.returncode != 0:
            problem = json.loads(registered.stdout or "{}")
            code = problem.get("code") if isinstance(problem, dict) else None
            reason = code if code in {"identity_mismatch", "legacy_registration_conflict",
                "registration_exists", "partial_failure", "invalid_payload", "unsafe_scheduler_state",
                "idempotency_payload_mismatch"} else "unknown_response"
            print(f"scheduler lifecycle register exit={registered.returncode} code={reason}", flush=True)
            raise RuntimeError("Scheduler lifecycle registration failed")
        response = json.loads(registered.stdout)
        if (not isinstance(response, dict) or response.get("schema") != 1
                or response.get("identity") != identity
                or response.get("registration_request_id") != journal["registration_request_id"]
                or type(response.get("registration_generation")) is not int
                or response["registration_generation"] < 1
                or response.get("state") != "active"
                or response.get("authorization", {}).get("auto_merge") != "active"):
            raise RuntimeError("Scheduler lifecycle registration response identity/state mismatch")
        application_resources.record_lifecycle(root, "scheduler/main", state="active",
                                                registration_generation=response["registration_generation"])
    except (OSError, RuntimeError, subprocess.SubprocessError):
        print("基座调度登记未完成；保留初始化检查点后使用同一请求标识重试。", flush=True)
        return False
    except (ValueError, TypeError, KeyError):
        print("基座调度登记响应无效；保留初始化检查点后重试。", flush=True)
        return False
    print("已登记基座自动升级检查（仅创建草稿 PR）。", flush=True)
    record_app_resource(root, meta, "scheduler_registration", {"repository": meta["repository"]})
    return True


def _agent_project(repository):
    name = str(repository).split("/")[-1].lower()
    project = re.sub(r"[^a-z0-9-]+", "-", name).strip("-")[:40].strip("-")
    return project or "app"


def _agent_service_socket_path():
    """Return the fixed local Agent Service socket; never accept a caller path."""
    return Path("/private/var/db/base-agent/socket/service.sock")


def _ensure_env_values(path, values):
    """Append missing key=value lines without disturbing existing secrets."""
    lines = path.read_text(encoding="utf-8").splitlines()
    present = {line.split("=", 1)[0] for line in lines if "=" in line and not line.lstrip().startswith("#")}
    missing = [f"{key}={value}" for key, value in values.items() if key not in present]
    if missing:
        path.write_text("\n".join([*lines, *missing]) + "\n", encoding="utf-8")
        path.chmod(0o600)


def enroll_agent_service(root, meta, *, hostops=None):
    """Register one Preview generation in the shared Agent Service lifecycle API."""
    sys.path.insert(0, str(SOURCE))
    try:
        from deploy.agent_service.client import RequestError, request
    except ImportError:
        print("公共 Agent Service 客户端不可用；应用仍可手动运行。", flush=True)
        return "unavailable"
    finally:
        sys.path.pop(0)
    socket_path = _agent_service_socket_path()
    if not socket_path.exists():
        print("公共 Agent Service 未接入（unavailable）；应用仍可手动运行。", flush=True)
        return "unavailable"
    repository = meta["repository"]
    environment = "preview"
    project = _agent_project(repository)
    token_file = root / ".git" / "agent-service-token"
    stage = "registration journal"
    try:
        import application_resources
        identity = _lifecycle_identity(repository, environment)
        manifest_root = _resource_manifest_root(root, meta)
        ids = hostops["registration_ids"] if hostops is not None else {}
        if hostops is not None:
            stage = "HostOps agent.register preflight"
            _hostops_agent_operation(identity, hostops["generation"], hostops["delegation_file"],
                                     "register", ids["register"], plan=True)
        journal = application_resources.lifecycle_registration(
            manifest_root, "agent/preview", identity, request_id=ids.get("register"))
        # Persist the in-flight state before the remote registration call. If
        # the service commits and the reply is lost, uninstall must recover by
        # the same request UUID instead of treating this as an untouched plan.
        journal = application_resources.record_lifecycle(
            manifest_root, "agent/preview", state="registering")
        request_id = journal["registration_request_id"]
        if hostops is not None:
            stage = "HostOps agent.register"
            registration = _hostops_agent_operation(
                identity, hostops["generation"], hostops["delegation_file"], "register", request_id)
        else:
            controller_path = Path("/private/var/db/base-agent/config/controller-token")
            read = run_sudo(["cat", str(controller_path)], capture=True, noninteractive=True)
            if read.returncode != 0 or not read.stdout.strip():
                print("公共 Agent Service 登记未完成（controller credential unavailable）；保留检查点。", flush=True)
                return "not_configured"
            controller = read.stdout.strip()
            stage = "/v1/application/lifecycle/register"
            registration = request(socket_path, stage, token=controller,
                                   data={"identity": identity, "project": project,
                                         "registration_request_id": request_id})
        generation = _validate_lifecycle_response(registration, identity,
                                                  registration_request_id=request_id,
                                                  generation=hostops["generation"] if hostops else None,
                                                  expected_states={"active"})
        application_resources.record_lifecycle(manifest_root, "agent/preview", state="active",
                                                registration_generation=generation)

        # The request ID and credential are durable before the remote mutation.
        prior = application_resources.load_manifest(manifest_root).get("lifecycle", {}).get("agent/preview", {})
        operation_ids = prior.get("operation_ids", {})
        if "credential" not in operation_ids:
            token = secrets.token_urlsafe(32)
            token_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if token_file.parent.is_symlink() or not token_file.parent.is_dir():
                raise RuntimeError("Agent credential directory is unsafe")
            fd, staged = __import__("tempfile").mkstemp(prefix="agent-service-token.", dir=token_file.parent)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="ascii") as stream:
                    stream.write(token + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(staged, token_file)
            finally:
                try:
                    os.unlink(staged)
                except FileNotFoundError:
                    pass
            journal = application_resources.record_lifecycle(
                manifest_root, "agent/preview", operation="credential", operation_id=ids.get("credential"))
            credential_request_id = journal["operation_ids"]["credential"]
        else:
            credential_request_id = operation_ids["credential"]
            need(hostops is None or credential_request_id == ids["credential"],
                 "HostOps Agent 凭据操作标识与已有检查点不一致")
            try:
                info = token_file.lstat()
            except OSError:
                raise RuntimeError("Agent credential is missing for a pending lifecycle request") from None
            if not stat.S_ISREG(info.st_mode) or token_file.is_symlink() or info.st_mode & 0o077:
                raise RuntimeError("Agent credential type or permissions are unsafe")
            if info.st_uid != os.getuid():
                if hostops is not None or info.st_uid != 0:
                    raise RuntimeError("Agent credential belongs to an unexpected account")
                moved = run_sudo(["chown", f"{os.getuid()}:{os.getgid()}", str(token_file)],
                                 noninteractive=True)
                if moved.returncode != 0:
                    raise RuntimeError("Agent credential ownership could not be safely recovered")
                info = token_file.lstat()
                if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                    raise RuntimeError("Agent credential ownership recovery did not verify")
            if not token_file.is_file():
                raise RuntimeError("Agent credential is missing for a pending lifecycle request")
            token = token_file.read_text(encoding="ascii").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{20,300}", token):
                raise RuntimeError("Agent credential format is invalid")
        if hostops is not None:
            stage = "HostOps agent.credential"
            credential = _hostops_agent_operation(
                identity, generation, hostops["delegation_file"], "credential", credential_request_id,
                application_token=token)
        else:
            stage = "/v1/application/lifecycle/credential"
            credential = request(socket_path, stage, token=controller,
                                 data={"identity": identity, "registration_generation": generation,
                                       "project": project, "credential_request_id": credential_request_id,
                                       "token": token})
        _validate_lifecycle_response(credential, identity, generation=generation,
                                     expected_states=None, request_id_field="credential_request_id",
                                     request_id=credential_request_id)
        stage = "/v1/enroll"
        enrolled = request(socket_path, stage, token=token,
                           data={"repository": repository, "environment": environment})
        _validate_lifecycle_response(enrolled, identity, generation=generation,
                                     expected_states=None)
        _ensure_env_values(root / ".env", {
            "BASE_AGENT_SOCKET": str(socket_path),
            "BASE_AGENT_APP_TOKEN_FILE": str(token_file),
        })
        if meta.get("label"):
            if hostops is None:
                run_sudo(["launchctl", "kickstart", "-k", f"system/{meta['label']}.web"])
            else:
                stage = "HostOps service.restart"
                target = _hostops_service_target(repository, environment, generation)
                restart_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"https://app-init/hostops/{repository}/{request_id}/web-enroll"))
                receipt = _hostops_job_receipt("service.restart", "web", hostops["delegation_file"], restart_id, target)
                observation = receipt.get("observation", {})
                need(receipt.get("accepted") is True and observation.get("label") == f"{meta['label']}.web"
                     and observation.get("state") == "loaded", "HostOps 未确认 Preview Web 已重新加载应用凭据")
        record_app_resource(root, meta, "agent_application", {
            "project": project, "environment": environment, "repository": repository})
        record_app_resource(root, meta, "credential", {
            "path": str(token_file.resolve()), "purpose": "agent-service"})
        print(f"已登记公共 Agent Service：{project}/{environment}（可在基座页面授权实例）。", flush=True)
        return "registered"
    except (OSError, RuntimeError, UnicodeError, RequestError, ValueError, TypeError, KeyError) as error:
        reason = type(error).__name__
        if isinstance(error, RequestError):
            code = str(error) if str(error) in {"identity_mismatch", "forge_configuration_invalid",
                "idempotency_payload_mismatch", "invalid_payload", "stale_generation",
                "registration_exists", "unauthorized", "forbidden"} else "request_rejected"
            reason = f"HTTP {error.status} {code}"
        print(f"公共 Agent Service 登记失败 {stage} ({reason})", flush=True)
        return "not_configured"


def _validate_lifecycle_response(response, identity, *, generation=None,
                                 registration_request_id=None, expected_states=None,
                                 request_id_field=None, request_id=None, allow_busy=False):
    if (not isinstance(response, dict)
            or (expected_states is not None and response.get("schema") != 1)
            or ("schema" in response and response.get("schema") != 1)
            or response.get("identity") != identity
            or (expected_states is not None and response.get("state") not in expected_states)
            or type(response.get("registration_generation")) is not int
            or response["registration_generation"] < 1
            or (generation is not None and response["registration_generation"] != generation)
            or (registration_request_id is not None
                and response.get("registration_request_id") != registration_request_id)
            or (request_id_field is not None and response.get(request_id_field) != request_id)
            or ("code" in response and response.get("code") not in
                ({"ok", "already_applied", "busy"} if allow_busy else {"ok", "already_applied"}))):
        raise RuntimeError("public lifecycle response identity or generation mismatch")
    return response["registration_generation"]


def register_app_source(repository, project, token, *, root=None, meta=None, hostops=None):
    """Register the app's Gitea request label and Agent Service task source."""
    if _forge_provider() != "gitea":
        return False
    if hostops is not None:
        identity = _lifecycle_identity(repository, "preview")
        _hostops_agent_operation(identity, hostops["generation"], hostops["delegation_file"],
                                 "source", hostops["registration_ids"]["source"], plan=True)
    label_created = False
    try:
        forge_api("POST", "/repos/" + repository + "/labels", token, {
            "name": "preview-demand", "color": "#1f6feb",
            "description": "自动开发需求"})
        label_created = True
        if root is not None and meta is not None:
            record_app_resource(root, meta, "forge_label", {
                "repository": repository, "name": "preview-demand"})
    except HTTPError as error:
        if error.code != 409:
            raise RuntimeError(f"Gitea 应用标签创建失败（HTTP {error.code}）") from None
        labels = forge_api("GET", "/repos/" + repository + "/labels?limit=50", token)
        existing = next((row for row in labels if isinstance(row, dict)
                         and row.get("name") == "preview-demand"), None) if isinstance(labels, list) else None
        need(isinstance(existing, dict) and existing.get("color", "").lstrip("#").lower() == "1f6feb"
             and existing.get("description") == "自动开发需求",
             "Gitea 已有 preview-demand 标签定义不匹配；未覆盖现有配置")
        if root is not None and meta is not None:
            record_app_resource(root, meta, "forge_label", {
                "repository": repository, "name": "preview-demand"}, "preserved", "external")
    if hostops is None:
        controller_path = Path("/private/var/db/base-agent/config/controller-token")
        read = run_sudo(["cat", str(controller_path)], capture=True, noninteractive=True)
        if read.returncode != 0 or not read.stdout.strip():
            return False
    try:
        from deploy.agent_service.client import request
        import application_resources
        manifest_root = _resource_manifest_root(root, meta)
        journal = application_resources.load_manifest(manifest_root)
        identity = _lifecycle_identity(repository, "preview")
        lifecycle = journal.get("lifecycle", {}).get("agent/preview", {})
        generation = lifecycle.get("registration_generation")
        if type(generation) is not int or lifecycle.get("identity") != identity:
            raise RuntimeError("Agent lifecycle registration missing or identity mismatch")
        operation_id = hostops["registration_ids"]["source"] if hostops is not None else None
        source_journal = application_resources.record_lifecycle(
            manifest_root, "agent/preview", operation="source", operation_id=operation_id)
        operation_id = source_journal["operation_ids"]["source"]
        if hostops is not None:
            need(generation == hostops["generation"], "HostOps Agent 来源登记代次与应用清单不一致")
            source_response = _hostops_agent_operation(
                identity, generation, hostops["delegation_file"], "source", operation_id)
        else:
            source_response = request(_agent_service_socket_path(),
                    "/v1/application/lifecycle/source", token=read.stdout.strip(), data={
                        "identity": identity, "registration_generation": generation, "operation_id": operation_id,
                        "source": "preview-demand", "kind": "gitea",
                        "location": repository, "scope": "preview-demand"})
        _validate_lifecycle_response(source_response, identity, generation=generation,
                                     expected_states=None, request_id_field="operation_id",
                                     request_id=source_journal["operation_ids"]["source"])
        if root is not None and meta is not None:
            record_app_resource(root, meta, "agent_source", {
                "project": project, "environment": "preview",
                "repository": repository, "source": "preview-demand"})
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        raise RuntimeError(f"公共 Agent Service 来源登记失败（{type(error).__name__}）") from None
    return {"source_registered": True, "label_created": label_created}


def install_app_automation(root, meta, token, *, hostops=None):
    """Install poller, project bridge and exact-candidate coordinator services."""
    if _forge_provider() != "gitea":
        return False
    project = _agent_project(meta["repository"])
    app_token = root / ".git" / "agent-service-token"
    if not app_token.is_file():
        return False
    if hostops is not None:
        _prepare_hostops_automation(meta["repository"], hostops, app_token, token)
        _install_hostops_automation_jobs(root, meta, project, hostops)
        print("已通过 HostOps 注册应用自动化运行时。", flush=True)
        return True
    if not AUTOMATION_INSTALLER.is_file():
        return False
    import tempfile
    with tempfile.NamedTemporaryFile("w", prefix="app-init-gitea-", delete=False) as handle:
        handle.write(token + "\n")
        forge_token = Path(handle.name)
    try:
        forge_token.chmod(0o600)
        result = run_sudo([sys.executable, str(AUTOMATION_INSTALLER),
                           "--repository", meta["repository"], "--project", project,
                           "--app-token-file", str(app_token),
                           "--gitea-token-file", str(forge_token),
                           "--source-root", str(SOURCE)])
        if result.returncode != 0:
            print("应用自动化服务安装未完成；应用仍可手动运行。", flush=True)
            return False
    finally:
        forge_token.unlink(missing_ok=True)
    print("已安装应用自动化运行时（来源轮询、Agent 开发、精确候选合并）。", flush=True)
    return True


def connect_application_automation(root, preview_root, meta, preview_meta, token, *, gitea, hostops=None):
    scheduler = enroll_foundation_scheduler(root, meta)
    record_init_progress(root, "foundation_upgrade_registration",
                         "complete" if scheduler else "pending")
    hostops_options = {} if hostops is None else {"hostops": hostops}
    agent_state = enroll_agent_service(preview_root, preview_meta, **hostops_options)
    record_init_progress(root, "agent_registration",
                         "complete" if agent_state == "registered" else "pending", agent_state)
    if gitea:
        need(scheduler, "应用基座升级调度登记未完成；保留 Preview 与检查点后重试")
        need(agent_state == "registered", "公共 Agent Service 未完成应用授权登记；应用仍可手动运行")
        record_init_progress(root, "gitea_task_source", "running")
        registration = register_app_source(meta["repository"], _agent_project(meta["repository"]), token,
                                           root=preview_root, meta=preview_meta, **hostops_options)
        need(registration and registration.get("source_registered"),
             "公共 Agent Service 任务来源登记未完成")
        record_app_resource(preview_root, preview_meta, "agent_source", {
            "project": _agent_project(meta["repository"]), "environment": "preview",
            "repository": meta["repository"], "source": "preview-demand"})
        if registration.get("label_created"):
            record_app_resource(preview_root, preview_meta, "forge_label", {
                "repository": meta["repository"], "name": "preview-demand"})
        need(install_app_automation(preview_root, preview_meta, token, **hostops_options),
             "应用 Agent 自动化运行时未安装；保留当前环境与检查点后重试")
        if hostops is None:
            for service_label in (f"com.layho.base-agent.preview-poll.{_agent_project(meta['repository'])}",
                                  f"com.layho.base-agent.project.{_agent_project(meta['repository'])}",
                                  f"com.layho.base-agent.app-coordinator.{_agent_project(meta['repository'])}"):
                record_app_resource(preview_root, preview_meta, "launchd", {
                    "label": service_label, "environment": "preview", "service_owner": "agent"})
        record_init_progress(root, "gitea_task_source", "complete")
    sys.path.insert(0, str(APP_INIT_DIR))
    try:
        import application_resources
        application_resources.record(root, state="ready")
    finally:
        sys.path.pop(0)
    record_init_progress(root, "initialization", "complete")


def application_directory(home: Path, repo_name: str) -> Path:
    slug = repo_name.replace("/", "--")
    preferred = home / "Projects" / "app-init" / slug
    legacy = home / "Applications" / "app-init" / slug
    # Previously initialized apps keep their original location and launchd paths.
    if legacy.exists() and not preferred.exists():
        return legacy
    if legacy.exists() and preferred.exists():
        raise RuntimeError(f"发现新旧两处应用目录，请先人工核查：{preferred} / {legacy}")
    return preferred


def _retained_application_identity(root, repository):
    """Return the immutable local identity after a full local purge.

    The remote repository is intentionally retained. Its metadata is the source
    of truth for reinstalling that same app; this prevents choosing a new port
    pair and then failing against the still-existing remote checkout.
    """
    sys.path.insert(0, str(APP_INIT_DIR))
    try:
        import application_resources
        path = application_resources.manifest_path(root)
        if not path.is_file():
            return None
        manifest = application_resources.load_manifest(root, expected_repository=repository)
    finally:
        sys.path.pop(0)
    if manifest["state"] not in {"uninstalled", "provisioning"}:
        raise RuntimeError("本地资源登记显示服务已安装或卸载尚未完成；请从原检查点恢复")
    identity = manifest["app_identity"]
    preview = identity.get("preview")
    if not isinstance(preview, dict):
        raise RuntimeError("已卸载应用缺少 Preview 身份，拒绝生成新的本地安装身份")
    return {"repository": repository, "label": identity["label"],
            "domain": identity["main"]["domain"], "port": identity["main"]["port"],
            "preview_domain": preview["domain"], "preview_port": preview["port"]}


def _agent_project_name(repository):
    name = str(repository).split("/")[-1].lower()
    project = re.sub(r"[^a-z0-9-]+", "-", name).strip("-")[:40].strip("-")
    return project or "app"


def _manifest_resource_rows(manifest, kind):
    return [row for row in manifest["resources"] if row.get("kind") == kind]


def _observe_resource(resource, manifest):
    kind, identity = resource["kind"], resource["identity"]
    if kind == "launchd":
        path = LAUNCH_DAEMONS / f"{identity.get('label', '')}.plist"
        if path.is_symlink():
            return "unsafe-symlink"
        if not path.is_file():
            return "not-found"
        active = subprocess.run(["/bin/launchctl", "print", "system/" + identity["label"]],
                                capture_output=True, text=True, timeout=15)
        return "loaded-and-plist-present" if active.returncode == 0 else "plist-present-not-loaded"
    if kind == "port":
        import importlib.util
        spec = importlib.util.spec_from_file_location("port_reservation", APP_INIT_DIR / "port_reservation.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        item = module.reservation(app_init_resource_root(Path.home()), identity["port"])
        if item is None:
            return "not-reserved"
        return ("owned-reservation" if module.reservation_matches(item, identity["label"], identity["environment"])
                else "foreign-reservation")
    if kind in {"path", "credential"}:
        path = Path(identity["path"])
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return "not-found"
        except PermissionError:
            return "inspection-requires-owner"
        return "unsafe-symlink" if stat.S_ISLNK(mode) else "present"
    return {"present": "registered-created", "preserved": "registered-preexisting",
            "blocked": "ownership-unknown",
            "removed": "already-removed", "planned": "partial-or-unobserved"}.get(
                resource.get("state", "planned"), "unknown")


def _decorate_uninstall_plan(plan):
    observations = {}
    for phase in ("quiesce", "drain", "stop", "unregister", "delete", "preserve", "unknown"):
        for resource in plan[phase]:
            if "state" not in resource:  # Descriptive safeguards have no registered resource.
                continue
            identity = (resource["kind"], json.dumps(resource["identity"], sort_keys=True))
            if identity not in observations:
                observations[identity] = _observe_resource(resource, plan)
            resource["observed"] = observations[identity]
    return plan


def _verify_app_plist(path, label, repository, app_label):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        return None
    try:
        payload = plistlib.loads(path.read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        raise RuntimeError(f"拒绝移除无法核验的 LaunchDaemon：{label}") from None
    if payload.get("Label") != label:
        raise RuntimeError(f"LaunchDaemon 标签与登记不一致：{label}")
    args = payload.get("ProgramArguments")
    if not isinstance(args, list) or any(not isinstance(item, str) for item in args):
        raise RuntimeError(f"LaunchDaemon 命令不安全：{label}")
    joined = "\n".join(args)
    project = _agent_project_name(repository)
    app_service = label.startswith(app_label + ".")
    agent_service = label in {
        f"com.layho.base-agent.preview-poll.{project}",
        f"com.layho.base-agent.project.{project}",
        f"com.layho.base-agent.app-coordinator.{project}",
    }
    if not (app_service and any(str(Path.home() / "Projects" / "app-init" / repository.replace("/", "--")) in arg
                               or str(Path.home() / "Applications" / "app-init" / repository.replace("/", "--")) in arg
                               for arg in args) or agent_service and project in joined):
        raise RuntimeError(f"LaunchDaemon 不属于该应用，拒绝操作：{label}")
    return payload


def _uninstall_launchd(resource, manifest, *, apply=True):
    label = resource["identity"].get("label")
    if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", label):
        raise RuntimeError("应用服务标签无效")
    app_label = "com.appinit." + hashlib.sha256(manifest["repository"].lower().encode()).hexdigest()[:12]
    path = LAUNCH_DAEMONS / f"{label}.plist"
    payload = _verify_app_plist(path, label, manifest["repository"], app_label)
    active = subprocess.run(["/bin/launchctl", "print", f"system/{label}"],
                            capture_output=True, text=True, timeout=15)
    if path.is_symlink():
        raise RuntimeError(f"LaunchDaemon 路径为符号链接，拒绝卸载：{label}")
    if active.returncode and not any(
            text in (active.stderr + active.stdout).lower()
            for text in ("could not find service", "service not found", "no such process")):
        raise RuntimeError(f"无法确认 LaunchDaemon 状态，拒绝继续卸载：{label}")
    if payload is None and active.returncode == 0:
        raise RuntimeError(f"LaunchDaemon 正在运行但缺少可核验配置，拒绝停止未知服务：{label}")
    if not apply or payload is None:
        return "removed"
    if active.returncode == 0:
        stopped = run_sudo(["launchctl", "bootout", f"system/{label}"], capture=True, timeout=30)
        need(stopped.returncode == 0, f"无法停止应用服务 {label}")
    # Re-read immediately before the privileged unlink to catch a replaced plist.
    current = _verify_app_plist(path, label, manifest["repository"], app_label)
    need(current == payload, f"LaunchDaemon 在检查期间发生变化：{label}")
    removed = run_sudo(["rm", "-f", str(path)], capture=True, timeout=30)
    need(removed.returncode == 0 and not path.exists(), f"无法移除应用服务配置 {label}")
    return "removed"


def _uninstall_hostops_job(resource, manifest, scopes, *, apply=True):
    identity = resource["identity"]
    environment = identity.get("environment")
    label = identity.get("label")
    repository = manifest["repository"]
    project = _agent_project(repository)
    if identity.get("service_owner") == "agent":
        roles = {f"com.layho.base-agent.preview-poll.{project}": "agent-poll",
                 f"com.layho.base-agent.project.{project}": "agent-project",
                 f"com.layho.base-agent.app-coordinator.{project}": "agent-coordinator"}
        need(environment == "preview", "HostOps Agent 自动化服务只能属于 Preview")
    else:
        prefix = manifest["app_identity"]["label"] + (".preview" if environment == "preview" else "")
        roles = {f"{prefix}.{role}": role for role in ("web", "db", "updater", "feedback")}
    need(label in roles and environment in scopes, "HostOps 移除服务的身份与应用清单不一致")
    role = roles[label]
    scope = scopes[environment]
    target = _hostops_service_target(repository, environment, scope["generation"])
    if apply:
        name = f"https://app-init/hostops/{repository}/{environment}/{scope['generation']}/uninstall/{role}"
        operation_id = str(uuid.uuid5(uuid.NAMESPACE_URL, name))
        receipt = _hostops_job_receipt("service.uninstall", role, scope["delegation_file"], operation_id, target)
        previous = receipt.get("observation")
        if (_hostops_receipt_code(receipt) == "UNKNOWN_OUTCOME" and isinstance(previous, dict)
                and previous.get("label") == label and previous.get("state") == "unknown"
                and previous.get("exit_code") == 0):
            # launchctl accepted bootout but can finish after the worker's
            # observation. Keep the original receipt and finish removing the
            # exact definition only after the trusted plan confirms it stopped.
            deadline = time.monotonic() + 3
            while True:
                check_id = str(uuid.uuid4())
                planned = hostops_application_request("service.uninstall.plan", role, scope["delegation_file"],
                                                    check_id, check_id, target=target)
                stopped = planned.get("observation")
                if (planned.get("accepted") is not True or not isinstance(stopped, dict)
                        or stopped.get("label") != label):
                    break
                if stopped.get("state") == "not_loaded":
                    operation_id = str(uuid.uuid5(uuid.NAMESPACE_URL, name + "/finish-stopped"))
                    receipt = _hostops_job_receipt("service.uninstall", role, scope["delegation_file"], operation_id, target)
                    break
                if stopped.get("state") != "loaded" or time.monotonic() >= deadline:
                    break
                time.sleep(0.2)
    else:
        operation_id = str(uuid.uuid4())
        receipt = hostops_application_request("service.uninstall.plan", role, scope["delegation_file"],
                                             operation_id, operation_id, target=target)
    observation = receipt.get("observation")
    expected = {"not_loaded"} if apply else {"not_loaded", "loaded"}
    code = _hostops_receipt_code(receipt)
    need(receipt.get("accepted") is True and isinstance(observation, dict)
         and observation.get("label") == label and observation.get("state") in expected,
         f"HostOps {environment}/{role} 服务移除未确认（{code}，操作 {operation_id}）")
    return "removed"


def _verify_agent_application_identity(request, socket_path, manifest, identity, application_token):
    registered = request(socket_path, "/v1/identity", token=application_token)
    if (not isinstance(registered, dict)
            or registered.get("repository", "").lower() != manifest["repository"].lower()
            or registered.get("project") != identity["project"]
            or registered.get("environment") != identity["environment"]):
        raise RuntimeError("Agent Service 当前 project 属于其他应用或身份不一致；拒绝注销")
    return registered


def _uninstall_agent(resource, manifest):
    import application_resources
    current = application_resources.load_manifest(manifest["root"],
                                                 expected_repository=manifest["repository"])
    if resource.get("state") == "planned":
        return "removed"
    entry = current.get("lifecycle", {}).get("agent/preview")
    if not isinstance(entry, dict) or entry.get("state") != "removed":
        raise RuntimeError("公共 Agent 生命周期注销尚未确认；未标记资源已移除")
    if (entry.get("identity", {}).get("repository") != manifest["repository"].lower()
            or entry.get("identity", {}).get("environment") != "preview"):
        raise RuntimeError("公共 Agent 注销身份与资源清单不匹配")
    return "removed"


def _uninstall_forge_label(resource, manifest, token, *, apply=True):
    if resource.get("state") != "present":
        if not apply:
            return "preserved"
        sys.path.insert(0, str(APP_INIT_DIR))
        try:
            import application_resources
            application_resources.record(manifest["root"], resource=resource["identity"],
                                         kind="forge_label", resource_state="preserved",
                                         disposition="external")
        finally:
            sys.path.pop(0)
        return "preserved"
    identity = resource["identity"]
    rows = forge_api("GET", "/repos/" + manifest["repository"] + "/labels?limit=50", token)
    label = next((row for row in rows if isinstance(row, dict) and row.get("name") == identity["name"]), None)
    if label is None:
        return "removed"
    if (label.get("color", "").lstrip("#").lower() != "1f6feb"
            or label.get("description") != "自动开发需求"):
        raise RuntimeError("Gitea 应用标签定义已变化，拒绝删除")
    if apply:
        forge_api("DELETE", "/repos/" + manifest["repository"] + "/labels/" + str(label["id"]), token)
    return "removed"


def _validate_cloudflare_uninstall_identity(resource, config, registered):
    identity = resource["identity"]
    fields = {"cloudflare_dns": ("zone_id", "tunnel_id"),
              "cloudflare_ingress": ("account_id", "tunnel_id")}[resource["kind"]]
    # Schema 1 records the full identity once and only relevant fields per resource.
    mismatched = [key for key in ("account_id", "zone_id", "tunnel_id")
                  if not registered.get(key) or registered[key] != config.get(key)
                  or (key in fields and identity.get(key) != registered[key])]
    if mismatched:
        raise RuntimeError("Cloudflare 登记身份与当前配置不一致（"
                           + ", ".join(mismatched) + "）；拒绝修改共享 Tunnel")


def _uninstall_cloudflare(resource, config, registered):
    with shared_resource_lock(app_init_resource_root(Path.home()) / "cloudflare-tunnel.lock"):
        return _uninstall_cloudflare_locked(resource, config, registered)


def _uninstall_cloudflare_locked(resource, config, registered, *, apply=True):
    _validate_cloudflare_uninstall_identity(resource, config, registered)
    identity = resource["identity"]
    domain = identity["hostname"]
    if resource["kind"] == "cloudflare_dns":
        path = f"/zones/{identity['zone_id']}/dns_records?{urlencode({'name': domain})}"
        records = cloudflare(config, "GET", path)
        need(isinstance(records, list), "Cloudflare DNS 响应格式不正确")
        if not records:
            return "removed"
        if len(records) != 1 or records[0].get("type") != "CNAME" \
                or records[0].get("content", "").rstrip(".") != identity["target"] or not records[0].get("proxied"):
            raise RuntimeError(f"{domain} DNS 已改变，拒绝删除")
        record_id = records[0]["id"]
        if apply:
            cloudflare(config, "DELETE", f"/zones/{identity['zone_id']}/dns_records/{record_id}")
        return "removed"
    tunnel_path = f"/accounts/{identity['account_id']}/cfd_tunnel/{identity['tunnel_id']}/configurations"
    remote = cloudflare(config, "GET", tunnel_path)["config"]
    ingress = remote.get("ingress")
    need(isinstance(ingress, list) and ingress and all(isinstance(row, dict) for row in ingress)
         and not ingress[-1].get("hostname") and not ingress[-1].get("path"),
         "Cloudflare Tunnel 回源或兜底规则无法确认")
    named = [row for row in ingress if row.get("hostname") == domain]
    if not named:
        return "removed"
    if len(named) != 1 or named[0].get("service") != identity["service"] or named[0].get("path"):
        raise RuntimeError(f"{domain} Tunnel 回源已改变，拒绝修改")
    updated = [row for row in ingress if row.get("hostname") != domain]
    need(updated and not updated[-1].get("hostname") and not updated[-1].get("path"),
         "移除映射会破坏 Cloudflare Tunnel 兜底规则")
    if apply:
        cloudflare(config, "PUT", tunnel_path, {"config": {**remote, "ingress": updated}})
    return "removed"


def uninstall_application(repo, *, apply=False, purge_data=False, confirmation=None, expected_plan_sha256=None,
                          hostops_profile=None):
    """Dry-run by default; mutation is exact-resource, journaled, and resumable."""
    if not re.fullmatch(REPO_PATTERN, repo) or repo.lower() == "layho/web-app-init-base-env":
        raise RuntimeError("不允许卸载无效仓库或公共基座")
    if purge_data and confirmation != "DELETE " + repo:
        raise RuntimeError("彻底卸载必须显式输入 --confirm-purge 'DELETE owner/repo'")
    if apply and not purge_data and confirmation != repo:
        raise RuntimeError("执行普通卸载必须用 --confirm-repository 精确确认 owner/repo")
    scopes = _read_hostops_deployment_profile(hostops_profile, repo) if hostops_profile is not None else None
    root = application_directory(Path.home(), repo)
    sys.path.insert(0, str(APP_INIT_DIR))
    try:
        import application_resources
        registry_path = application_resources.manifest_path(root)
        legacy_inventory = False
        if registry_path.is_file():
            manifest = application_resources.load_manifest(root, expected_repository=repo)
        else:
            # Upgrade an older app-init install in memory for dry-run. Persist
            # this exact ownership inventory only after the operator confirms apply.
            metadata_path = root / ".app-init.json"
            if root.is_symlink() or not metadata_path.is_file() or metadata_path.is_symlink():
                raise RuntimeError("缺少安全资源登记及应用 metadata；旧版部分安装只能先人工盘点，未执行修改")
            meta = json.loads(metadata_path.read_text(encoding="utf-8"))
            if meta.get("repository") != repo:
                raise RuntimeError("应用 metadata 仓库身份不匹配")
            preview_meta = preview_metadata(meta)
            preview_meta["root"] = str(preview_checkout_directory(root))
            cf_path = Path.home() / ".config" / "app-init" / "cloudflare.json"
            cf = load_cloudflare_config(cf_path) if cf_path.is_file() else {}
            manifest = application_resources.build_manifest(
                root, meta, provider=meta.get("forge_provider", _forge_provider()),
                preview_meta=preview_meta, cloudflare=cf)
            legacy_inventory = True
            # Legacy installs did not record external resource ownership.
            for row in manifest["resources"]:
                if row["kind"] in {"cloudflare_dns", "cloudflare_ingress", "forge_label"}:
                    row["state"] = "blocked"
                    row["disposition"] = "external"
        plan = application_resources.uninstall_plan_from_manifest(manifest, purge_data=purge_data)
        if scopes is not None:
            need(not legacy_inventory, "HostOps 卸载需要现有资源清单")
            plan["privileged_transport"] = "hostops"
            plan["hostops_generations"] = {environment: scope["generation"] for environment, scope in scopes.items()}
            if purge_data:
                _require_hostops_retired_app(manifest)
        plan["resources"] = manifest["resources"]
        _decorate_uninstall_plan(plan)
    finally:
        sys.path.pop(0)
    plan_digest = hashlib.sha256(json.dumps(plan, sort_keys=True, ensure_ascii=False,
                                           separators=(",", ":")).encode()).hexdigest()
    plan["plan_sha256"] = plan_digest
    if not apply:
        return plan
    if expected_plan_sha256 != plan_digest:
        raise RuntimeError("当前资源清单与 dry-run 计划不一致；没有执行卸载，请重新审阅计划")
    cloudflare_kinds = {"cloudflare_dns", "cloudflare_ingress"}
    config = {}
    if any(row["kind"] in cloudflare_kinds and row["state"] not in {"removed", "preserved"}
           for row in plan["delete"]):
        cf_path = Path.home() / ".config" / "app-init" / "cloudflare.json"
        need(cf_path.is_file(), "缺少现有 Cloudflare 配置；未执行卸载")
        config = load_cloudflare_config(cf_path)
    registered = manifest["app_identity"]["cloudflare"]
    token = configured_gitea_token() if manifest["provider"] == "gitea" else ""
    handlers = {
        "launchd": lambda row, phase: (_uninstall_launchd(row, manifest) if scopes is None
                                       else _uninstall_hostops_job(row, manifest, scopes)),
        "port": lambda row, phase: _release_app_port(row),
        "cloudflare_dns": lambda row, phase: _uninstall_cloudflare(row, config, registered),
        "cloudflare_ingress": lambda row, phase: _uninstall_cloudflare(row, config, registered),
        "agent_application": lambda row, phase: _uninstall_agent(row, manifest),
        "agent_source": lambda row, phase: _uninstall_agent(row, manifest),
        "forge_label": lambda row, phase: _uninstall_forge_label(row, manifest, token),
        "scheduler_registration": lambda row, phase: _unregister_scheduler(row, manifest),
        "path": lambda row, phase: (_remove_app_path(row, root, purge_data) if scopes is None or not purge_data
                                    else _purge_hostops_item(row, manifest, scopes["preview"])),
        "credential": lambda row, phase: (_remove_app_credential(row, root, purge_data) if scopes is None or not purge_data
                                          else _purge_hostops_item(row, manifest, scopes["preview"])),
    }
    sys.path.insert(0, str(APP_INIT_DIR))
    try:
        with initialization_lock(application_lock_path(root.parent, repo)):
            if not registry_path.is_file() and not legacy_inventory:
                raise RuntimeError("应用资源登记已移除；未执行卸载")
            current = (application_resources.load_manifest(root, expected_repository=repo)
                       if registry_path.is_file() else manifest)
            current_plan = application_resources.uninstall_plan_from_manifest(
                current, purge_data=purge_data)
            if scopes is not None:
                current_plan["privileged_transport"] = "hostops"
                current_plan["hostops_generations"] = plan["hostops_generations"]
                if purge_data:
                    _require_hostops_retired_app(current)
            current_plan["resources"] = current["resources"]
            _decorate_uninstall_plan(current_plan)
            current_digest = hashlib.sha256(json.dumps(
                current_plan, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
            if current_digest != expected_plan_sha256:
                raise RuntimeError("应用资源在执行前发生变化；没有执行卸载，请重新审阅 dry-run")
            if scopes is None:
                _preflight_uninstall_resources(current_plan, current, config, token, purge_data)
            else:
                _preflight_uninstall_resources(current_plan, current, config, token, purge_data, hostops=scopes)
                if not purge_data:
                    _preflight_hostops_agent_removal(current, scopes["preview"])
            _preflight_lifecycle_uninstall(current)
            if not registry_path.is_file():
                # Persist legacy ownership only after confirmation and while
                # holding the same per-app lock used by initialization.
                application_resources.create_manifest(
                    root, meta, provider=meta.get("forge_provider", _forge_provider()),
                    preview_meta=preview_meta, cloudflare=cf)
                if legacy_inventory:
                    for row in manifest["resources"]:
                        if row["kind"] in {"cloudflare_dns", "cloudflare_ingress", "forge_label"}:
                            application_resources.record(
                                root, resource=row["identity"], kind=row["kind"],
                                resource_state="blocked", disposition="external")
            result = application_resources.execute_uninstall(
                root, current_plan, handlers,
                lifecycle_gate=lambda current_manifest, _plan: (
                    _uninstall_lifecycle_gate(current_manifest) if scopes is None
                    else _uninstall_lifecycle_gate(current_manifest, hostops=scopes["preview"])))
    finally:
        sys.path.pop(0)
    return {"repository": repo, "state": result["state"], "mode": plan["mode"]}


def restore_application_lifecycle(repo, *, confirmation=None, delegation_file=None, operation_id=None):
    """Restore an app's fenced public automation after an explicitly confirmed uninstall abort."""
    if not re.fullmatch(REPO_PATTERN, repo) or repo.lower() == "layho/web-app-init-base-env":
        raise RuntimeError("不允许恢复无效仓库或公共基座")
    if confirmation != repo:
        raise RuntimeError("恢复自动化必须用 --confirm-repository 精确确认 owner/repo")
    if (delegation_file is None) != (operation_id is None):
        raise RuntimeError("HostOps 恢复需要独立委托和已批准的操作标识")
    root = application_directory(Path.home(), repo)
    with initialization_lock(application_lock_path(root.parent, repo)):
        return _restore_application_lifecycle_locked(repo, root, delegation_file=delegation_file,
                                                     operation_id=operation_id)


def _restore_application_lifecycle_locked(repo, root, *, delegation_file=None, operation_id=None):
    import application_resources
    manifest = application_resources.load_manifest(root, expected_repository=repo)
    if manifest.get("state") not in {"uninstalling", "uninstall_failed"}:
        raise RuntimeError("只有中断或失败的卸载可以恢复自动化")
    entries = manifest.get("lifecycle", {})
    _preflight_lifecycle_uninstall(manifest)
    fenced_states = {"quiescing", "draining", "drained", "unregister_failed", "unregistering"}
    active_services = [key for key in ("agent/preview", "scheduler/main")
                       if isinstance(entries.get(key), dict)
                       and entries[key].get("state") in fenced_states]
    if not active_services:
        raise RuntimeError("没有可恢复的公共自动化注册")
    if any(entries[key].get("state") == "removed" for key in entries):
        raise RuntimeError("公共授权已注销；必须重新初始化并取得新注册代次")
    # Restore task intake first and scheduler mutations last. If the second
    # operation fails, the durable journal makes retry idempotent and keeps
    # the remaining fenced state visible.
    if "agent/preview" in active_services:
        if delegation_file is not None:
            _agent_lifecycle_request(manifest, "restore", None, delegation_file=delegation_file,
                                     operation_id=operation_id)
        else:
            controller_path = Path("/private/var/db/base-agent/config/controller-token")
            read = run_sudo(["cat", str(controller_path)], capture=True, timeout=15)
            if read.returncode != 0 or not re.fullmatch(r"[A-Za-z0-9_-]{43}\s*", read.stdout or ""):
                raise RuntimeError("无法取得 Agent Service 控制凭据；自动化未恢复")
            _agent_lifecycle_request(manifest, "restore", read.stdout.strip())
    if "scheduler/main" in active_services:
        _scheduler_lifecycle_request(manifest, "restore")
    current = application_resources.load_manifest(root, expected_repository=repo)
    if any(current.get("lifecycle", {}).get(key, {}).get("state") != "active"
           for key in active_services):
        raise RuntimeError("公共自动化恢复未全部确认；保留状态并使用相同命令安全重试")
    application_resources.record(root, state="ready")
    return {"repository": repo, "state": "ready", "restored": sorted(active_services),
            "registration_generations": {key: current["lifecycle"][key]["registration_generation"]
                                          for key in active_services}}


def _preflight_uninstall_resources(plan, manifest, config, token, purge_data, *, hostops=None):
    """Validate the entire actionable inventory before fencing or removing resources."""
    check_cloudflare = []
    for phase in ("stop", "delete"):
        for row in plan[phase]:
            kind = row["kind"]
            if row["state"] == "removed" or (row["state"] == "preserved"
                    and not (purge_data and kind in {"path", "credential"})):
                continue
            if kind == "launchd" and phase == "stop":
                if hostops is None:
                    _uninstall_launchd(row, manifest, apply=False)
                else:
                    _uninstall_hostops_job(row, manifest, hostops, apply=False)
            elif kind == "port":
                _release_app_port(row, apply=False)
            elif kind == "forge_label":
                _uninstall_forge_label(row, manifest, token, apply=False)
            elif kind in {"cloudflare_dns", "cloudflare_ingress"}:
                check_cloudflare.append(row)
            elif kind == "path":
                if hostops is not None and purge_data:
                    _purge_hostops_item(row, manifest, hostops["preview"], apply=False)
                else:
                    _remove_app_path(row, manifest["root"], purge_data, apply=False)
            elif kind == "credential":
                if hostops is not None and purge_data:
                    _purge_hostops_item(row, manifest, hostops["preview"], apply=False)
                else:
                    _remove_app_credential(row, manifest["root"], purge_data, apply=False)
    if check_cloudflare:
        registered = manifest["app_identity"]["cloudflare"]
        with shared_resource_lock(app_init_resource_root(Path.home()) / "cloudflare-tunnel.lock"):
            for row in check_cloudflare:
                _uninstall_cloudflare_locked(row, config, registered, apply=False)


def _release_app_port(resource, *, apply=True):
    import port_reservation
    identity = resource["identity"]
    root = app_init_resource_root(Path.home())
    existing = port_reservation.reservation(root, identity["port"])
    if existing is not None and not port_reservation.reservation_matches(
            existing, identity["label"], identity["environment"]):
        raise RuntimeError("端口预留身份与本应用登记不一致，拒绝释放")
    if apply:
        try:
            port_reservation.release(root, identity["port"], identity["label"], environment=identity["environment"])
        except port_reservation.PortError as error:
            raise RuntimeError("端口预留不属于本应用，拒绝释放") from error
    return "removed"


def _unregister_scheduler(resource, manifest):
    import application_resources
    current = application_resources.load_manifest(manifest["root"],
                                                  expected_repository=manifest["repository"])
    if resource.get("state") == "planned":
        return "removed"
    entry = current.get("lifecycle", {}).get("scheduler/main")
    if not isinstance(entry, dict) or entry.get("state") != "removed":
        raise RuntimeError("公共调度生命周期注销尚未确认；未标记资源已移除")
    if entry.get("identity", {}).get("repository") != manifest["repository"].lower():
        raise RuntimeError("公共调度注销身份与应用仓库不匹配")
    return "removed"


def _preflight_lifecycle_uninstall(manifest):
    """Check public API availability and exact local identity without reading shared state."""
    resources = manifest.get("resources", [])
    scheduler_entry = manifest.get("lifecycle", {}).get("scheduler/main", {})
    agent_entry = manifest.get("lifecycle", {}).get("agent/preview", {})
    scheduler_present = _lifecycle_registration_requires_api(
        resources, {"scheduler_registration"}, scheduler_entry)
    agent_present = _lifecycle_registration_requires_api(
        resources, {"agent_application", "agent_source"}, agent_entry)
    if scheduler_present:
        entry = manifest.get("lifecycle", {}).get("scheduler/main")
        if not isinstance(entry, dict) or entry.get("identity", {}).get("repository") != manifest["repository"].lower():
            raise RuntimeError("缺少与资源清单匹配的公共调度生命周期身份；未执行卸载")
        source = Path.home() / ".local/share/macmini-foundation-upgrades/runtime/upgrade_scheduler.py"
        if source.is_symlink() or not source.is_file():
            raise RuntimeError("公共升级调度生命周期 API 不可用；未执行卸载")
        info = source.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("公共升级调度运行时所有权或权限不安全；未执行卸载")
    if agent_present:
        entry = manifest.get("lifecycle", {}).get("agent/preview")
        if not isinstance(entry, dict) or entry.get("identity", {}).get("repository") != manifest["repository"].lower():
            raise RuntimeError("缺少与资源清单匹配的 Agent 生命周期身份；未执行卸载")
        socket_path = _agent_service_socket_path()
        try:
            info = socket_path.lstat()
        except OSError:
            raise RuntimeError("公共 Agent Service 生命周期 API 不可用；未执行卸载") from None
        if not stat.S_ISSOCK(info.st_mode):
            raise RuntimeError("公共 Agent Service socket 类型异常；未执行卸载")
    return True


def _lifecycle_registration_requires_api(resources, kinds, entry):
    """A confirmed public tombstone wins over stale local resource rows."""
    state = entry.get("state") if isinstance(entry, dict) else None
    if state in {"planned", "removed"}:
        return False
    if state is not None:
        return True
    return any(row.get("kind") in kinds and row.get("state") == "present" for row in resources)


def _recover_lifecycle_generation(manifest, service):
    """Resolve a lost register reply using its original durable request UUID."""
    import application_resources
    entry = manifest.get("lifecycle", {}).get(service)
    if not isinstance(entry, dict):
        return None
    if type(entry.get("registration_generation")) is int:
        return entry["registration_generation"]
    identity = entry["identity"]
    request_id = entry["registration_request_id"]
    if service == "scheduler/main":
        source = Path.home() / ".local/share/macmini-foundation-upgrades/runtime/upgrade_scheduler.py"
        command = [sys.executable, str(source), "lifecycle", "status",
                   "--app-id", identity["app_id"], "--provider", identity["provider"],
                   "--forge-instance", identity["forge_instance"], "--repo", identity["repository"],
                   "--environment", "main", "--registration-request-id", request_id]
        try:
            result = subprocess.run(command, cwd=manifest["root"], check=False, timeout=30,
                                    capture_output=True, text=True)
            response = json.loads(result.stdout) if result.stdout.strip() else {}
            if isinstance(response, dict) and response.get("code") == "not_found" and result.returncode == 3:
                application_resources.record_lifecycle(manifest["root"], service, state="removed")
                return None
            if result.returncode != 0 or not isinstance(response, dict):
                raise RuntimeError("scheduler registration status is indeterminate")
            if response.get("state") in {"registering", "register_failed"}:
                register = [sys.executable, str(source), "lifecycle", "register",
                            "--app-id", identity["app_id"], "--provider", identity["provider"],
                            "--forge-instance", identity["forge_instance"], "--repo", identity["repository"],
                            "--environment", "main", "--registration-request-id", request_id,
                            "--mode", "create"]
                retry = subprocess.run(register, cwd=manifest["root"], check=False, timeout=30,
                                       capture_output=True, text=True)
                if retry.returncode != 0 or not retry.stdout.strip():
                    raise RuntimeError("scheduler registration could not be recovered")
                response = json.loads(retry.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise RuntimeError("无法通过公共调度接口恢复注册代次；没有继续卸载") from None
    else:
        from deploy.agent_service.client import RequestError, request
        controller_path = Path("/private/var/db/base-agent/config/controller-token")
        read = run_sudo(["cat", str(controller_path)], capture=True, timeout=15)
        if read.returncode != 0 or not re.fullmatch(r"[A-Za-z0-9_-]{43}\s*", read.stdout or ""):
            raise RuntimeError("无法取得 Agent Service 控制凭据；没有继续卸载")
        try:
            response = request(_agent_service_socket_path(),
                               "/v1/application/lifecycle/status", token=read.stdout.strip(),
                               data={"identity": identity, "registration_request_id": request_id})
        except RequestError as error:
            if error.status == 404:
                application_resources.record_lifecycle(manifest["root"], service, state="removed")
                return None
            raise RuntimeError("无法通过 Agent Service 接口恢复注册代次；没有继续卸载") from None
    _validate_lifecycle_response(response, identity, registration_request_id=request_id,
                                 expected_states={"registering", "register_failed", "active", "quiescing",
                                                  "draining", "drained", "unregistering",
                                                  "unregister_failed", "removed"})
    application_resources.record_lifecycle(
        manifest["root"], service, registration_generation=response["registration_generation"],
        state=response["state"] if response["state"] in {
            "quiescing", "draining", "drained", "unregistering", "unregister_failed", "removed"}
        else "active")
    return response["registration_generation"]


def _scheduler_lifecycle_status(manifest):
    import application_resources
    entry = manifest.get("lifecycle", {}).get("scheduler/main")
    if not isinstance(entry, dict) or type(entry.get("registration_generation")) is not int:
        raise RuntimeError("公共调度生命周期身份或代次缺失")
    identity = entry["identity"]
    generation = entry["registration_generation"]
    source = Path.home() / ".local/share/macmini-foundation-upgrades/runtime/upgrade_scheduler.py"
    command = [sys.executable, str(source), "lifecycle", "status",
               "--app-id", identity["app_id"], "--provider", identity["provider"],
               "--forge-instance", identity["forge_instance"], "--repo", identity["repository"],
               "--environment", "main", "--registration-generation", str(generation)]
    try:
        result = subprocess.run(command, cwd=manifest["root"], check=False, timeout=30,
                                capture_output=True, text=True)
        response = json.loads(result.stdout) if result.stdout.strip() else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        raise RuntimeError("无法查询公共调度生命周期状态；没有继续卸载") from None
    states = {"registering", "register_failed", "active", "quiescing", "draining", "drained",
              "unregistering", "unregister_failed", "removed"}
    if result.returncode != 0 or not isinstance(response, dict):
        raise RuntimeError("公共调度生命周期状态未知；没有继续卸载")
    _validate_lifecycle_response(response, identity, generation=generation, expected_states=states)
    application_resources.record_lifecycle(manifest["root"], "scheduler/main", state=response["state"])
    return response


def _agent_lifecycle_status(manifest, controller):
    import application_resources
    from deploy.agent_service.client import request
    entry = manifest.get("lifecycle", {}).get("agent/preview")
    if not isinstance(entry, dict) or type(entry.get("registration_generation")) is not int:
        raise RuntimeError("公共 Agent 生命周期身份或代次缺失")
    identity = entry["identity"]
    generation = entry["registration_generation"]
    response = request(_agent_service_socket_path(), "/v1/application/lifecycle/status", token=controller,
                       data={"identity": identity, "registration_generation": generation})
    states = {"registering", "register_failed", "active", "quiescing", "draining", "drained",
              "unregistering", "removed"}
    _validate_lifecycle_response(response, identity, generation=generation, expected_states=states)
    application_resources.record_lifecycle(manifest["root"], "agent/preview", state=response["state"])
    return response


def _scheduler_lifecycle_request(manifest, action):
    import application_resources
    identity_entry = manifest.get("lifecycle", {}).get("scheduler/main")
    if not isinstance(identity_entry, dict):
        raise RuntimeError("公共调度生命周期身份缺失")
    identity = identity_entry["identity"]
    generation = identity_entry.get("registration_generation")
    if type(generation) is not int:
        raise RuntimeError("公共调度生命周期代次缺失")
    source = Path.home() / ".local/share/macmini-foundation-upgrades/runtime/upgrade_scheduler.py"
    phase_state = {"quiesce": "quiescing", "drain": "draining",
                   "unregister": "unregistering", "restore": None}.get(action)
    if action not in {"quiesce", "drain", "unregister", "restore"}:
        raise RuntimeError("公共调度生命周期操作无效")
    if action == "restore" and identity_entry.get("state") not in {
            "quiescing", "draining", "drained", "unregister_failed", "unregistering"}:
        raise RuntimeError("公共调度注册当前不可恢复")
    journal = application_resources.record_lifecycle(
        manifest["root"], "scheduler/main", state=phase_state, operation=action)
    command = [sys.executable, str(source), "lifecycle", action,
               "--app-id", identity["app_id"], "--provider", identity["provider"],
               "--forge-instance", identity["forge_instance"], "--repo", identity["repository"],
               "--environment", "main", "--registration-generation", str(generation),
               "--operation-id", journal["operation_ids"][action]]
    try:
        result = subprocess.run(command, cwd=manifest["root"], check=False, timeout=60,
                                capture_output=True, text=True)
        response = json.loads(result.stdout) if result.stdout.strip() else {}
        if result.returncode != 0 or not isinstance(response, dict):
            raise RuntimeError("公共调度生命周期 API 调用失败")
        allowed_states = ({"active"} if action == "restore" else
                          {"quiescing", "draining", "drained", "unregister_failed", "removed"})
        _validate_lifecycle_response(response, identity, generation=generation,
                                     expected_states=allowed_states,
                                     allow_busy=action in {"quiesce", "drain"})
        if response.get("state") == "removed" and action in {"quiesce", "drain"}:
            application_resources.record_lifecycle(manifest["root"], "scheduler/main", state="removed")
            return response
        if action == "restore" and response.get("authorization", {}).get("auto_merge") != "active":
            raise RuntimeError("公共调度服务未恢复精确自动合并授权")
        if action == "quiesce" and response.get("state") not in {
                "quiescing", "draining", "drained", "unregister_failed"}:
            raise RuntimeError("公共调度服务没有确认调度隔离")
        if action == "drain":
            counts = response.get("scheduler", {})
            if (response.get("state") != "drained" or counts.get("actions_in_flight") != 0
                    or counts.get("pending_upgrade_candidates") != 0):
                raise RuntimeError("公共调度仍有在途升级动作；已隔离，卸载可安全重试")
        if action == "unregister":
            if (response.get("state") != "removed"
                    or response.get("authorization", {}).get("auto_merge") != "revoked"):
                raise RuntimeError("公共调度注销或精确自动合并授权撤销未确认")
        application_resources.record_lifecycle(
            manifest["root"], "scheduler/main", state=response["state"])
        return response
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"公共调度生命周期请求无法确认（{type(error).__name__}）") from None


def _agent_lifecycle_request(manifest, action, controller, *, delegation_file=None, operation_id=None):
    import application_resources
    from deploy.agent_service.client import request
    entry = manifest.get("lifecycle", {}).get("agent/preview")
    if not isinstance(entry, dict):
        raise RuntimeError("公共 Agent 生命周期身份缺失")
    identity = entry["identity"]
    generation = entry.get("registration_generation")
    if type(generation) is not int:
        raise RuntimeError("公共 Agent 生命周期代次缺失")
    phase_state = {"quiesce": "quiescing", "drain": "draining",
                   "unregister": "unregistering", "restore": None}.get(action)
    if action not in {"quiesce", "drain", "unregister", "restore"}:
        raise RuntimeError("公共 Agent 生命周期操作无效")
    if action == "restore" and entry.get("state") not in {
            "quiescing", "draining", "drained", "unregister_failed", "unregistering"}:
        raise RuntimeError("公共 Agent 注册当前不可恢复")
    if delegation_file is not None:
        if operation_id is None:
            operation_id = entry.get("operation_ids", {}).get(action)
        if operation_id is None:
            raise RuntimeError("HostOps Agent 生命周期缺少已批准的操作标识")
        _hostops_agent_operation(identity, generation, delegation_file, action, operation_id, plan=True)
    journal = application_resources.record_lifecycle(
        manifest["root"], "agent/preview", state=phase_state, operation=action, operation_id=operation_id)
    if delegation_file is not None:
        response = _hostops_agent_operation(identity, generation, delegation_file, action, operation_id)
    else:
        response = request(_agent_service_socket_path(),
                           f"/v1/application/lifecycle/{action}", token=controller,
                           data={"identity": identity, "registration_generation": generation,
                                 "operation_id": journal["operation_ids"][action]})
    allowed_states = ({"active"} if action == "restore" else
                      {"quiescing", "draining", "drained", "unregister_failed", "removed"})
    _validate_lifecycle_response(response, identity, generation=generation,
                                 expected_states=allowed_states,
                                 allow_busy=action in {"quiesce", "drain"})
    if response.get("state") == "removed" and action in {"quiesce", "drain"}:
        application_resources.record_lifecycle(manifest["root"], "agent/preview", state="removed")
        return response
    if action == "restore":
        fence = response.get("fence", {})
        if (response.get("state") != "active" or fence.get("source_ingestion")
                or fence.get("executor_claims")):
            raise RuntimeError("Agent Service 未确认恢复需求摄取和任务领取")
    if action == "quiesce":
        fence = response.get("fence", {})
        if not fence.get("source_ingestion") or not fence.get("executor_claims"):
            raise RuntimeError("Agent Service 未确认阻止新任务来源和领取")
    if action == "drain":
        counts = response.get("agent", {})
        busy = any(counts.get(field) != 0 for field in
                   ("pending_executions", "leased_executions", "running_executions",
                    "pending_candidates", "candidate_side_effects"))
        if response.get("state") != "drained" or busy:
            raise RuntimeError("Agent Service 仍有执行或候选副作用；已隔离，卸载可安全重试")
    if action == "unregister":
        credential_state = response.get("authorization", {}).get("application_credential")
        local_credential = preview_checkout_directory(Path(manifest["root"])) / ".git" / "agent-service-token"
        credential_resource_present = any(
            row.get("kind") == "credential" and row.get("state") == "present"
            and row.get("identity", {}).get("purpose") == "agent-service"
            for row in manifest.get("resources", []))
        credential_exists = (local_credential.exists() or local_credential.is_symlink()
                             or credential_resource_present)
        credential_safe = (credential_state == "revoked"
                           or credential_state == "not_issued" and not credential_exists)
        if response.get("state") != "removed" or not credential_safe:
            raise RuntimeError("Agent Service 注销或应用凭据撤销未确认")
    application_resources.record_lifecycle(manifest["root"], "agent/preview", state=response["state"])
    return response


def _hostops_agent_operation(identity, generation, delegation_file, action, operation_id, *,
                             plan=False, application_token=None):
    target = {field: identity[field] for field in ("repository", "environment", "provider", "forge_instance")}
    target["generation"] = generation
    receipt = hostops_application_request(f"agent.{action}", "registration", delegation_file,
                                         operation_id, operation_id, target=target, plan=plan,
                                         application_token=application_token)
    code = _hostops_receipt_code(receipt)
    need(receipt.get("accepted") is True, f"HostOps Agent 生命周期操作 {action} 未确认（{code}）")
    return receipt.get("registration")


def _scoped_agent_removal_status(manifest, scope):
    entry = manifest["lifecycle"]["agent/preview"]
    status = hostops_agent_status(manifest["repository"], scope["generation"], scope["delegation_file"])
    if status.get("code") == "HOSTOPS_REGISTRATION_NOT_FOUND" and entry.get("registration_generation") is None:
        return {"state": "removed"}
    code = _hostops_receipt_code(status)
    need(status.get("accepted") is True, f"HostOps Agent 生命周期状态未确认（{code}）")
    return status["registration"]


def _preflight_hostops_agent_removal(manifest, scope):
    entry = manifest.get("lifecycle", {}).get("agent/preview", {})
    if not _lifecycle_registration_requires_api(manifest["resources"], {"agent_application", "agent_source"}, entry):
        return
    need(isinstance(entry.get("identity"), dict), "HostOps Agent 生命周期身份缺失")
    status = _scoped_agent_removal_status(manifest, scope)
    if status["state"] == "removed":
        return
    ids = scope.get("removal_ids")
    need(isinstance(ids, dict), "HostOps 卸载缺少已批准的 Agent 注销操作标识")
    # A completed restore closed the old operation set. Only an in-flight or
    # legacy set must keep the existing per-action identifiers.
    in_flight = entry.get("active_operation_set") is not None or not entry.get("operation_sets")
    for action in ("quiesce", "drain", "unregister"):
        existing = entry.get("operation_ids", {}).get(action) if in_flight else None
        need(existing in (None, ids[action]), "HostOps 注销操作标识与已有检查点不一致")
        _hostops_agent_operation(entry["identity"], scope["generation"], scope["delegation_file"],
                                 action, ids[action], plan=True)


def _uninstall_lifecycle_gate(manifest, *, hostops=None):
    """Quiesce all public automation planes before draining or removing any resource."""
    resources = manifest.get("resources", [])
    scheduler_entry = manifest.get("lifecycle", {}).get("scheduler/main", {})
    agent_entry = manifest.get("lifecycle", {}).get("agent/preview", {})
    scheduler = _lifecycle_registration_requires_api(
        resources, {"scheduler_registration"}, scheduler_entry)
    agent = _lifecycle_registration_requires_api(
        resources, {"agent_application", "agent_source"}, agent_entry)
    controller = None
    if agent and hostops is None:
        controller_path = Path("/private/var/db/base-agent/config/controller-token")
        read = run_sudo(["cat", str(controller_path)], capture=True, timeout=15)
        if read.returncode != 0 or not re.fullmatch(r"[A-Za-z0-9_-]{43}\s*", read.stdout or ""):
            raise RuntimeError("无法取得 Agent Service 控制凭据；卸载未执行")
        controller = read.stdout.strip()
    active = [("scheduler/main", "scheduler", None)] if scheduler else []
    if agent:
        active.append(("agent/preview", "agent", controller))

    def lifecycle_action(service, action, token):
        if service == "scheduler":
            return _scheduler_lifecycle_request(manifest, action)
        if hostops is not None:
            return _agent_lifecycle_request(manifest, action, None, delegation_file=hostops["delegation_file"],
                                            operation_id=hostops["removal_ids"][action])
        return _agent_lifecycle_request(manifest, action, token)

    for key, _service, _token in active:
        if type(manifest.get("lifecycle", {}).get(key, {}).get("registration_generation")) is not int:
            import application_resources
            if key == "agent/preview" and hostops is not None:
                status = _scoped_agent_removal_status(manifest, hostops)
                application_resources.record_lifecycle(manifest["root"], key, state=status["state"],
                                                        registration_generation=status.get("registration_generation"))
            else:
                _recover_lifecycle_generation(manifest, key)
            refreshed = application_resources.load_manifest(manifest["root"])
            manifest.clear()
            manifest.update(refreshed)
    service_states = {}
    for key, service, token in active:
        entry = manifest.get("lifecycle", {}).get(key, {})
        if entry.get("state") in {"planned", "removed"}:
            service_states[key] = entry["state"]
            continue
        if service == "scheduler":
            status = _scheduler_lifecycle_status(manifest)
        elif hostops is not None:
            import application_resources
            status = _scoped_agent_removal_status(manifest, hostops)
            application_resources.record_lifecycle(manifest["root"], key, state=status["state"])
        else:
            status = _agent_lifecycle_status(manifest, token)
        service_states[key] = status["state"]
    for key, service, token in active:
        if service_states.get(key) in {"planned", "removed", "unregistering"}:
            continue
        response = lifecycle_action(service, "quiesce", token)
        service_states[key] = response["state"]
    for key, service, token in active:
        if service_states.get(key) in {"planned", "removed", "unregistering"}:
            continue
        response = lifecycle_action(service, "drain", token)
        service_states[key] = response["state"]
    for key, service, token in active:
        if service_states.get(key) == "planned":
            import application_resources
            application_resources.record_lifecycle(manifest["root"], key, state="removed")
            continue
        if service_states.get(key) == "removed":
            continue
        response = lifecycle_action(service, "unregister", token)
        service_states[key] = response["state"]
    return True


# The operator cannot traverse these service-account directories. Validate
# ownership in the same privileged process that performs the removal.
_REMOVE_AGENT_RESOURCE = """
import os, pwd, shutil, stat, sys
from pathlib import PurePosixPath

path, account, kind, *options = sys.argv[1:]
apply = not options
uid = pwd.getpwnam(account).pw_uid
parts = PurePosixPath(path).parts
fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
try:
    for component in parts[1:-1]:
        child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        os.close(fd)
        fd = child
    name = parts[-1]
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
except FileNotFoundError:
    sys.exit(0)
if info.st_uid != uid:
    sys.exit("resource owner differs from application registration")
if kind == "directory" and stat.S_ISDIR(info.st_mode):
    if not shutil.rmtree.avoids_symlink_attacks:
        sys.exit("descriptor-based cleanup unavailable")
    if apply:
        os.fchdir(fd)
        shutil.rmtree(name)
elif kind in {"file", "credential"} and stat.S_ISREG(info.st_mode):
    if kind == "credential" and info.st_mode & 0o077:
        sys.exit("unsafe credential permissions")
    if apply:
        os.unlink(name, dir_fd=fd)
else:
    sys.exit("unexpected application resource type")
"""


def _remove_protected_agent_resource(path, account, kind, *, apply=True):
    result = run_sudo(
        ["/usr/bin/python3", "-I", "-c", _REMOVE_AGENT_RESOURCE, str(path), account, kind, *([] if apply else ["--check"])],
        capture=True, timeout=300,
    )
    need(result.returncode == 0, f"无法清除应用专属资源 {path}：{result.stderr.strip()[-240:]}")
    return "removed"


def _remove_app_path(resource, root, purge_data, *, apply=True):
    path = Path(resource["identity"].get("path", ""))
    if not purge_data:
        return "preserved"
    role = resource["identity"].get("role")
    project = _agent_project_name("owner/" + Path(root).name.split("--", 1)[-1])
    allowed = {Path(root).resolve(), preview_checkout_directory(Path(root)).resolve(),
               (Path(root) / ".postgres").resolve(), (Path(root) / ".env").resolve(),
               (Path(root) / "logs").resolve(), (preview_checkout_directory(Path(root)) / ".postgres").resolve(),
               (preview_checkout_directory(Path(root)) / ".env").resolve(),
               (preview_checkout_directory(Path(root)) / "logs").resolve()}
    preview_home = Path("/Users/_basepreview")
    if role == "agent-workspace":
        if path != Path("/private/var/db/base-agent-workspaces") / project:
            raise RuntimeError("彻底卸载路径不在应用白名单内")
        return _remove_protected_agent_resource(path, "_basepreview", "directory", apply=apply)
    if role == "agent-runtime":
        if path != Path("/private/var/db/base-agent-app-automation") / project:
            raise RuntimeError("彻底卸载路径不在应用白名单内")
        # The coordinator owns its files, but removing the directory entry
        # also requires write access to the root-owned automation parent.
        return _remove_protected_agent_resource(path, "layho", "directory", apply=apply)
    if role == "agent-log":
        agent_logs = preview_home / ".local/share/base-agent"
        private_logs = {agent_logs / "poll-logs" / f"{project}.{stream}.log" for stream in ("out", "err")}
        private_logs.update(agent_logs / f"{project}-project.{stream}.log" for stream in ("out", "err"))
        if path in private_logs:
            return _remove_protected_agent_resource(path, "_basepreview", "file", apply=apply)
        allowed.update(Path("/Users/layho/Library/Logs") / f"{project}-{name}"
                       for name in ("coordinator.log", "coordinator.err.log"))
    if path.resolve(strict=False) not in allowed:
        raise RuntimeError("彻底卸载路径不在应用白名单内")
    if not path.exists() and not path.is_symlink():
        return "removed"
    if path.is_symlink() or any(parent.is_symlink() for parent in path.absolute().parents) \
            or (role != "agent-log"
                             and not path.resolve().is_relative_to(Path(root).resolve().parent)):
        raise RuntimeError("拒绝删除符号链接或应用目录外路径")
    info = path.lstat()
    expected_uid = os.getuid()
    if role == "agent-log":
        expected_uid = pwd.getpwnam("layho").pw_uid
    if info.st_uid != expected_uid:
        raise RuntimeError("资源所有者与应用登记不一致，拒绝彻底卸载")
    expected_directory = (role == "checkout"
                          or path.name in {".postgres", "logs"})
    if expected_directory != stat.S_ISDIR(info.st_mode):
        raise RuntimeError("资源文件类型与登记不一致，拒绝彻底卸载")
    if apply:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    return "removed"


def _remove_app_credential(resource, root, purge_data, *, apply=True, allow_sudo=True):
    if not purge_data:
        return "preserved"
    identity = resource["identity"]
    path = Path(identity.get("path", ""))
    project = _agent_project_name("owner/" + Path(root).name.split("--", 1)[-1])
    root = Path(root)
    expected = {root / ".git/app-init-credentials",
                preview_checkout_directory(root) / ".git/app-init-credentials",
                preview_checkout_directory(root) / ".git/agent-service-token",
                Path(f"/Users/_basepreview/.config/basepreview/apps/{project}.token"),
                Path(f"/Users/_basepreview/.config/basepreview/apps/{project}-forge.token"),
                Path(f"/Users/_basepreview/.config/basepreview/apps/{project}-git-credential"),
                Path(f"/private/var/db/base-agent-app-automation/{project}/gitea.token")}
    if path not in expected:
        raise RuntimeError("彻底卸载凭据路径不在应用白名单内")
    if path.parent == Path("/Users/_basepreview/.config/basepreview/apps"):
        return _remove_protected_agent_resource(path, "_basepreview", "credential", apply=apply)
    if not path.exists() and not path.is_symlink():
        return "removed"
    if path.is_symlink() or any(parent.is_symlink() for parent in path.absolute().parents) \
            or not path.is_file():
        raise RuntimeError("凭据资源类型异常，拒绝删除")
    st = path.stat()
    allowed_uids = {os.getuid()}
    try:
        allowed_uids.update((pwd.getpwnam("_basepreview").pw_uid, pwd.getpwnam("layho").pw_uid))
    except KeyError:
        pass
    if st.st_uid not in allowed_uids or st.st_mode & 0o077:
        raise RuntimeError("凭据所有者或权限异常，拒绝彻底卸载")
    if st.st_uid != os.getuid() and not allow_sudo:
        raise RuntimeError("凭据不属于当前应用账户，未执行 HostOps 彻底卸载")
    if not apply:
        return "removed"
    if st.st_uid == os.getuid():
        path.unlink()
    else:
        removed = run_sudo(["rm", "-f", str(path)], capture=True)
        need(removed.returncode == 0 and not path.exists(), "无法移除应用专属凭据")
    return "removed"


def _require_hostops_retired_app(manifest):
    pending = [row["kind"] for row in manifest["resources"] if row["kind"] not in {"path", "credential"}
               and row["disposition"] == "remove" and row["state"] != "removed"]
    counts = manifest.get("lifecycle", {})
    active = any(row["state"] not in {"removed", "planned"} for row in counts.values())
    need(manifest["state"] in {"uninstalled", "uninstall_failed"} and not pending and not active,
         "HostOps 需完成普通卸载并确认公共调度和 Agent 已注销")


def _purge_hostops_item(resource, manifest, scope, *, apply=True):
    from maintenance import (LIFECYCLE_AGENT_FILES, LIFECYCLE_AGENT_FILE_SUFFIXES,
                             LIFECYCLE_AGENT_LOGS, LIFECYCLE_AGENT_LOG_SUFFIXES,
                             LIFECYCLE_COORDINATOR_ROOT, LIFECYCLE_WORKSPACES)

    repository = manifest["repository"]
    project = _agent_project(repository)
    resource_path = Path(resource["identity"]["path"])
    roles = {LIFECYCLE_AGENT_FILES / (project + suffix): role
             for role, suffix in LIFECYCLE_AGENT_FILE_SUFFIXES.items()}
    for role, suffix in LIFECYCLE_AGENT_LOG_SUFFIXES.items():
        parent = LIFECYCLE_AGENT_LOGS / "poll-logs" if role.startswith("agent-poll-") else LIFECYCLE_AGENT_LOGS
        roles[parent / (project + suffix)] = role
    coordinator = LIFECYCLE_COORDINATOR_ROOT / project
    roles.update({LIFECYCLE_WORKSPACES / project: "agent-workspace",
                  coordinator: "coordinator-data", coordinator / "gitea.token": "coordinator-data"})
    role = roles.get(resource_path)
    if role is None:
        if resource["kind"] == "credential":
            return _remove_app_credential(resource, manifest["root"], True, apply=apply, allow_sudo=False)
        return _remove_app_path(resource, manifest["root"], True, apply=apply)
    target = _hostops_service_target(repository, "preview", scope["generation"])
    operation_id = scope.get("purge_ids", {}).get(role)
    need(operation_id is not None, f"缺少 HostOps 已批准的彻底清理资源 {role}")
    if apply:
        receipt = _hostops_job_receipt("resource.cleanup", role, scope["delegation_file"], operation_id, target)
    else:
        receipt = hostops_application_request("resource.cleanup.plan", role, scope["delegation_file"],
                                             operation_id, operation_id, target=target)
    observation = receipt.get("observation")
    allowed = {"removed"} if apply else {"removed", "present"}
    code = _hostops_receipt_code(receipt)
    need(receipt.get("accepted") is True and isinstance(observation, dict)
         and observation.get("resource") == role and observation.get("state") in allowed,
         f"HostOps 彻底清理 {role} 未确认（{code}，操作 {operation_id}）")
    return "removed"


def _control_adapter(command: str) -> int:
    """Hand a safe command to the lifecycle adapter and return before any install prompt."""
    import importlib.util
    path = Path(__file__).resolve().parent / "control_lifecycle_adapter.py"
    spec = importlib.util.spec_from_file_location("control_lifecycle_adapter", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main([command])


def plan_command(args):
    """Read-only initialization plan and conflict detection (stage five)."""
    repository = (args.repo or input("仓库 (owner/repo)：")).strip()
    need(re.fullmatch(REPO_PATTERN, repository), "仓库格式应为 owner/repo")
    domain = (args.domain or input("正式域名：")).strip()
    title = args.title
    if args.title is None and sys.stdin.isatty():
        title = input("应用显示名称（默认使用仓库名）：").strip() or None
    plan = plan_initialization(Path.home(), repository, title, domain)
    print(json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True), flush=True)
    return 0 if not any(item.get("blocking") for item in plan["conflicts"]) else 1


def integration_preflight(*, gitea):
    """Read-only checks for shared services app-init will reuse."""
    report = {"gitea": "not_requested", "actions_runners": [],
              "agent_service": "unavailable", "cloudflare_config": "unavailable"}
    # Discovery only during migration. Existing HostOps/Forge health
    # semantics do not depend on the new transport until lifecycle cutover.
    from maintenance import lifecycle_transport_status
    report["hostops_lifecycle"] = lifecycle_transport_status()
    ok = True
    if gitea:
        token = configured_gitea_token()
        if not token:
            report["gitea"] = "token_unavailable"
            ok = False
        else:
            try:
                version = forge_api("GET", "/version", token)
                runners = forge_api("GET", "/admin/actions/runners", token)
                rows = runners.get("runners") if isinstance(runners, dict) else None
                if not isinstance(rows, list):
                    raise RuntimeError("runner response invalid")
                labels = {label.get("name") for row in rows if isinstance(row, dict)
                          and row.get("status") == "online" and not row.get("disabled")
                          for label in row.get("labels", []) if isinstance(label, dict)}
                required = {"v080-ci-container", "v080-ci-offline"}
                report["gitea"] = "ready" if version else "unavailable"
                report["actions_runners"] = sorted(labels & required)
                ok = ok and bool(version) and required <= labels
            except (OSError, RuntimeError, ValueError, HTTPError) as error:
                report["gitea"] = f"unavailable:{getattr(error, 'code', type(error).__name__)}"
                ok = False
    socket_path = _agent_service_socket_path()
    try:
        from deploy.agent_service.client import request as agent_request
        health = agent_request(socket_path, "/v1/health")
        report["agent_service"] = "ready" if isinstance(health, dict) else "unavailable"
        ok = ok and report["agent_service"] == "ready"
    except (OSError, RuntimeError, ValueError) as error:
        report["agent_service"] = f"unavailable:{type(error).__name__}"
        ok = False
    config_path = Path.home() / ".config" / "app-init" / "cloudflare.json"
    try:
        config = load_cloudflare_config(config_path) if config_path.exists() else None
        report["cloudflare_config"] = "ready" if config else "missing"
        ok = ok and config is not None
    except (OSError, RuntimeError, ValueError) as error:
        report["cloudflare_config"] = f"invalid:{type(error).__name__}"
        ok = False
    return report, ok


def hostops_service_status(resource, delegation_file):
    """Read an existing app service through a separately scoped delegation."""
    return hostops_application_request("service.status", resource, delegation_file,
                                       str(uuid.uuid4()), str(uuid.uuid4()))


def _hostops_service_target(repository, environment, generation):
    need(re.fullmatch(REPO_PATTERN, repository or "") and repository == repository.lower()
         and environment in {"main", "preview"} and type(generation) is int and generation > 0,
         "HostOps 服务操作需要规范的仓库名、环境及注册代次")
    return {"repository": repository, "environment": environment, "generation": generation}


def hostops_service_plan(repository, environment, generation, delegation_file):
    """Check every fixed service before initialization changes any host resources."""
    target = _hostops_service_target(repository, environment, generation)
    services = {}
    for resource in ("db", "web", "updater", "feedback"):
        request_id = str(uuid.uuid4())
        services[resource] = hostops_application_request(
            "service.plan", resource, delegation_file, request_id, request_id, target=target)
    return {"accepted": all(row.get("accepted") is True for row in services.values()), "target": target,
            "services": services}


def _approved_hostops_port(repository, label, environment, scope):
    plan = hostops_service_plan(repository, environment, scope["generation"], scope["delegation_file"])
    ports = set()
    for role, receipt in plan["services"].items():
        observation = receipt.get("observation")
        need(receipt.get("accepted") is True and isinstance(observation, dict)
             and observation.get("label") == f"{label}.{role}" and observation.get("uid") == os.getuid()
             and type(observation.get("port")) is int and 18000 <= observation["port"] < 29000,
             f"HostOps 未批准实际应用的 {environment}/{role} 安装范围")
        ports.add(observation["port"])
    need(len(ports) == 1, f"HostOps {environment} 的服务端口登记不一致")
    return ports.pop()


def _verify_hostops_deployment_plan(meta, environment, scope):
    port = _approved_hostops_port(meta["repository"], meta["label"], environment, scope)
    need(port == meta["port"], f"HostOps 未批准实际应用的 {environment} 部署端口")


def _install_hostops_service(meta, environment, scope, role):
    target = _hostops_service_target(meta["repository"], environment, scope["generation"])
    key = f"https://app-init/hostops/{meta['repository']}/{environment}/{scope['generation']}/install/{role}"
    operation_id = str(uuid.uuid5(uuid.NAMESPACE_URL, key))
    receipt = _hostops_job_receipt("service.install", role, scope["delegation_file"], operation_id, target)
    observation = receipt.get("observation")
    code = _hostops_receipt_code(receipt)
    need(receipt.get("accepted") is True and isinstance(observation, dict)
         and observation.get("label") == f"{meta['label']}.{role}" and observation.get("state") == "loaded",
         f"HostOps {environment}/{role} 服务安装未确认（{code}，操作 {operation_id}）")


def _install_hostops_automation_jobs(root, meta, project, scope):
    from maintenance import LIFECYCLE_AUTOMATION

    repository = meta["repository"]
    target = _hostops_service_target(repository, "preview", scope["generation"])
    delegation = scope["delegation_file"]
    for role, prefix in LIFECYCLE_AUTOMATION.items():
        plan_id = str(uuid.uuid4())
        plan = hostops_application_request("service.plan", role, delegation, plan_id, plan_id, target=target)
        observation = plan.get("observation", {})
        need(plan.get("accepted") is True and observation.get("label") == prefix + project
             and observation.get("action") == "install",
             f"HostOps 自动化服务 {role} 预检失败（{_hostops_receipt_code(plan)}）")
    for role, prefix in LIFECYCLE_AUTOMATION.items():
        key = f"https://app-init/hostops/{repository}/preview/{scope['generation']}/install/{role}"
        operation_id = str(uuid.uuid5(uuid.NAMESPACE_URL, key))
        receipt = _hostops_job_receipt("service.install", role, delegation, operation_id, target)
        observation = receipt.get("observation", {})
        need(receipt.get("accepted") is True and observation.get("label") == prefix + project
             and observation.get("state") == "loaded",
             f"HostOps 自动化服务 {role} 安装未确认（{_hostops_receipt_code(receipt)}，操作 {operation_id}）")
        record_app_resource(root, meta, "launchd", {"label": prefix + project,
                                                    "environment": "preview", "service_owner": "agent"})


def _prepare_hostops_automation(repository, scope, application_credential, forge_token):
    fd = os.open(application_credential, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
             and not info.st_mode & 0o077 and 0 < info.st_size <= 64, "应用自动化凭据文件身份不符")
        application_token = stream.read(65).decode("ascii").strip()
    need(re.fullmatch(r"[A-Za-z0-9_-]{43}", application_token)
         and re.fullmatch(r"[A-Za-z0-9_-]{20,300}", forge_token), "应用自动化凭据格式无效")
    operation_id = scope.get("registration_ids", {}).get("prepare")
    need(operation_id is not None, "缺少已批准的 HostOps 自动化准备标识")
    target = _hostops_service_target(repository, "preview", scope["generation"])
    resource = "automation-inventory"
    result = hostops_application_request("automation.prepare", resource, scope["delegation_file"],
                                         operation_id, operation_id, target=target,
                                         credentials={"application": application_token, "forge": forge_token})
    if result.get("code") in {"UNKNOWN_OUTCOME", "HOSTOPS_UNKNOWN_OUTCOME"}:
        lookup = hostops_application_request("request.status", resource, scope["delegation_file"],
                                            operation_id, operation_id, target=target)
        receipt = lookup.get("receipt")
        if lookup.get("accepted") is True and isinstance(receipt, dict) and receipt.get("request_id") == operation_id:
            result = receipt
    observation = result.get("observation")
    need(result.get("accepted") is True and isinstance(observation, dict)
         and observation.get("resource") == resource and observation.get("state") == "prepared",
         f"HostOps 自动化运行时准备未确认（{_hostops_receipt_code(result)}，操作 {operation_id}）")


def _hostops_job_receipt(operation, role, delegation, operation_id, target):
    receipt = hostops_application_request(operation, role, delegation, operation_id, operation_id, target=target)
    if receipt.get("code") in {"UNKNOWN_OUTCOME", "HOSTOPS_UNKNOWN_OUTCOME"}:
        lookup = hostops_application_request("request.status", role, delegation,
                                            operation_id, operation_id, target=target)
        prior = lookup.get("receipt")
        if lookup.get("accepted") is True and isinstance(prior, dict) and prior.get("request_id") == operation_id:
            receipt = prior
    return receipt


def _hostops_receipt_code(receipt):
    code = receipt.get("code")
    return code if isinstance(code, str) and re.fullmatch(r"[A-Z_]{1,64}", code) else "UNKNOWN"


def _read_hostops_deployment_profile(path, repository):
    from maintenance import LIFECYCLE_AGENT_PURGE_ROLES

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
             and not info.st_mode & 0o077 and info.st_size <= 4096, "HostOps 部署配置权限或类型不安全")
        raw = stream.read(4097)
    need(len(raw) <= 4096, "HostOps 部署配置超出大小限制")
    data = json.loads(raw)
    need(type(data) is dict and set(data) == {"schema", "repository", "environments"}
         and type(data["schema"]) is int and data["schema"] == 1 and data["repository"] == repository
         and type(data["environments"]) is dict and set(data["environments"]) == {"main", "preview"},
         "HostOps 部署配置与目标仓库不匹配")
    scopes = {}
    for environment, scope in data["environments"].items():
        required = {"generation", "delegation_file"}
        allowed = required | {"advance_id"}
        if environment == "preview":
            allowed |= {"registration_ids", "removal_ids", "purge_ids"}
        need(type(scope) is dict and required <= set(scope) <= allowed
             and type(scope["delegation_file"]) is str and Path(scope["delegation_file"]).is_absolute(),
             f"HostOps {environment} 委托配置无效")
        _hostops_service_target(repository, environment, scope["generation"])
        if "advance_id" in scope:
            value = scope["advance_id"]
            need(isinstance(value, str) and str(uuid.UUID(value)) == value, "HostOps 代次推进操作标识无效")
        if "registration_ids" in scope:
            ids = scope["registration_ids"]
            expected = {"register", "credential", "source"}
            need(type(ids) is dict and expected <= set(ids) <= expected | {"prepare"}
                 and all(isinstance(value, str) and str(uuid.UUID(value)) == value for value in ids.values())
                 and len(set(ids.values())) == len(ids), "HostOps Preview 注册操作标识无效")
        if "removal_ids" in scope:
            ids = scope["removal_ids"]
            need(type(ids) is dict and set(ids) == {"quiesce", "drain", "unregister"}
                 and all(isinstance(value, str) and str(uuid.UUID(value)) == value for value in ids.values())
                 and len(set(ids.values())) == len(ids), "HostOps Preview 注销操作标识无效")
        if "purge_ids" in scope:
            ids = scope["purge_ids"]
            need(type(ids) is dict and ids and set(ids) <= LIFECYCLE_AGENT_PURGE_ROLES
                 and all(isinstance(value, str) and str(uuid.UUID(value)) == value for value in ids.values())
                 and len(set(ids.values())) == len(ids), "HostOps Preview 彻底清理操作标识无效")
        scopes[environment] = {**scope, "delegation_file": Path(scope["delegation_file"])}
    need(scopes["main"]["delegation_file"] != scopes["preview"]["delegation_file"],
         "HostOps Main 和 Preview 必须使用独立委托")
    return scopes


def _activate_hostops_successor(root, repository, previous, successor):
    import application_resources

    def inspect(environment, scope):
        target = _hostops_service_target(repository, environment, scope["generation"])
        request_id = str(uuid.uuid4())
        response = hostops_application_request("generation.plan", "generation", scope["delegation_file"],
                                              request_id, request_id, target=target)
        observation = response.get("observation")
        need(response.get("accepted") is True and isinstance(observation, dict)
             and observation.get("resource") == "generation" and observation.get("generation") == scope["generation"]
             and observation.get("state") in {"active", "planned"},
             f"HostOps {environment} 后继代次未获得预授权（{_hostops_receipt_code(response)}）")
        return observation["state"]

    with initialization_lock(application_lock_path(root.parent, repository)):
        manifest = application_resources.load_manifest(root, expected_repository=repository)
        states = {}
        for environment, scope in successor.items():
            need(scope["generation"] == previous[environment]["generation"] + 1,
                 "HostOps 重装仅能激活已批准的下一代注册")
            states[environment] = inspect(environment, scope)
        if all(state == "active" for state in states.values()):
            return
        _require_hostops_retired_app(manifest)
        for environment, state in states.items():
            if state == "active":
                continue
            scope = previous[environment]
            operation_id = scope.get("advance_id")
            need(operation_id is not None, "缺少宿主已批准的代次推进标识")
            target = _hostops_service_target(repository, environment, scope["generation"])
            response = hostops_application_request("generation.advance", "generation", scope["delegation_file"],
                                                  operation_id, operation_id, target=target)
            need(inspect(environment, successor[environment]) == "active",
                 f"HostOps {environment} 后继代次未激活（{_hostops_receipt_code(response)}）")


def hostops_deploy_prepared(repository, profile):
    """Resume the existing deployment phase using pre-authorized system jobs."""
    import application_resources

    need(re.fullmatch(REPO_PATTERN, repository or "") and repository == repository.lower()
         and repository != "layho/web-app-init-base-env", "HostOps 部署需要专属应用仓库")
    need(sys.platform == "darwin" and os.getuid() != 0, "HostOps 部署需要 macOS 非 root 应用账户")
    scopes = _read_hostops_deployment_profile(profile, repository)
    root = application_directory(Path.home(), repository)
    with initialization_lock(application_lock_path(root.parent, repository)):
        manifest = application_resources.load_manifest(root, expected_repository=repository)
        need(manifest["state"] in {"provisioning", "ready"} and manifest["provider"] == _forge_provider(),
             "应用清单的状态或平台与本次部署不一致")
        if manifest["provider"] == "gitea" and "registration_ids" in scopes["preview"]:
            need("prepare" in scopes["preview"]["registration_ids"], "缺少已批准的 HostOps 自动化准备标识")
        identity = manifest["app_identity"]
        path = root / ".app-init.json"
        need(not path.is_symlink(), "应用 metadata 文件类型不安全")
        meta = json.loads(path.read_text(encoding="utf-8"))
        need(type(meta) is dict and {"repository", "label", "port", "domain"} <= set(meta),
             "应用 metadata 缺少部署身份")
        pre = preview_metadata(meta)
        need(meta.get("repository") == repository and meta.get("label") == identity["label"]
             and all(isinstance(identity.get(environment), dict)
                     and all(values.get(key) == identity[environment].get(key) for key in ("port", "domain"))
                     for environment, values in (("main", meta), ("preview", pre))),
             "应用 metadata 与资源清单不一致")
        remote = git(root, "remote", "get-url", "origin")
        allowed_remote = {forge_remote(repository)}
        if manifest["provider"] == "github":
            allowed_remote.add(f"git@github.com:{repository}.git")
        need(remote in allowed_remote, "应用 Git remote 与已登记仓库不一致")
        for environment, values in (("main", meta), ("preview", pre)):
            _verify_hostops_deployment_plan(values, environment, scopes[environment])
        config_path = Path.home() / ".config" / "app-init" / "cloudflare.json"
        need(config_path.is_file(), "缺少应用初始化时使用的 Cloudflare 配置")
        config = load_cloudflare_config(config_path)
        need(all(config.get(key) == value for key, value in identity["cloudflare"].items()),
             "Cloudflare 配置与应用资源清单不一致")
        token = configured_gitea_token() if manifest["provider"] == "gitea" else os.getenv("APP_INIT_TOKEN", "")
        need(re.fullmatch(r"[A-Za-z0-9_-]{20,300}", token), "缺少已配置的应用代码平台凭据")
        username, password = existing_admin_credentials()
        preview_root, preview_config = deploy_application_environments(
            root, meta, password, username, token, config, remote,
            github_login=manifest["provider"] == "github" and remote.startswith("https://"), hostops=scopes)
        state = "deployed"
        if "registration_ids" in scopes["preview"]:
            connect_application_automation(root, preview_root, meta, preview_config, token,
                                           gitea=manifest["provider"] == "gitea", hostops=scopes["preview"])
            state = "ready"
        return {"repository": repository, "state": state,
                "main_sha": git(root, "rev-parse", "HEAD"),
                "preview_sha": git(preview_root, "rev-parse", "HEAD")}


def hostops_agent_status(repository, generation, delegation_file):
    """Resolve a registration from the durable app-init request without a controller token."""
    import application_resources

    target = _hostops_service_target(repository, "preview", generation)
    manifest = application_resources.load_manifest(application_directory(Path.home(), repository),
                                                   expected_repository=repository)
    entry = manifest.get("lifecycle", {}).get("agent/preview")
    need(entry is not None, "应用清单中没有已登记的 Agent 注册请求")
    known = entry.get("registration_generation")
    need(known is None or known == generation, "批准代次与应用清单中的 Agent 代次不一致")
    identity = entry["identity"]
    request_id = entry["registration_request_id"]
    target.update(provider=identity["provider"], forge_instance=identity["forge_instance"])
    receipt = hostops_application_request("agent.status", "registration", delegation_file,
                                         request_id, str(uuid.uuid4()), target=target)
    if receipt.get("accepted") is True:
        _validate_lifecycle_response(receipt.get("registration"), identity, generation=generation,
                                     registration_request_id=request_id, expected_states=None)
    return receipt


def hostops_application_request(operation, resource, delegation_file, request_id, correlation_id, *,
                                target=None, application_token=None, plan=False, credentials=None):
    """Use the scoped local interface and preserve journaled identifiers on retry."""
    from deploy.agent_service.client import RequestError, ServiceUnavailable, request

    read_only = plan or operation in {
        "service.status", "service.plan", "service.uninstall.plan", "request.status", "agent.status",
        "resource.cleanup.plan", "generation.plan"}
    if operation not in {"service.status", "request.status"} and target is None:
        return {"accepted": False, "code": "HOSTOPS_TARGET_REQUIRED"}
    try:
        fd = os.open(delegation_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > 64):
                return {"accepted": False, "code": "HOSTOPS_DELEGATION_UNSAFE"}
            token = stream.read(65).decode("ascii").strip()
    except (OSError, UnicodeError):
        return {"accepted": False, "code": "HOSTOPS_DELEGATION_UNAVAILABLE"}
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return {"accepted": False, "code": "HOSTOPS_DELEGATION_UNAVAILABLE"}
    body = {"operation": operation, "resource_id": resource,
            "request_id": request_id, "correlation_id": correlation_id}
    if target is not None:
        body["target"] = target
    if application_token is not None:
        body["application_token"] = application_token
    if credentials is not None:
        body["credentials"] = credentials
    if plan:
        body["plan"] = True
    options = {"timeout": 32} if operation in {"resource.cleanup", "resource.cleanup.plan", "automation.prepare"} else {}
    try:
        response = request(_agent_service_socket_path(), "/v1/hostops/application-lifecycle",
                           token=token, data=body, **options)
    except RequestError as error:
        code = {403: "HOSTOPS_AUTH_DENIED", 404: "HOSTOPS_PROTOCOL_UNSUPPORTED",
                409: "HOSTOPS_GENERATION_UNVERIFIED"}.get(error.status, "HOSTOPS_UNAVAILABLE")
        if error.status == 403 and str(error) == "hostops_delegation_expired":
            code = "HOSTOPS_DELEGATION_EXPIRED"
        if error.status == 404 and str(error) == "registration_not_found":
            code = "HOSTOPS_REGISTRATION_NOT_FOUND"
        if not read_only and error.status >= 500 and str(error) not in {
                "hostops_busy", "hostops_delegation_unavailable", "hostops_policy_fence_unavailable",
                "hostops_registration_unavailable", "hostops_unavailable"}:
            code = "HOSTOPS_UNKNOWN_OUTCOME"
        return {"accepted": False, "code": code}
    except ServiceUnavailable:
        return {"accepted": False, "code": "HOSTOPS_UNAVAILABLE" if read_only else "HOSTOPS_UNKNOWN_OUTCOME"}
    if response.get("schema") != 2 or type(response.get("accepted")) is not bool:
        return {"accepted": False, "code": "HOSTOPS_PROTOCOL_UNSUPPORTED" if read_only else "HOSTOPS_UNKNOWN_OUTCOME"}
    if response["accepted"] and (response.get("request_id") != request_id
                                 or response.get("correlation_id") != correlation_id):
        return {"accepted": False, "code": "HOSTOPS_RECEIPT_MISMATCH" if read_only else "HOSTOPS_UNKNOWN_OUTCOME"}
    return response


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed-only", action="store_true", help="仅在 GitHub 初始化仓库")
    parser.add_argument("--install-deps", action="store_true", help="用 Homebrew 安装缺失的部署依赖")
    parser.add_argument("--github-https", action="store_true", help="通过 GitHub 浏览器登录初始化仓库")
    parser.add_argument("--gitea", action="store_true", help="使用本机 Gitea 初始化新应用")
    parser.add_argument("--hostops-service-status", choices=["web", "db", "updater", "feedback"],
                        help="用独立委托只读查询已登记的应用服务")
    parser.add_argument("--hostops-agent-status", action="store_true", help="核对应用清单中的 Agent 注册请求")
    parser.add_argument("--hostops-deploy-prepared", type=Path, metavar="PROFILE",
                        help="使用专属授权恢复已准备应用的 Main/Preview 部署阶段")
    parser.add_argument("--hostops-service-plan", choices=["main", "preview"],
                        help="预检指定环境的固定服务模板")
    parser.add_argument("--hostops-service-action",
                        choices=["install", "uninstall", "start", "stop", "restart", "receipt"],
                        help="操作已登记的应用服务，或查询原操作回执")
    parser.add_argument("--hostops-environment", choices=["main", "preview"], help="HostOps 服务控制的已批准环境")
    parser.add_argument("--hostops-resource", choices=["web", "db", "updater", "feedback"],
                        help="HostOps 服务控制的资源")
    parser.add_argument("--hostops-generation", type=int, help="HostOps 服务操作的已批准注册代次")
    parser.add_argument("--hostops-delegation-file", type=Path, help="专属委托的私有文件")
    parser.add_argument("--hostops-operation-id", help="HostOps 服务操作或恢复 Agent 自动化的稳定操作标识")
    parser.add_argument("--host-preflight", action="store_true", help="只读检查当前宿主的平台、依赖及可用磁盘")
    parser.add_argument("--control-adapter", choices=["status", "plan", "record"], help="只运行隔离生命周期适配器")
    parser.add_argument("--plan", action="store_true", help="只读生成初始化计划与冲突检测，不写入")
    parser.add_argument("--repo", help="计划模式仓库 owner/repo（仅与 --plan 连用）")
    parser.add_argument("--domain", help="计划模式正式域名（仅与 --plan 连用）")
    parser.add_argument("--title", help="计划模式应用显示名称（仅与 --plan 连用）")
    parser.add_argument("--uninstall", action="store_true", help="基于应用资源登记生成卸载计划；默认只读")
    parser.add_argument("--hostops-profile", type=Path, help="普通卸载的已批准 HostOps 配置")
    parser.add_argument("--hostops-init-profile", type=Path, help="使用独立 HostOps 授权完成正常应用初始化")
    parser.add_argument("--hostops-previous-profile", type=Path, help="重装前使用已批准的旧代次配置激活后继代次")
    parser.add_argument("--restore-lifecycle", action="store_true",
                        help="恢复失败/中断卸载时已隔离的公共自动化；需要精确确认仓库")
    parser.add_argument("--apply-uninstall", action="store_true", help="执行已确认的应用卸载")
    parser.add_argument("--purge-data", action="store_true", help="彻底删除本机应用源码、数据库及配置")
    parser.add_argument("--confirm-repository", help="普通卸载时精确确认 owner/repo")
    parser.add_argument("--confirm-purge", help="彻底卸载时输入 DELETE owner/repo")
    parser.add_argument("--confirm-plan", help="执行卸载时确认 dry-run 输出的计划 SHA256")
    args = parser.parse_args()
    if args.hostops_agent_status:
        status_options = {"hostops_agent_status", "hostops_delegation_file", "hostops_generation", "repo"}
        if any(value for key, value in vars(args).items() if key not in status_options):
            parser.error("--hostops-agent-status must run alone")
        if not args.hostops_delegation_file or not args.repo or not args.hostops_generation:
            parser.error("--hostops-agent-status requires --repo, --hostops-generation and --hostops-delegation-file")
        try:
            result = hostops_agent_status(args.repo, args.hostops_generation, args.hostops_delegation_file)
        except (OSError, RuntimeError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("accepted") is True else 1
    if args.hostops_service_plan:
        plan_options = {"hostops_service_plan", "hostops_delegation_file", "hostops_generation", "repo"}
        if any(value for key, value in vars(args).items() if key not in plan_options):
            parser.error("--hostops-service-plan must run alone")
        if not args.hostops_delegation_file or not args.repo or not args.hostops_generation:
            parser.error("--hostops-service-plan requires --repo, --hostops-generation and --hostops-delegation-file")
        try:
            result = hostops_service_plan(args.repo, args.hostops_service_plan, args.hostops_generation,
                                          args.hostops_delegation_file)
        except RuntimeError as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["accepted"] else 1
    if args.hostops_service_action:
        service_options = {"hostops_service_action", "hostops_environment", "hostops_resource",
                           "hostops_delegation_file", "hostops_generation", "hostops_operation_id", "repo"}
        if any(value for key, value in vars(args).items() if key not in service_options):
            parser.error("--hostops-service-action must run alone")
        if not args.hostops_delegation_file or not args.hostops_resource or not args.hostops_operation_id:
            parser.error("--hostops-service-action requires --hostops-resource, --hostops-operation-id and --hostops-delegation-file")
        if args.hostops_service_action in {"start", "stop", "restart"} and args.hostops_resource not in {"web", "db"}:
            parser.error("start, stop and restart require a web or db resource")
        try:
            target = _hostops_service_target(args.repo, args.hostops_environment, args.hostops_generation)
            operation_id = str(uuid.UUID(args.hostops_operation_id))
        except (RuntimeError, ValueError) as error:
            parser.error(str(error))
        operation = "request.status" if args.hostops_service_action == "receipt" else f"service.{args.hostops_service_action}"
        if operation == "service.uninstall":
            plan_id = str(uuid.uuid4())
            plan = hostops_application_request("service.uninstall.plan", args.hostops_resource,
                                               args.hostops_delegation_file, plan_id, plan_id, target=target)
            if plan.get("accepted") is not True:
                print(json.dumps(plan, ensure_ascii=False))
                return 1
        result = hostops_application_request(operation, args.hostops_resource, args.hostops_delegation_file,
                                             operation_id, operation_id, target=target)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("accepted") is True else 1
    if args.hostops_environment or args.hostops_resource:
        parser.error("--hostops-environment and --hostops-resource require --hostops-service-action")
    if args.hostops_generation is not None:
        parser.error("--hostops-generation requires a HostOps status, plan or service action")
    if args.hostops_service_status or (args.hostops_delegation_file and not args.restore_lifecycle):
        if not (args.hostops_service_status and args.hostops_delegation_file):
            parser.error("--hostops-service-status and --hostops-delegation-file must be paired")
        if any(value for key, value in vars(args).items()
               if key not in {"hostops_service_status", "hostops_delegation_file"}):
            parser.error("--hostops-service-status must run alone")
        result = hostops_service_status(args.hostops_service_status, args.hostops_delegation_file)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("accepted") is True else 1

    if args.gitea:
        os.environ.setdefault("APP_FORGE_PROVIDER", "gitea")
        os.environ.setdefault("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    if args.hostops_profile and not args.uninstall:
        parser.error("--hostops-profile requires --uninstall")
    if args.hostops_init_profile and (args.seed_only or args.uninstall or args.restore_lifecycle or args.plan
                                     or args.host_preflight or args.control_adapter or args.install_deps):
        parser.error("--hostops-init-profile requires the normal initialization path")
    if args.hostops_previous_profile and not args.hostops_init_profile:
        parser.error("--hostops-previous-profile requires --hostops-init-profile")
    if args.hostops_deploy_prepared:
        allowed = {"hostops_deploy_prepared", "repo", "confirm_repository", "gitea"}
        if any(value for key, value in vars(args).items() if key not in allowed):
            parser.error("--hostops-deploy-prepared must run alone")
        if not args.repo or args.confirm_repository != args.repo:
            parser.error("--hostops-deploy-prepared requires --repo and matching --confirm-repository")
        try:
            result = hostops_deploy_prepared(args.repo, args.hostops_deploy_prepared)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f"HostOps 部署未完成：{type(error).__name__}: {error}", file=sys.stderr)
            return 1
    if args.restore_lifecycle:
        if not args.repo or args.confirm_repository != args.repo:
            parser.error("--restore-lifecycle requires --repo OWNER/REPO --confirm-repository OWNER/REPO")
        if args.uninstall or args.apply_uninstall or args.purge_data or args.confirm_purge or args.confirm_plan \
                or args.plan or args.domain or args.title or args.seed_only or args.install_deps \
                or args.github_https or args.host_preflight or args.control_adapter:
            parser.error("--restore-lifecycle cannot be combined with initialization or uninstall options")
        if (args.hostops_delegation_file is None) != (args.hostops_operation_id is None):
            parser.error("scoped recovery requires --hostops-delegation-file and --hostops-operation-id")
        try:
            result = restore_application_lifecycle(args.repo, confirmation=args.confirm_repository,
                                                   delegation_file=args.hostops_delegation_file,
                                                   operation_id=args.hostops_operation_id)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f"自动化恢复未完成：{type(error).__name__}: {error}", file=sys.stderr)
            return 1
    if args.hostops_operation_id is not None:
        parser.error("--hostops-operation-id requires --restore-lifecycle")
    if args.uninstall:
        if not args.repo:
            parser.error("--uninstall requires --repo OWNER/REPO")
        if args.plan or args.domain or args.title or args.seed_only or args.install_deps \
                or args.github_https or args.host_preflight or args.control_adapter:
            parser.error("--uninstall cannot be combined with initialization options")
        if args.apply_uninstall and not args.purge_data and args.confirm_repository != args.repo:
            parser.error("--apply-uninstall requires --confirm-repository OWNER/REPO")
        if args.apply_uninstall and not re.fullmatch(r"[a-f0-9]{64}", args.confirm_plan or ""):
            parser.error("--apply-uninstall requires --confirm-plan SHA256 from the reviewed dry-run")
        if args.apply_uninstall and args.purge_data and args.confirm_purge != "DELETE " + args.repo:
            parser.error("purge requires --confirm-purge 'DELETE OWNER/REPO'")
        if args.purge_data and args.apply_uninstall and args.confirm_repository:
            parser.error("use --confirm-purge instead of --confirm-repository for purge")
        try:
            options = {} if args.hostops_profile is None else {"hostops_profile": args.hostops_profile}
            result = uninstall_application(
                args.repo, apply=args.apply_uninstall, purge_data=args.purge_data,
                confirmation=args.confirm_purge if args.purge_data else args.confirm_repository,
                expected_plan_sha256=args.confirm_plan, **options)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f"卸载未完成：{type(error).__name__}: {error}", file=sys.stderr)
            return 1
    if args.apply_uninstall or args.purge_data or args.confirm_repository or args.confirm_purge or args.confirm_plan:
        parser.error("uninstall options require --uninstall")
    if args.host_preflight:
        if args.install_deps or args.seed_only or args.github_https or args.control_adapter or args.plan:
            parser.error("--host-preflight must run alone")
        if args.repo or args.domain or args.title:
            parser.error("--repo/--domain/--title require --plan")
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(SOURCE))
        from app.control_lifecycle.platform import host_preflight
        report = host_preflight()
        integration_report, integrations_ok = integration_preflight(gitea=args.gitea)
        report["integrations"] = integration_report
        report["checks_passed"] = report["checks_passed"] and integrations_ok
        print(json.dumps(report, sort_keys=True))
        return 0 if report["checks_passed"] else 2
    if args.control_adapter:
        if args.plan or args.repo or args.domain or args.title:
            parser.error("--control-adapter must run alone")
        return _control_adapter(args.control_adapter)
    if args.plan:
        if args.install_deps or args.seed_only or args.github_https:
            parser.error("--plan must run alone")
        return plan_command(args)
    if args.repo or args.domain or args.title:
        parser.error("--repo/--domain/--title require --plan")
    os.umask(0o077)
    progress_root = None
    try:
        print("app-init | 修复版 R3（支持单独补验公网）", flush=True)
        print(f"运行基座 SHA：{git(SOURCE, 'rev-parse', 'HEAD')}", flush=True)
        need(args.seed_only or (sys.platform == "darwin" and os.getuid() != 0), "完整初始化请用 macOS 的普通管理员账户运行")
        if not args.seed_only:
            check_dependencies(args.install_deps)
        interactive = sys.stdin.isatty()
        def prompt(label, env_name, *, secret=False):
            value = os.getenv(env_name, "")
            if value:
                return value
            need(interactive, f"非交互初始化需要设置 {env_name}")
            return getpass(label) if secret else input(label)
        gitea = _forge_provider() == "gitea"
        repo_name = prompt("代码平台仓库 (owner/repo)：" if gitea else "GitHub 仓库 (owner/repo)：", "APP_INIT_REPO").strip()
        need(re.fullmatch(REPO_PATTERN, repo_name), "仓库格式应为 owner/repo")
        repo_name = repo_name.lower()
        scopes = _read_hostops_deployment_profile(args.hostops_init_profile, repo_name) if args.hostops_init_profile else None
        deployment_options = {} if scopes is None else {"hostops": scopes}
        automation_options = {} if scopes is None else {"hostops": scopes["preview"]}
        if scopes is not None:
            need(gitea and "prepare" in scopes["preview"].get("registration_ids", {}),
                 "HostOps 无人值守初始化需要 Gitea 和完整的 Preview 自动化登记授权")
        ssh_remote = f"git@github.com:{repo_name}.git"
        https_remote = f"https://github.com/{repo_name}.git"
        remote = forge_remote(repo_name) if gitea else (https_remote if args.github_https else ssh_remote)
        # Existing repositories skip the seed branch below, so decide the
        # transport credential mode before that conditional as well.
        github_login = (not gitea) and remote == https_remote
        root = application_directory(Path.home(), repo_name)
        progress_root = root
        apps = root.parent
        print(f"应用安装目录：{root}", flush=True)
        if root.exists():
            existing_remote = git(root, "remote", "get-url", "origin")
            need(existing_remote == remote, "本地应用仓库不匹配")
        elif not args.seed_only and not gitea and args.github_https:
            require_github_push(repo_name, args.install_deps)
        domain = prompt("正式域名：", "APP_INIT_DOMAIN").strip().lower()
        need(re.fullmatch(DOMAIN_PATTERN, domain), "域名格式不正确")
        label = "com.appinit." + hashlib.sha256(repo_name.lower().encode()).hexdigest()[:12]
        approved_ports = None
        if scopes is not None:
            if args.hostops_previous_profile:
                previous = _read_hostops_deployment_profile(args.hostops_previous_profile, repo_name)
                _activate_hostops_successor(root, repo_name, previous, scopes)
            approved_ports = (
                _approved_hostops_port(repo_name, label, "main", scopes["main"]),
                _approved_hostops_port(repo_name, label + ".preview", "preview", scopes["preview"]),
            )
            need(approved_ports[1] == approved_ports[0] + 1000, "HostOps 批准端口对与应用端口规则不一致")
        retained_identity = None
        metadata_path = root / ".app-init.json"
        if not metadata_path.is_file():
            retained_identity = _retained_application_identity(root, repo_name)
            if retained_identity is not None:
                need(domain == retained_identity["domain"],
                     "此仓库的远程 Main/Preview 与已卸载本地登记使用不同域名；拒绝覆盖原应用身份")
                label = retained_identity["label"]
        title = repo_name.split("/")[1]
        requested_title = os.getenv("APP_INIT_TITLE", "").strip()
        if not requested_title and interactive:
            requested_title = input(f"应用名称（默认 {title}）：").strip()
        title = requested_title or title
        need(0 < len(title) <= 128, "应用名称长度须为 1–128 个字符")
        # Re-runs retain recorded ports even while this app's own services listen there.
        # New applications default to one formal environment. An existing file
        # without runtime_mode, and a retained identity, keep the Preview pair.
        keep_preview = True
        if metadata_path.is_file():
            existing_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            need(existing_metadata.get("repository") == repo_name
                 and existing_metadata.get("domain") == domain, "已有应用配置与输入不一致")
            keep_preview = existing_metadata.get("runtime_mode") != "single"
            port = existing_metadata.get("port")
            need(type(port) is int and 18000 <= port < 29000, "已有应用端口配置无效")
            environment_rows = existing_metadata.get("environments") or {}
            preview_port = (environment_rows.get("preview") or {}).get("port", port + 1000)
            if keep_preview:
                need(type(preview_port) is int and 18000 <= preview_port < 29000 and preview_port != port,
                     "已有 Preview 端口配置无效")
                need((environment_rows.get("preview") or {}).get("domain", preview_domain(domain))
                     == preview_domain(domain), "已有 Preview 域名配置与正式域名不匹配")
        elif retained_identity is not None:
            port = retained_identity["port"]
            preview_port = retained_identity["preview_port"]
            need(18000 <= port < 29000 and 18000 <= preview_port < 29000 and port != preview_port,
                 "已卸载应用端口登记无效；拒绝生成新身份")
        elif approved_ports is not None:
            port, preview_port = approved_ports
            need(all(probe_port(value) == "free" for value in approved_ports), "HostOps 批准端口已被占用")
        else:
            keep_preview = False
            port, preview_port = find_environment_ports(
                18000 + int(label.rsplit(".", 1)[-1], 16) % 8000,
                home=Path.home(), repository=repo_name,
                resource_root=app_init_resource_root(Path.home()))
        need(approved_ports is None or approved_ports == (port, preview_port),
             "HostOps 批准端口与已有应用登记不一致")
        apps.mkdir(parents=True, exist_ok=True)
        if not args.seed_only and (root / "frontend/dist/index.html").is_file():
            if scopes is not None or input("已有构建，仅补验公网登录和反馈？[Y/n]：").strip().lower() in ("", "y", "yes"):
                meta = json.loads((root / ".app-init.json").read_text())
                need(meta["repository"] == repo_name and meta["domain"] == domain, "输入与现有应用不一致")
                username, password = existing_admin_credentials()
                with initialization_lock(application_lock_path(apps, repo_name)):
                    token = configured_gitea_token() if gitea else ""
                    if gitea:
                        need(bool(token), "未找到现有 Gitea Token；请先恢复仓库授权后再执行幂等核对")
                    meta = json.loads((root / ".app-init.json").read_text(encoding="utf-8"))
                    initialize_app_resource_manifest(
                        root, meta, preview_metadata(meta), load_cloudflare_config(
                            Path.home() / ".config" / "app-init" / "cloudflare.json"))
                    preview_root, preview_meta = deploy_application_environments(
                        root, meta, password, username, token, load_cloudflare_config(
                            Path.home() / ".config" / "app-init" / "cloudflare.json"), remote,
                        github_login=(not gitea and remote == https_remote), **deployment_options)
                    connect_application_automation(root, preview_root, meta, preview_meta, token,
                                                   gitea=gitea, **automation_options)
                return 0
        config = None
        if not args.seed_only:
            config_path = Path.home() / ".config" / "app-init" / "cloudflare.json"
            need(scopes is None or config_path.is_file(), "HostOps 初始化需要现有 Cloudflare 配置")
            config = load_cloudflare_config(config_path)
            # Detect domain/tunnel conflicts before creating a repository or
            # prompting for credentials. A used domain must fail cleanly while
            # the host is still untouched.
            map_domain(config, domain, port)
            if keep_preview:
                map_domain(config, preview_domain(domain), preview_port)
            if scopes is not None and os.getenv("APP_INIT_PASSWORD_FILE"):
                username, password = existing_admin_credentials()
            else:
                username = prompt("管理员用户名：", "APP_INIT_USERNAME").strip()
                need(0 < len(username) <= 128, "管理员用户名不能为空")
                password = prompt("管理员密码（隐藏输入）：", "APP_INIT_PASSWORD", secret=True)
                need(12 <= len(password) <= 256, "密码须为 12–256 个字符")
            if gitea:
                token = configured_gitea_token()
                if not token:
                    token = prompt("未发现宿主 Gitea Token，请选择输入（隐藏输入）：",
                                   "APP_INIT_TOKEN", secret=True).strip()
                need(re.fullmatch(r"[A-Za-z0-9_-]+", token), "仓库 Token 格式不正确")
                os.environ["APP_FORGE_TOKEN"] = token
                permissions = "仓库写权限 + Issues 读写"
            else:
                permissions = "Issues 读写 + Contents 读取" if remote == https_remote else "Issues 读写"
                token = getpass(f"目标仓库 GitHub Token（{permissions}，隐藏输入）：").strip()
                need(re.fullmatch(r"[A-Za-z0-9_-]+", token), "仓库 Token 格式不正确")
        if args.seed_only and gitea:
            token = configured_gitea_token()
            if not token:
                token = prompt("未发现宿主 Gitea Token，请选择输入（隐藏输入）：",
                               "APP_INIT_TOKEN", secret=True).strip()
            need(re.fullmatch(r"[A-Za-z0-9_-]+", token), "仓库 Token 格式不正确")
            os.environ["APP_FORGE_TOKEN"] = token
            ensure_forge_repository(repo_name, token)
        with initialization_lock(application_lock_path(apps, repo_name)):
            manifest_meta = (json.loads(metadata_path.read_text(encoding="utf-8"))
                             if metadata_path.is_file() else {
                                 "repository": repo_name, "domain": domain, "label": label,
                                 "port": port, "title": title})
            initialize_app_resource_manifest(
                root, manifest_meta, preview_metadata(manifest_meta), config)
            is_new_app = not root.exists()
            if (not args.seed_only and not (root / ".env").is_file()
                    and not (preview_checkout_directory(root) / ".env").is_file()):
                if keep_preview and (metadata_path.is_file() or scopes is not None):
                    try:
                        reserve_environment_ports(Path.home(), repo_name, label, port, preview_port)
                    except RuntimeError as error:
                        raise RuntimeError(f"恢复应用记录的端口对失败：{error}") from None
                elif metadata_path.is_file() or not keep_preview:
                    reserve_main_port(Path.home(), label, port)
                else:
                    port, preview_port = select_and_reserve_environment_ports(
                        Path.home(), repo_name, label, port, config, domain,
                        before_reserve=lambda main_port, pre_port: revise_app_resource_ports(
                            root, main_port, pre_port))
            if gitea and not args.seed_only:
                ensure_forge_repository(repo_name, token)
                require_github_push(repo_name, install=False)
            if is_new_app:
                refs = git(SOURCE, "ls-remote", remote, github_login=github_login)
                with TemporaryDirectory(prefix=".app-init-", dir=apps) as path:
                    staging = Path(path) / "repo"
                    if not refs and config:
                        map_domain(config, domain, port)
                    seed(SOURCE, remote, staging, repo_name, title, domain, port, label, github_login=github_login)
                    staging.rename(root)
                    record_init_progress(root, "repository", "complete", git(root, "rev-parse", "HEAD"))
            meta = json.loads((root / ".app-init.json").read_text(encoding="utf-8"))
            need(meta.get("repository") == repo_name and meta.get("domain") == domain
                 and meta.get("label") == label and 18000 <= meta.get("port", 0) < 29000, "现有应用配置与输入不一致")
            need(git(root, "remote", "get-url", "origin") == remote, "本地应用仓库不匹配")
            configure_github_transport(root, remote)
            if args.seed_only:
                print(f"已生成应用基座：{forge_web(repo_name)}")
            else:
                if gitea:
                    configure_service_git(root, repo_name, token, "")
                elif remote == https_remote:
                    configure_service_git(root, repo_name, token, github_proxy_url())
                sync_rollback_test_fix(root)
                preview_root, preview_meta = deploy_application_environments(
                    root, meta, password, username, token, config, remote,
                    github_login=github_login, **deployment_options)
                preview_agent_meta = dict(preview_meta, environment="preview")
                connect_application_automation(root, preview_root, meta, preview_agent_meta, token,
                                               gitea=gitea, **automation_options)
            if args.seed_only:
                record_init_progress(root, "repository_seed", "complete")
        return 0
    except (RuntimeError, OSError, ValueError, KeyError, EOFError, subprocess.SubprocessError) as error:
        if progress_root is not None and Path(progress_root).is_dir():
            try:
                record_init_progress(progress_root, "initialization", "failed",
                                     type(error).__name__ + ": " + str(error))
            except (OSError, RuntimeError, ValueError):
                pass
            try:
                sys.path.insert(0, str(APP_INIT_DIR))
                import application_resources
                if application_resources.manifest_path(progress_root).is_file():
                    application_resources.record(progress_root, state="provisioning",
                                                 error=type(error).__name__ + ": " + str(error))
            except (OSError, RuntimeError, ValueError):
                pass
            finally:
                if sys.path and sys.path[0] == str(APP_INIT_DIR):
                    sys.path.pop(0)
        elif progress_root is not None:
            sys.path.insert(0, str(APP_INIT_DIR))
            try:
                import application_resources
                if application_resources.manifest_path(progress_root).is_file():
                    application_resources.record(progress_root, state="provisioning",
                                                 error=type(error).__name__ + ": " + str(error))
            except (OSError, RuntimeError, ValueError):
                pass
            finally:
                if sys.path and sys.path[0] == str(APP_INIT_DIR):
                    sys.path.pop(0)
        print(f"初始化中止：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
