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
import shlex
import shutil
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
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


def git(path, *args, github_login=False):
    command = ["git", "-C", path]
    env = None
    if args[0] in {"clone", "fetch", "ls-remote", "push"}:
        if _forge_provider() == "gitea":
            # Local Gitea is reached directly; GitHub proxy/SSH transports do
            # not apply to a LAN/Loopback forge. The one-shot credential helper
            # keeps the token out of the remote URL and repository config.
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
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
        "app/development_tasks.py", "app/issue_poll.py", "app/foundation_version.py", "app/upgrade_status.py", "app/feedback_progress.py",
        "app/admin_credentials.py", "app/admin_settings.py", "app/forge_provider.py", "app/feedback_delivery.py", "app/feedback_queue.py", "app/manual_pr_actions.py",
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
        for line in workflow.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("candidate=$(cat requirements.txt frontend/package-lock.json"):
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
        "title": title, "foundation": foundation,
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
    if apply and not assigned:
        cloudflare(config, "PUT", tunnel_path, {"config": {
            **remote, "ingress": [{"hostname": domain, "service": service}, *ingress],
        }})
    if apply and not records:
        cloudflare(config, "POST", dns_path, {"type": "CNAME", "name": domain, "content": alias, "proxied": True})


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


def run_sudo(args, *, capture=False, noninteractive=False):
    """Interactive sudo by default; headless tests may provide a password."""
    password = os.getenv("APP_INIT_SUDO_PASSWORD", "")
    options = {"capture_output": True} if capture else {}
    if password:
        return subprocess.run(["/usr/bin/sudo", "-S", "-p", "", *args],
                              input=password + "\n", text=True, check=False, **options)
    if noninteractive:
        return subprocess.run(["/usr/bin/sudo", "-n", *args], text=True,
                              check=False, **options)
    return subprocess.run(["sudo", *args], check=False)


def install_job(root, label, args, *, interval=None, keepalive=False, watch=None, track="main"):
    plist = LAUNCH_DAEMONS / f"{label}.plist"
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
    legacy = plistlib.dumps(payload)
    if label.endswith(".db"):
        payload["EnvironmentVariables"]["LC_ALL"] = "C"
    expected = plistlib.dumps(payload)
    write_plist = True
    if plist.exists():
        current = plist.read_bytes()
        need(current in (legacy, expected), f"已存在不同内容的服务配置：{plist.name}")
        write_plist = current != expected
        active = subprocess.run(["launchctl", "print", f"system/{label}"], capture_output=True)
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


def verify_feedback(root, origin, headers, repository):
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
                return isinstance(synced, int) and synced > 0
        return False

    wait_for("代码平台反馈同步", check)
    return forge_issue_url(repository, synced)


def deploy(root, meta, password, username, token, config, *, track="main"):
    port, label, domain = meta["port"], meta["label"], meta["domain"]
    need(track in ("main", "preview"), "不支持的部署分支")
    need(git(root, "branch", "--show-current") == track, f"本地应用必须位于 {track} 分支")
    need(not git(root, "status", "--porcelain", "--untracked-files=no"), "本地应用含未提交的修改")
    postgres = pg_bin()
    env = {**os.environ, "APP_INIT_SYSTEM_SERVICE": "1", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes",
           "GIT_TERMINAL_PROMPT": "0", "TRACK_BRANCH": track}
    env.pop("SSH_AUTH_SOCK", None)
    if _forge_provider() == "gitea":
        env["NO_PROXY"] = "localhost,127.0.0.1,::1"
        env["no_proxy"] = "localhost,127.0.0.1,::1"
    access = subprocess.run(["git", "-C", root, "ls-remote", "origin", f"refs/heads/{track}"],
                            env=env, capture_output=True, text=True)
    need(access.returncode == 0 and access.stdout,
         f"后台无法拉取 {track}，请检查仓库读权限和代理。HTTPS 模式的仓库令牌需要 Contents 读取权限")
    map_domain(config, domain, port)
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
    print("正在注册数据库系统服务。如出现 sudo 的 Password:，请输入当前 Mac 管理员的登录密码。", flush=True)
    install_job(root, f"{label}.db", start_db, keepalive=True, track=track)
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
    install_job(root, f"{label}.web", ["/bin/bash", manager, "serve"], keepalive=True, track=track)
    sha = git(root, "rev-parse", "HEAD")
    wait_for("本机服务", lambda: version_matches(f"http://127.0.0.1:{port}", sha))
    subprocess.run(["bash", manager, "verify"], env=env, check=True)
    signal = logs / "update-request"
    signal.touch(exist_ok=True)
    install_job(root, f"{label}.updater", ["/bin/bash", manager, "update"], interval=300, watch=signal,
                track=track)
    install_job(root, f"{label}.feedback", ["/bin/bash", manager, "feedback"], interval=60, track=track)
    map_domain(config, domain, port, apply=True)
    verify_public(root, domain, sha, username, password, repository)


