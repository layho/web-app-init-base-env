"""Authenticated reload and navigation on a locally built Darwin SPA."""
import os
import subprocess
import sys

import pytest

from tests.e2e.test_user_map import ADMIN_PASSWORD, SPA_INDEX, boot_instance, browser  # noqa: F401


@pytest.mark.skipif(sys.platform != "darwin" or not SPA_INDEX.is_file(),
                    reason="requires a Darwin Chromium host and locally built SPA")
def test_browser_recovers_session_on_reload(tmp_path, monkeypatch, browser):
    for name in os.environ.copy():
        if name.startswith(("APP_", "GITHUB_", "GH_", "PG", "DATABASE_", "CLOUDFLARE_")):
            monkeypatch.delenv(name)
    origin, process = boot_instance(tmp_path)
    try:
        page = browser.new_page()
        page.goto(origin + "/", wait_until="domcontentloaded", timeout=15000)
        page.locator("#login-password").fill(ADMIN_PASSWORD)
        page.locator("button.login-submit").click()
        page.get_by_text("工作台").first.wait_for(timeout=15000)
        page.get_by_text("更新记录", exact=True).first.click()
        page.wait_for_function("document.title.includes('更新记录')")
        response = page.reload(wait_until="domcontentloaded", timeout=15000)
        assert response is not None and response.ok
        page.get_by_text("工作台", exact=True).first.wait_for(timeout=15000)
        page.get_by_text("更新记录", exact=True).first.click()
        page.wait_for_function("document.title.includes('更新记录')")
        assert page.locator("#login-password").count() == 0
        assert page.evaluate("async () => (await fetch('/api/session')).status") == 200
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
