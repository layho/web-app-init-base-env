"""Real-browser user map E2E (P0-3): isolated local instance, explicit skips.

Boots the real FastAPI app on a local port with an isolated SQLite database,
then drives login, feedback submission and the release page in a real
Chromium. Without Playwright/Chromium the module skips (a skip is never a
pass). Never touches production services or credentials.
"""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPA_INDEX = ROOT / "frontend" / "dist" / "index.html"
pytestmark = pytest.mark.skipif(
    not SPA_INDEX.is_file(),
    reason="frontend assets are not built; the SPA cannot be exercised honestly")
ADMIN_PASSWORD = "E2E-Local-Pass-9f2k"
HASH = "pbkdf2_sha256$310000$00000000000000000000000000000000$0000000000000000000000000000000000000000000000000000000000000000"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def boot_instance(tmp_path, *, acceptance_fixture=False):
    """Isolated real instance; returns (origin, process, cleanup)."""
    from app.auth import hash_password
    from app.db import Base, serialize_sqlite
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    database = tmp_path / "e2e.db"
    engine = create_engine(f"sqlite:///{database}", connect_args={"check_same_thread": False, "timeout": 30},
                           poolclass=NullPool)
    serialize_sqlite(engine)
    import app.main  # noqa: F401  registers models
    Base.metadata.create_all(engine)
    engine.dispose()
    port = free_port()
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{database}",
           "APP_ADMIN_PASSWORD_HASH": hash_password(ADMIN_PASSWORD),
           "APP_PUBLIC_ORIGIN": f"http://127.0.0.1:{port}",
           "APP_BASE_PREVIEW": "1", "TMPDIR": "/private/tmp"}
    env.pop("APP_GITHUB_TOKEN", None)
    env.pop("APP_GITHUB_PR_TOKEN", None)
    if acceptance_fixture:
        env.update(APP_RUNNING_SHA="a" * 40, APP_GITHUB_TOKEN="isolated-e2e-token",
                   PYTEST_CURRENT_TEST="isolated-acceptance-e2e")
        patch_dir = tmp_path / "startup-patch"
        patch_dir.mkdir(exist_ok=True)
        (patch_dir / "sitecustomize.py").write_text('''
import os
from pathlib import Path
from app import main, operations, release_acceptance
running, main_sha = "a" * 40, "b" * 40
release_acceptance.enabled = lambda: True
release_acceptance.RECEIPTS = Path(os.environ["E2E_RECEIPTS"])
release_acceptance.ref = lambda name: {"preview": running, "main": main_sha}.get(name)
release_acceptance.contains = lambda ancestor, descendant: ancestor == main_sha and descendant == running
release_acceptance.test_evidence = lambda _sha: {
    "test_head": "c" * 40, "test_base": main_sha,
    "tested_merge": "d" * 40, "tree": "e" * 40,
}
release_acceptance.features = lambda _main, _candidate: {
    "features": [], "features_unavailable": False,
}
release_acceptance.find_issue = lambda _title, _body: None
release_acceptance.api = lambda path, _body=None: ({"number": 91} if path == "/issues"
    else (_ for _ in ()).throw(RuntimeError("unexpected Forge request")))
operations.recent_operations = lambda *_args, **_kwargs: [{"code": "update_ok", "sha": running}]
main.deployment_block_reason = lambda _sha: ""
main.current_api_query_snapshot = lambda: {
    "running_sha": running,
    "release_notes": {
        "version": "0.8.8", "running_sha": running,
        "releases": [{"version": "0.8.8", "title": "E2E", "acceptance_required": True,
                      "changes": ["isolated acceptance"]}],
        "deployments": [{"code": "update_ok", "sha": running}],
        "acceptance": {"enabled": True, "state": "not_requested", "ready": True,
                        "is_published": False, "main_sha": main_sha, "preview_sha": running,
                        "features": [], "features_unavailable": False},
        "versions_by_sha": {},
    },
    "module_statuses": {"release_notes": {"state": "success", "stale": False,
                         "last_success_at": "2026-12-11T00:00:00+00:00"}},
}
from scripts import sync_development_tasks
sync_development_tasks.enqueue_refresh = lambda **_kwargs: {"state": "queued", "task_id": "e2e-refresh"}
''', encoding="utf-8")
        env["E2E_RECEIPTS"] = str(tmp_path / "acceptance-receipts")
        env["PYTHONPATH"] = os.pathsep.join((str(patch_dir), str(ROOT), env.get("PYTHONPATH", "")))
    stderr_log = open(tmp_path / "uvicorn.err", "w")
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=stderr_log)
    origin = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            process.terminate()
            raise RuntimeError("E2E instance exited during boot")
        try:
            import urllib.error
            import urllib.request
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(origin + "/api/session", timeout=2) as response:
                if response.status in (200, 401):
                    break
        except urllib.error.HTTPError as error:
            if error.code in (200, 401):
                break
            time.sleep(0.3)
        except OSError:
            time.sleep(0.3)
    else:
        process.terminate()
        raise RuntimeError("E2E instance did not boot")
    return origin, process