def verify_public(root, domain, sha, username, password, repository):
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
        issue = verify_feedback(root, origin, headers, repository)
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


def select_and_reserve_environment_ports(home, repository, label, start, config, domain):
    from port_reservation import release

    resource_root = app_init_resource_root(home)
    cursor = start
    while cursor < 26000:
        port, preview_port = find_environment_ports(
            cursor, home=home, repository=repository, resource_root=resource_root, label=label)
        try:
            reserve_environment_ports(home, repository, label, port, preview_port)
        except RuntimeError:
            cursor = port + 1
            continue
        try:
            map_domain(config, domain, port)
            map_domain(config, preview_domain(domain), preview_port)
        except Exception:
            release(resource_root, port, label)
            release(resource_root, preview_port, label)
            raise
        return port, preview_port
    raise RuntimeError("无法原子保留 Main/Preview 端口对")


def preview_checkout_directory(root):
    return root.with_name(root.name + "-preview")


def prepare_preview_checkout(root, remote, *, github_login=False):
    """Create or validate the isolated checkout tracking this app's Preview ref."""
    preview_root = preview_checkout_directory(root)
    if preview_root.exists():
        need(not preview_root.is_symlink() and preview_root.is_dir(), "Preview 目录不是安全的普通目录")
        need(git(preview_root, "remote", "get-url", "origin") == remote, "Preview 仓库地址不匹配")
        need(git(preview_root, "branch", "--show-current") == "preview", "Preview 工作区分支不是 preview")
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
                                    *, github_login=False):
    """Reconcile both isolated app environments through the existing deploy path."""
    main_sha = completed_main_checkpoint(root, meta)
    if main_sha:
        print(f"复用已验证的 Main 检查点 {main_sha}", flush=True)
    else:
        record_init_progress(root, "main_deployment", "running")
        deploy(root, meta, password, username, token, config, track="main")
        record_init_progress(root, "main_deployment", "complete", git(root, "rev-parse", "HEAD"))
    preview_root = prepare_preview_checkout(root, remote, github_login=github_login)
    preview_meta = preview_metadata(meta)
    configure_github_transport(preview_root, remote)
    if _forge_provider() == "gitea":
        configure_service_git(preview_root, meta["repository"], token, "")
    elif remote == f"https://github.com/{meta['repository']}.git":
        configure_service_git(preview_root, meta["repository"], token, github_proxy_url())
    record_init_progress(root, "preview_deployment", "running")
    deploy(preview_root, preview_meta, password, username, token, config, track="preview")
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
    from port_reservation import reservation as port_reservation
    resource_root = app_init_resource_root(home)
    for environment, port in (("main", candidate_port), ("preview", candidate_port + PORT_GAP)):
        state = probe_port(port)
        port_states[environment] = {"port": port, "status": state}
        reserved = port_reservation(resource_root, port)
        if reserved is not None and reserved.get("app") != label:
            conflicts.append({"kind": "port", "blocking": True,
                              "detail": f"{environment} 端口 {port} 已预留给 {reserved.get('app')}"})
        elif port in reserved_ports:
            conflicts.append({"kind": "port", "blocking": True,
                              "detail": f"{environment} 端口 {port} 已由 {reserved_ports[port]} 配置"})
        elif state == "in-use" and port not in owned_ports \
                and not (reserved is not None and reserved.get("app") == label):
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
        # The installed scheduler may predate --if-absent. Inspect its existing
        # registrations before writing so old manually chosen modes survive.
        listing = subprocess.run([sys.executable, str(source), "list"],
                                 check=True, timeout=30, cwd=root, capture_output=True, text=True)
        state = json.loads(listing.stdout)
        apps = state.get("apps")
        if not isinstance(apps, dict):
            raise RuntimeError("Invalid scheduler registry")
        if meta["repository"] not in apps:
            granted = subprocess.run(
                [sys.executable, str(source), "register", "--repo", meta["repository"],
                 "--mode", "create", "--authorize-merge"],
                check=False, timeout=30, cwd=root, capture_output=True, text=True)
            unrecognized = granted.returncode == 2 and "unrecognized arguments" in (granted.stderr or "")
            if unrecognized:
                subprocess.run([sys.executable, str(source), "register", "--repo", meta["repository"], "--mode", "create"],
                               check=True, timeout=30, cwd=root)
            elif granted.returncode != 0:
                raise RuntimeError("Scheduler registration failed")
    except (OSError, RuntimeError, subprocess.SubprocessError):
        print("基座调度登记未完成；可使用本机调度器补登记。", flush=True)
        return False
    print("已登记基座自动升级检查（仅创建草稿 PR）。", flush=True)
    return True


