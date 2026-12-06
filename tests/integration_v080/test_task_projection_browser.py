"""Exercise task projection through an authenticated local Web and Chromium."""

from datetime import datetime, timezone
import json
import os
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener

import pytest

from tests.e2e.test_user_map import ADMIN_PASSWORD, ROOT, SPA_INDEX, browser, free_port  # noqa: F401


REPO = "fixture/projection"
ISSUES = (313, 312, 309, 308, 307, 306, 302, 301)
TRACKING = "/api/v1/development-tasks"
BOOT = """
import os
import sys
import uvicorn
from app import pr_tracking
from app.auth import hash_password

os.environ["APP_ADMIN_PASSWORD_HASH"] = hash_password(sys.argv[2])
pr_tracking.target = lambda: ("fixture/projection", "preview")
from app.db import Base, engine
from app.main import app
Base.metadata.create_all(engine)
uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
"""


@pytest.fixture
def task_site(tmp_path):
    from app.development_tasks import parse_issue

    for name in ("app", "app_modules", "scripts", "frontend/dist"):
        shutil.copytree(ROOT / name, tmp_path / name, ignore=shutil.ignore_patterns("__pycache__"))
    logs = tmp_path / "logs"
    logs.mkdir()
    stamp = datetime.now(timezone.utc).isoformat()
    rows = [parse_issue({"number": number, "title": f"工作包联调样本 {number}", "body": "",
                         "state": "open"}, REPO) for number in ISSUES]
    (logs / "development-tasks.json").write_text(json.dumps({"synced_at": stamp, "tasks": rows}))

    def refresh(merge_state, test_state):
        pr = {"number": 900, "title": "PR 联调样本", "merge_state": merge_state,
              "url": "https://github.com/fixture/projection/pull/900", "owner": "fixture-agent",
              "linked_issues": list(ISSUES), "test": {"state": test_state},
              "head": "a" * 40, "base": "b" * 40, "merge_sha": "c" * 40 if merge_state == "merged" else None}
        pending = logs / "pr-tracking.next"
        pending.write_text(json.dumps({"synced_at": stamp, "repository": REPO, "branch": "preview", "prs": [pr]}))
        pending.replace(logs / "pr-tracking.json")

    refresh("open", "pending")
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    env = {key: os.environ[key] for key in ("PATH", "LANG", "TMPDIR") if key in os.environ}
    env.update(HOME=str(tmp_path), APP_PUBLIC_ORIGIN=origin, DATABASE_URL=f"sqlite:///{tmp_path / 'site.sqlite'}")
    opener = build_opener(ProxyHandler({}))
    with (logs / "web.stderr").open("w") as stderr:
        process = subprocess.Popen([sys.executable, "-B", "-c", BOOT, str(port), ADMIN_PASSWORD],
                                   cwd=tmp_path, env=env, stdout=subprocess.DEVNULL, stderr=stderr)
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    with opener.open(origin + "/api/health", timeout=1) as response:
                        if response.status == 200:
                            break
                except (HTTPError, URLError, TimeoutError):
                    time.sleep(0.1)
            else:
                pytest.fail("isolated Web did not start: " + (logs / "web.stderr").read_text()[-2000:])
            yield origin, refresh
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "darwin" or not SPA_INDEX.is_file(),
                    reason="requires a Darwin Chromium host and locally built SPA")
def test_task_projection_survives_authenticated_browser_refresh(task_site, browser):
    origin, refresh = task_site
    page = browser.new_page()
    try:
        page.goto(origin + "/", wait_until="domcontentloaded", timeout=15000)
        page.locator("#login-password").fill(ADMIN_PASSWORD)
        page.locator("button.login-submit").click()
        page.get_by_text("工作台", exact=True).first.wait_for(timeout=15000)

        def snapshot():
            data = page.evaluate("async route => (await fetch(route)).json()", TRACKING)
            assert data["unified"] and not data["stale"]
            assert len(data["tasks"]) == len(ISSUES)
            for row in data["tasks"]:
                assert row["pr_numbers"] == [900] and row["owner"] == "未指定"
                assert row["claimed_at"] is None and row["status"] != "已完成"
            return {row["number"]: row["delivery_state"] for row in data["tasks"]}

        def task_page(delivery_label):
            page.get_by_text("开发任务", exact=True).first.click()
            page.get_by_role("button", name="全部展开", exact=True).click(timeout=15000)
            for number in ISSUES:
                title = page.get_by_text(f"#{number} 工作包联调样本 {number}", exact=True)
                row = page.get_by_role("row").filter(has=title)
                row.get_by_text(delivery_label, exact=True).wait_for(timeout=15000)

        assert snapshot() == dict.fromkeys(ISSUES, "not_merged")
        task_page("待合并")
        refresh("merged", "success")
        response = page.reload(wait_until="domcontentloaded", timeout=15000)
        assert response is not None and response.ok
        page.get_by_text("工作台", exact=True).first.wait_for(timeout=15000)
        assert snapshot() == dict.fromkeys(ISSUES, "awaiting_deploy")
        task_page("已合并 · 待部署确认")
    finally:
        page.close()
