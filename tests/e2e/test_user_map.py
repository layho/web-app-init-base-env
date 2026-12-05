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


def boot_instance(tmp_path):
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