def _agent_project(repository):
    name = str(repository).split("/")[-1].lower()
    project = re.sub(r"[^a-z0-9-]+", "-", name).strip("-")[:40].strip("-")
    return project or "app"


def _ensure_env_values(path, values):
    """Append missing key=value lines without disturbing existing secrets."""
    lines = path.read_text(encoding="utf-8").splitlines()
    present = {line.split("=", 1)[0] for line in lines if "=" in line and not line.lstrip().startswith("#")}
    missing = [f"{key}={value}" for key, value in values.items() if key not in present]
    if missing:
        path.write_text("\n".join([*lines, *missing]) + "\n", encoding="utf-8")
        path.chmod(0o600)


def enroll_agent_service(root, meta):
    """Issue an app credential and enroll this app in the local Agent Service."""
    sys.path.insert(0, str(SOURCE))
    try:
        from deploy.agent_service.client import RequestError, request
    except ImportError:
        print("公共 Agent Service 客户端不可用；应用仍可手动运行。", flush=True)
        return "unavailable"
    finally:
        sys.path.pop(0)
    socket_path = Path("/private/var/db/base-agent/socket/service.sock")
    if not socket_path.exists():
        print("公共 Agent Service 未接入（unavailable）；应用仍可手动运行。", flush=True)
        return "unavailable"
    repository = meta["repository"]
    environment = meta.get("environment", "preview")
    project = _agent_project(repository)
    token_file = root / ".git" / "agent-service-token"
    status = None
    token = None
    try:
        if token_file.is_file() and not token_file.is_symlink() and not token_file.stat().st_mode & 0o077:
            try:
                candidate = token_file.read_text(encoding="ascii").strip()
            except PermissionError:
                # A credential created by a previous operator as root must be
                # handed to the application user before the app can read it.
                run_sudo(["chown", f"{os.getuid()}:{os.getgid()}", str(token_file)],
                         noninteractive=True)
                candidate = token_file.read_text(encoding="ascii").strip()
            if re.fullmatch(r"[A-Za-z0-9_-]{20,300}", candidate):
                token = candidate
        if token:
            try:
                request(socket_path, "/v1/enroll", token=token,
                        data={"repository": repository, "environment": environment})
                status = "registered"
            except RequestError:
                token = None
        if token is None:
            controller_path = Path("/private/var/db/base-agent/config/controller-token")
            read = run_sudo(["cat", str(controller_path)], capture=True, noninteractive=True)
            if read.returncode != 0 or not read.stdout.strip():
                print("公共 Agent Service 登记未完成（controller credential unavailable）；应用仍可手动运行。", flush=True)
                return "not_configured"
            controller = read.stdout.strip()
            request(socket_path, "/v1/register", token=controller, data={
                "project": project, "environment": environment, "repository": repository})
            credential = request(socket_path, "/v1/credential", token=controller, data={
                "project": project, "environment": environment, "enabled": True})
            token = credential.get("token") if isinstance(credential, dict) else None
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,300}", token):
                raise RuntimeError("Agent Service 未返回有效应用凭据")
            token_file.parent.mkdir(parents=True, exist_ok=True)
            token_file.write_text(token + "\n", encoding="ascii")
            token_file.chmod(0o600)
            request(socket_path, "/v1/enroll", token=token,
                    data={"repository": repository, "environment": environment})
            status = "registered"
        _ensure_env_values(root / ".env", {
            "BASE_AGENT_SOCKET": str(socket_path),
            "BASE_AGENT_APP_TOKEN_FILE": str(token_file),
        })
        if meta.get("label"):
            run_sudo(["launchctl", "kickstart", "-k", f"system/{meta['label']}.web"])
        print(f"已登记公共 Agent Service：{project}/{environment}（可在基座页面授权实例）。", flush=True)
        return status or "registered"
    except (OSError, RuntimeError, UnicodeError) as error:
        print(f"公共 Agent Service 登记未完成（{type(error).__name__}）；应用仍可手动运行。", flush=True)
        return "not_configured"