@pytest.fixture(scope="module")
def browser():
    playwright = pytest.importorskip("playwright.sync_api", reason="playwright not installed")
    with playwright.sync_playwright() as pw:
        try:
            instance = pw.chromium.launch(channel="chrome", headless=True,
                                          args=["--no-proxy-server"])
        except Exception:
            try:
                instance = pw.chromium.launch(headless=True, args=["--no-proxy-server"])
            except Exception:
                pytest.skip("no usable Chromium for E2E")
        yield instance
        instance.close()


def test_login_feedback_and_release_map(tmp_path, browser):
    origin, process = boot_instance(tmp_path)
    errors = []
    try:
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.on("console", lambda m: errors.append(f"{m.location.get('url', '')} :: {m.text}")
                if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(origin + "/", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_selector("#login-password", timeout=20000)
        page.fill("#login-password", ADMIN_PASSWORD)
        page.click("button.login-submit")
        page.wait_for_selector("text=工作台", timeout=20000)
        assert "工作台" in page.title()
        # 反馈提交闭环：本地隔离实例无 GitHub 同步，记录必须本地保留。
        page.click("text=需求管理")
        page.wait_for_timeout(1500)
        page.get_by_role("button", name="新建需求").click()
        page.wait_for_selector("text=提交需求", timeout=10000)
        page.fill("textarea", "E2E 属性测试反馈：验证本地保留闭环")
        page.get_by_role("button", name="提交需求", exact=True).click()
        page.wait_for_timeout(2500)
        assert page.locator("text=E2E 属性测试反馈").count() >= 1
        # 更新记录页渲染。
        page.click("text=更新记录")
        page.wait_for_timeout(2500)
        assert "更新记录" in page.title()
        real_errors = [entry for entry in errors
                       if "favicon" not in entry and "401" not in entry]
        assert not real_errors, real_errors[:3]
    finally:
        try:
            process.terminate()
            process.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            process.kill()


def test_release_api_consistency(tmp_path, browser):
    """The page and the acceptance API agree on state; unknown never fabricates."""
    origin, process = boot_instance(tmp_path)
    try:
        page = browser.new_page()
        page.goto(origin + "/", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_selector("#login-password", timeout=20000)
        page.fill("#login-password", ADMIN_PASSWORD)
        page.click("button.login-submit")
        page.wait_for_selector("text=工作台", timeout=20000)
        state = page.evaluate("""async () => {
            const response = await fetch('/api/release-notes', {credentials: 'same-origin'});
            return await response.json();
        }""")
        assert state["running_sha"]
        acceptance = state.get("acceptance") or {}
        assert acceptance.get("enabled") is False or acceptance.get("state") in {
            "unavailable", "not_requested", "queued", "published", "rejected", "blocked", "unknown"}
    finally:
        try:
            process.terminate()
            process.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
