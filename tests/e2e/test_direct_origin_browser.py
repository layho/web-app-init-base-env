"""Browser proof that a direct loopback login is not refused as a foreign origin.

The public station origin stays https://base.layho.com. The page itself sends
Origin. This does not use the production database or the live admin password.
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
CHROME = Path("/Applications/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing")
NODE_MODULES = Path("/opt/homebrew/lib/node_modules")
PASSWORD = "E2E-Local-Pass-9f2k"
SCRIPT = r"""
const { chromium } = require('playwright')
const origin = process.env.ORIGIN
;(async () => {
const browser = await chromium.launch({
  executablePath: process.env.CHROME,
  headless: true,
  args: ['--no-proxy-server'],
})
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } })
const pageErrors = []
const serverErrors = []
page.on('pageerror', error => pageErrors.push(String(error)))
page.on('response', response => {
  if (response.status() >= 500) serverErrors.push(response.status() + ' ' + response.url())
})
await page.goto(origin + '/', { waitUntil: 'domcontentloaded', timeout: 30000 })
await page.fill('#login-account', 'admin')
await page.fill('#login-password', process.env.PASSWORD)
await page.click('button.login-submit')
await page.getByText('工作台', { exact: true }).first().waitFor({ timeout: 20000 })
const denied = await page.getByText('Origin not permitted').count()
const session = await page.evaluate(async () => {
  const response = await fetch('/api/session', { credentials: 'same-origin' })
  return { status: response.status, body: await response.json() }
})
const accept = await page.evaluate(async csrf => {
  const response = await fetch('/api/v1/releases/accept', {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify({ sha: 'b'.repeat(40), version: '0.8.0' }),
  })
  return { status: response.status, text: await response.text() }
}, session.body.csrf_token)
const labels = ['需求管理', '开发任务', '更新记录', '运行诊断', 'Agent 管理', '通知中心', '业务模块', '系统设置']
const opened = []
for (const label of labels) {
  const item = page.getByRole('navigation', { name: '主导航' }).getByText(label, { exact: true })
  if (await item.count() === 0) continue
  await item.click()
  await page.waitForTimeout(300)
  opened.push(label)
}
console.log(JSON.stringify({
  denied, session: session.status, accept, opened, pageErrors, serverErrors,
}))
await browser.close()
})().catch(error => { console.error(error); process.exit(1) })
"""


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def boot(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    from app.auth import hash_password
    from app.db import Base, serialize_sqlite

    database = tmp_path / "origin-browser.db"
    engine = create_engine(
        f"sqlite:///{database}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    serialize_sqlite(engine)
    import app.main  # noqa: F401
    Base.metadata.create_all(engine)
    engine.dispose()
    port = free_port()
    env = os.environ.copy()
    for name in ("APP_GITHUB_TOKEN", "APP_GITHUB_PR_TOKEN", "APP_GITHUB_FEEDBACK_TOKEN",
                 "APP_API_TOKEN", "APP_ALLOWED_ORIGINS", "APP_ALLOW_LOCAL_DEV"):
        env.pop(name, None)
    env.update({
        "DATABASE_URL": f"sqlite:///{database}",
        "APP_ADMIN_USERNAME": "admin",
        "APP_ADMIN_PASSWORD_HASH": hash_password(PASSWORD),
        "APP_PUBLIC_ORIGIN": "https://base.layho.com",
        "APP_COOKIE_SECURE": "true",
        "APP_BASE_PREVIEW": "1",
        "TMPDIR": "/private/tmp",
    })
    stderr_log = open(tmp_path / "uvicorn.err", "w")
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=stderr_log)
    origin = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError((tmp_path / "uvicorn.err").read_text()[-500:])
        try:
            import urllib.error
            import urllib.request
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(origin + "/api/session", timeout=2) as response:
                if response.status in (200, 401):
                    return origin, process, stderr_log
        except urllib.error.HTTPError as error:
            if error.code in (200, 401):
                return origin, process, stderr_log
        except OSError:
            time.sleep(0.2)
    process.terminate()
    raise RuntimeError("isolated origin browser instance did not boot")


def test_loopback_browser_login_is_not_an_origin_refusal(tmp_path):
    if not SPA_INDEX.is_file() or not CHROME.is_file() or not (NODE_MODULES / "playwright").is_dir():
        pytest.skip("frontend build, Chrome for Testing, or node playwright is unavailable")
    origin, process, stderr_log = boot(tmp_path)
    try:
        result = subprocess.run(
            ["node", "-e", SCRIPT],
            cwd=str(ROOT),
            env={**os.environ, "NODE_PATH": str(NODE_MODULES), "ORIGIN": origin,
                 "PASSWORD": PASSWORD, "CHROME": str(CHROME)},
            capture_output=True, text=True, timeout=90, check=False)
        assert result.returncode == 0, result.stderr[-1000:] + result.stdout[-1000:]
        report = json.loads(result.stdout.strip().splitlines()[-1])
        assert report["denied"] == 0
        assert report["session"] == 200
        assert report["accept"]["status"] == 403
        assert "请在基座验收站确认发布" not in report["accept"]["text"]
        assert "仅基座验收站允许发起正式发布" in report["accept"]["text"]
        assert "需求管理" in report["opened"] and "更新记录" in report["opened"]
        assert report["pageErrors"] == []
        assert report["serverErrors"] == []
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
        stderr_log.close()