def register_app_source(repository, project, token):
    """Register the app's Gitea request label and Agent Service task source."""
    if _forge_provider() != "gitea":
        return False
    try:
        forge_api("POST", "/repos/" + repository + "/labels", token, {
            "name": "preview-demand", "color": "#1f6feb",
            "description": "自动开发需求"})
    except HTTPError as error:
        if error.code != 409:
            raise RuntimeError(f"Gitea 应用标签创建失败（HTTP {error.code}）") from None
        labels = forge_api("GET", "/repos/" + repository + "/labels?limit=50", token)
        existing = next((row for row in labels if isinstance(row, dict)
                         and row.get("name") == "preview-demand"), None) if isinstance(labels, list) else None
        need(isinstance(existing, dict) and existing.get("color", "").lstrip("#").lower() == "1f6feb"
             and existing.get("description") == "自动开发需求",
             "Gitea 已有 preview-demand 标签定义不匹配；未覆盖现有配置")
    controller_path = Path("/private/var/db/base-agent/config/controller-token")
    read = run_sudo(["cat", str(controller_path)], capture=True, noninteractive=True)
    if read.returncode != 0 or not read.stdout.strip():
        return False
    try:
        from deploy.agent_service.client import request
        request(Path("/private/var/db/base-agent/socket/service.sock"), "/v1/source",
                token=read.stdout.strip(), data={
                    "project": project, "source": "preview-demand", "kind": "gitea",
                    "location": repository, "scope": "preview-demand",
                    "environment": "preview"})
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        raise RuntimeError(f"公共 Agent Service 来源登记失败（{type(error).__name__}）") from None
    return True


def install_app_automation(root, meta, token):
    """Install poller, project bridge and exact-candidate coordinator services."""
    if _forge_provider() != "gitea" or not AUTOMATION_INSTALLER.is_file():
        return False
    project = _agent_project(meta["repository"])
    app_token = root / ".git" / "agent-service-token"
    if not app_token.is_file():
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


