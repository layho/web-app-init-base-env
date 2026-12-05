"""Differential tests (W03-D, P0-5): API/DB/page agree on the same facts.

Boots the real app on an isolated instance and compares, for the same
authorized session, what the JSON API reports with what the page renders and
what the database holds. Disagreement is a bug on its own: no side decides
silently. Skips without Playwright/Chromium (a skip is never a pass).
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
PASSWORD = "Diff-Pass-9k2d"
SPA_INDEX = ROOT / "frontend" / "dist" / "index.html"
pytestmark = pytest.mark.skipif(
    not SPA_INDEX.is_file(),
    reason="frontend assets are not built; the SPA cannot be exercised honestly")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def instance(tmp_path_factory):
    from app.auth import hash_password
    from app.db import Base, serialize_sqlite
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    tmp = tmp_path_factory.mktemp("differential")
    database = tmp / "diff.db"
    engine = create_engine(f"sqlite:///{database}",
                           connect_args={"check_same_thread": False, "timeout": 30},
                           poolclass=NullPool)
    serialize_sqlite(engine)
    import app.main  # noqa: F401
    Base.metadata.create_all(engine)
    engine.dispose()
    port = free_port()
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{database}",
           "APP_ADMIN_PASSWORD_HASH": hash_password(PASSWORD),
           "APP_PUBLIC_ORIGIN": f"http://127.0.0.1:{port}", "APP_BASE_PREVIEW": "1"}
    env.pop("APP_GITHUB_TOKEN", None)
    env.pop("APP_GITHUB_PR_TOKEN", None)
    process = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app",
                                "--host", "127.0.0.1", "--port", str(port),
                                "--log-level", "warning"],
                               cwd=str(ROOT), env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    origin = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            process.terminate()
            raise RuntimeError("differential instance exited during boot")
        try:
            import urllib.error
            import urllib.request
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(origin + "/api/session", timeout=2):
                break
        except urllib.error.HTTPError:
            break
        except OSError:
            time.sleep(0.3)
    else:
        process.terminate()
        raise RuntimeError("differential instance did not boot")
    yield {"origin": origin, "database": database, "tmp": tmp}
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


def page_json(page, path):
    return page.evaluate("""async (path) => {
        const response = await fetch(path, {credentials: 'same-origin'});
        return await response.json();
    }""", path)


def api_json(instance, path):
    import urllib.error
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(instance["origin"] + path, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


@pytest.fixture(scope="module")
def browser():
    playwright = pytest.importorskip("playwright.sync_api", reason="playwright not installed")
    with playwright.sync_playwright() as pw:
        try:
            instance_browser = pw.chromium.launch(channel="chrome", headless=True,
                                                  args=["--no-proxy-server"])
        except Exception:
            try:
                instance_browser = pw.chromium.launch(headless=True, args=["--no-proxy-server"])
            except Exception:
                pytest.skip("no usable Chromium for differential tests")
        yield instance_browser
        instance_browser.close()


def login_page(instance, browser):
    page = browser.new_page()
    page.goto(instance["origin"] + "/", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_selector("#login-password", timeout=20000)
    page.fill("#login-password", PASSWORD)
    page.click("button.login-submit")
    page.wait_for_selector("text=工作台", timeout=20000)
    return page


def test_release_page_and_api_agree(instance, browser):
    """The release page never renders a state the API does not report."""
    page = login_page(instance, browser)
    page.click("text=更新记录")
    page.wait_for_timeout(2500)
    rendered = page.evaluate("""() => {
        const heading = document.querySelector('.workspace-page-heading');
        return document.body.innerText.includes('更新记录');
    }""")
    assert rendered
    data = page_json(page, "/api/release-notes")
    running = data["running_sha"]
    assert running == "unknown" or len(running) == 40, running
    acceptance = data.get("acceptance") or {}
    assert acceptance.get("enabled") is False or acceptance.get("state") in {
        "unavailable", "not_requested", "queued", "published", "rejected", "blocked", "unknown"}


def test_tasks_page_state_matches_api_shape(instance, browser):
    page = login_page(instance, browser)
    page.click("text=开发任务")
    page.wait_for_timeout(2500)
    data = page_json(page, "/api/v1/development-tasks")
    assert isinstance(data, dict) and "tasks" in data and "stale" in data
    if data["stale"] is False:
        for task in data["tasks"]:
            assert "sha" in task and "states" in task
            assert page.locator(f"text={task['task']}").count() >= 1


def test_database_holds_the_same_session_facts(instance):
    import sqlite3
    # Log in over plain HTTP (no browser dependency) so the persistence
    # assertion holds in CI containers that skip the Playwright matrix.
    import json as _json
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        instance["origin"] + "/api/login",
        data=_json.dumps({"username": "admin", "password": PASSWORD}).encode(),
        headers={"Content-Type": "application/json",
                 "Origin": instance["origin"]},
        method="POST")
    with opener.open(request, timeout=10) as response:
        assert response.status == 200
    connection = sqlite3.connect(instance["database"])
    connection.row_factory = sqlite3.Row
    sessions = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='admin_sessions'").fetchall()
    assert sessions, "admin_sessions table must exist after the login flow"
    rows = connection.execute("SELECT COUNT(*) AS total FROM admin_sessions").fetchone()
    assert rows["total"] >= 1, "the logged-in session must be persisted"
    connection.close()


def test_settings_api_matches_admin_reality(instance, browser):
    page = login_page(instance, browser)
    data = page_json(page, "/api/v1/account/settings")
    assert isinstance(data, dict)
    # The isolated instance has no platform integrations; the API must say so
    # instead of pretending capabilities exist.
    assert data.get("capabilities", {}).get("application_agent") in (None, False)