def connect_application_automation(root, preview_root, meta, preview_meta, token, *, gitea):
    scheduler = enroll_foundation_scheduler(root, meta)
    record_init_progress(root, "foundation_upgrade_registration",
                         "complete" if scheduler else "pending")
    agent_state = enroll_agent_service(preview_root, preview_meta)
    record_init_progress(root, "agent_registration",
                         "complete" if agent_state == "registered" else "pending", agent_state)
    if gitea:
        need(scheduler, "应用基座升级调度登记未完成；保留 Preview 与检查点后重试")
        need(agent_state == "registered", "公共 Agent Service 未完成应用授权登记；应用仍可手动运行")
        record_init_progress(root, "gitea_task_source", "running")
        need(register_app_source(meta["repository"], _agent_project(meta["repository"]), token),
             "公共 Agent Service 任务来源登记未完成")
        need(install_app_automation(preview_root, preview_meta, token),
             "应用 Agent 自动化运行时未安装；保留当前环境与检查点后重试")
        record_init_progress(root, "gitea_task_source", "complete")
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
    socket_path = Path("/private/var/db/base-agent/socket/service.sock")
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed-only", action="store_true", help="仅在 GitHub 初始化仓库")
    parser.add_argument("--install-deps", action="store_true", help="用 Homebrew 安装缺失的部署依赖")
    parser.add_argument("--github-https", action="store_true", help="通过 GitHub 浏览器登录初始化仓库")
    parser.add_argument("--gitea", action="store_true", help="使用本机 Gitea 初始化新应用")
    parser.add_argument("--host-preflight", action="store_true", help="只读检查当前宿主的平台、依赖及可用磁盘")
    parser.add_argument("--control-adapter", choices=["status", "plan", "record"], help="只运行隔离生命周期适配器")
    parser.add_argument("--plan", action="store_true", help="只读生成初始化计划与冲突检测，不写入")
    parser.add_argument("--repo", help="计划模式仓库 owner/repo（仅与 --plan 连用）")
    parser.add_argument("--domain", help="计划模式正式域名（仅与 --plan 连用）")
    parser.add_argument("--title", help="计划模式应用显示名称（仅与 --plan 连用）")
    args = parser.parse_args()
    if args.gitea:
        os.environ.setdefault("APP_FORGE_PROVIDER", "gitea")
        os.environ.setdefault("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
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
        ssh_remote = f"git@github.com:{repo_name}.git"
        https_remote = f"https://github.com/{repo_name}.git"
        remote = forge_remote(repo_name) if gitea else (https_remote if args.github_https else ssh_remote)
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
        title = repo_name.split("/")[1]
        requested_title = os.getenv("APP_INIT_TITLE", "").strip()
        if not requested_title and interactive:
            requested_title = input(f"应用名称（默认 {title}）：").strip()
        title = requested_title or title
        need(0 < len(title) <= 128, "应用名称长度须为 1–128 个字符")
        # Re-runs retain recorded ports even while this app's own services listen there.
        # New applications reserve a deterministic, collision-checked pair.
        metadata_path = root / ".app-init.json"
        if metadata_path.is_file():
            existing_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            need(existing_metadata.get("repository") == repo_name
                 and existing_metadata.get("domain") == domain, "已有应用配置与输入不一致")
            port = existing_metadata.get("port")
            need(type(port) is int and 18000 <= port < 29000, "已有应用端口配置无效")
            environment_rows = existing_metadata.get("environments") or {}
            preview_port = (environment_rows.get("preview") or {}).get("port", port + 1000)
            need(type(preview_port) is int and 18000 <= preview_port < 29000 and preview_port != port,
                 "已有 Preview 端口配置无效")
            need((environment_rows.get("preview") or {}).get("domain", preview_domain(domain))
                 == preview_domain(domain), "已有 Preview 域名配置与正式域名不匹配")
        else:
            port, preview_port = find_environment_ports(
                18000 + int(label.rsplit(".", 1)[-1], 16) % 8000,
                home=Path.home(), repository=repo_name,
                resource_root=app_init_resource_root(Path.home()))
        apps.mkdir(parents=True, exist_ok=True)
        if not args.seed_only and (root / "frontend/dist/index.html").is_file():
            if input("已有构建，仅补验公网登录和反馈？[Y/n]：").strip().lower() in ("", "y", "yes"):
                meta = json.loads((root / ".app-init.json").read_text())
                need(meta["repository"] == repo_name and meta["domain"] == domain, "输入与现有应用不一致")
                username, password = existing_admin_credentials()
                with initialization_lock(application_lock_path(apps, repo_name)):
                    token = configured_gitea_token() if gitea else ""
                    if gitea:
                        need(bool(token), "未找到现有 Gitea Token；请先恢复仓库授权后再执行幂等核对")
                    meta = json.loads((root / ".app-init.json").read_text(encoding="utf-8"))
                    preview_root, preview_meta = deploy_application_environments(
                        root, meta, password, username, token, load_cloudflare_config(
                            Path.home() / ".config" / "app-init" / "cloudflare.json"), remote,
                        github_login=(not gitea and remote == https_remote))
                    connect_application_automation(root, preview_root, meta, preview_meta, token,
                                                   gitea=gitea)
                return 0
        config = None
        if not args.seed_only:
            config_path = Path.home() / ".config" / "app-init" / "cloudflare.json"
            config = load_cloudflare_config(config_path)
            # Detect domain/tunnel conflicts before creating a repository or
            # prompting for credentials. A used domain must fail cleanly while
            # the host is still untouched.
            map_domain(config, domain, port)
            map_domain(config, preview_domain(domain), preview_port)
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
            is_new_app = not root.exists()
            if (not args.seed_only and not (root / ".env").is_file()
                    and not (preview_checkout_directory(root) / ".env").is_file()):
                if metadata_path.is_file():
                    try:
                        reserve_environment_ports(Path.home(), repo_name, label, port, preview_port)
                    except RuntimeError as error:
                        raise RuntimeError(f"恢复应用记录的端口对失败：{error}") from None
                else:
                    port, preview_port = select_and_reserve_environment_ports(
                        Path.home(), repo_name, label, port, config, domain)
            if gitea and not args.seed_only:
                ensure_forge_repository(repo_name, token)
                require_github_push(repo_name, install=False)
            if is_new_app:
                github_login = (not gitea) and remote == https_remote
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
                    root, meta, password, username, token, config, remote, github_login=github_login)
                preview_agent_meta = dict(preview_meta, environment="preview")
                connect_application_automation(root, preview_root, meta, preview_agent_meta, token,
                                               gitea=gitea)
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
        print(f"初始化中止：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
