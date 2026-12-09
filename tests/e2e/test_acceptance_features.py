"""Browser checks for the cumulative acceptance list.

The isolated app is real. The release payload is supplied to the page so the
positive and negative cases do not call GitHub or the production site.
"""
import json
import re
import time

import pytest

from tests.e2e.test_user_map import ADMIN_PASSWORD, SPA_INDEX, boot_instance

pytestmark = pytest.mark.skipif(
    not SPA_INDEX.is_file(),
    reason="frontend assets are not built; the SPA cannot be exercised honestly")

RUNNING = "a" * 40
MAIN = "b" * 40
FAILED = "d" * 40


def payload(**acceptance):
    base = {
        "enabled": True, "state": "not_requested", "ready": True, "is_published": False,
        "main_sha": MAIN, "preview_sha": RUNNING,
        "features": [{"pr": 445, "title": "累计验收功能聚合"}],
        "features_unavailable": False,
    }
    base.update(acceptance)
    return {
        "version": "0.8.0", "running_sha": RUNNING, "candidate_mode": True,
        "candidate_updates": {},
        "releases": [{"version": "0.8.0", "title": "候选", "acceptance_required": True, "changes": []}],
        "deployments": [
            {"code": "update_ok", "sha": RUNNING, "at": "2026-12-06T02:00:00Z"},
            {"code": "rollback_failed", "sha": FAILED, "at": "2026-12-06T01:00:00Z"},
        ],
        "acceptance": base,
    }


def open_releases(page, body, seen, *, replace=False):
    def fulfill(route):
        if route.request.url.endswith("/api/release-notes"):
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
        else:
            route.continue_()

    if replace:
        page.unroute("**/api/release-notes")
    page.route("**/api/release-notes", fulfill)
    page.get_by_role("navigation", name="主导航").get_by_text("更新记录", exact=True).click()
    page.get_by_text(seen).first.wait_for(timeout=10000)


@pytest.fixture(scope="module")
def browser():
    playwright = pytest.importorskip("playwright.sync_api", reason="playwright not installed")
    with playwright.sync_playwright() as pw:
        try:
            instance = pw.chromium.launch(channel="chrome", headless=True, args=["--no-proxy-server"])
        except Exception:
            try:
                instance = pw.chromium.launch(headless=True, args=["--no-proxy-server"])
            except Exception:
                pytest.skip("no usable Chromium for acceptance browser checks")
        yield instance
        instance.close()


def logged_in(browser, tmp_path):
    origin, process = boot_instance(tmp_path)
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    page.goto(origin + "/", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_selector("#login-password", timeout=20000)
    page.fill("#login-password", ADMIN_PASSWORD)
    page.click("button.login-submit")
    page.wait_for_selector("text=工作台", timeout=20000)
    return page, process


def stop(process):
    try:
        process.terminate()
        process.wait(timeout=10)
    except Exception:
        process.kill()


def test_browser_shows_cumulative_features_and_confirms_them(browser, tmp_path):
    page, process = logged_in(browser, tmp_path)
    try:
        release_body = payload()
        open_releases(page, release_body, "累计验收功能聚合")
        assert page.get_by_text("自 Main 起的累计功能").count() >= 1
        link = page.get_by_role("link", name="PR #445")
        assert link.get_attribute("href") == "https://github.com/layho/web-app-init-base-env/pull/445"
        assert page.get_by_text("累计验收功能聚合").count() >= 1
        failed = page.locator("tr", has_text="部署失败")
        assert failed.count() >= 1
        failed.first.get_by_role("button", name=re.compile(r"详\s*情")).click()
        page.get_by_text("回滚后服务未恢复").wait_for()
        page.keyboard.press("Escape")
        page.get_by_role("button", name=re.compile(r"^验\s*收\s*通\s*过$")).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_text("累计验收功能聚合").wait_for()
        assert dialog.get_by_role("link", name="PR #445").get_attribute("href").endswith("/pull/445")
        post_payloads = []
        release_reads = []
        page.on("request", lambda request: post_payloads.append(request.post_data_json)
                if request.url.endswith("/api/v1/releases/accept") and request.method == "POST" else None)
        page.on("request", lambda request: release_reads.append(request.url)
                if request.url.endswith("/api/release-notes") and request.method == "GET" else None)
        assert post_payloads == []  # The first click opens explicit confirmation; it does not authorize a publish.
        def accept(route):
            # Keep the immediate GET stale to ensure the local submitted state
            # prevents a duplicate click before the async projection catches up.
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"state": "queued", "issue": 91,
                                           "projection_refresh": {"state": "queued"}}))
        page.route("**/api/v1/releases/accept", accept)
        page.get_by_role("button", name=re.compile(r"验收通过，提交发布")).click()
        page.get_by_text("验收已通过，正式发布处理中").wait_for(timeout=10000)
        assert post_payloads == [{"sha": RUNNING, "version": "0.8.0"}]
        assert len(release_reads) == 1  # The post-submit read must bypass the previous 3-second GET cache.
        submitted = page.get_by_role("button", name="验收通过 · 发布处理中")
        assert submitted.is_disabled()
        assert page.get_by_role("button", name="验收不通过").is_disabled()
        assert page.get_by_text("验收已通过，正式发布处理中", exact=False).count() >= 1
        page.reload(wait_until="domcontentloaded")
        open_releases(page, payload(state="queued", issue=91), "验收通过 · 发布处理中", replace=True)
        assert page.get_by_role("button", name="验收通过 · 发布处理中").is_disabled()
        assert page.get_by_role("button", name="验收不通过").is_disabled()
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.get_by_text("累计验收功能聚合").count() >= 1
    finally:
        stop(process)


def test_browser_surfaces_acceptance_submission_failure(browser, tmp_path):
    page, process = logged_in(browser, tmp_path)
    try:
        open_releases(page, payload(), "累计验收功能聚合")
        page.route("**/api/v1/releases/accept", lambda route: route.fulfill(
            status=409, content_type="application/json", body=json.dumps({"detail": "候选 SHA 已变化，请刷新"})))
        page.get_by_role("button", name=re.compile(r"^验\s*收\s*通\s*过$")).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_role("button", name=re.compile(r"验收通过，提交发布")).click()
        dialog.get_by_text("候选 SHA 已变化，请刷新").wait_for(timeout=10000)
        assert dialog.is_visible()
        assert page.get_by_text("验收已提交", exact=False).count() == 0
    finally:
        stop(process)


def test_browser_does_not_report_unsubmitted_200_as_acceptance_success(browser, tmp_path):
    page, process = logged_in(browser, tmp_path)
    try:
        open_releases(page, payload(), "累计验收功能聚合")
        page.route("**/api/v1/releases/accept", lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps({"enabled": True, "state": "not_requested"})))
        page.get_by_role("button", name=re.compile(r"^验\s*收\s*通\s*过$")).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_role("button", name=re.compile(r"验收通过，提交发布")).click()
        dialog.get_by_text("验收未确认提交：服务端状态为“not_requested”", exact=False).wait_for(timeout=10000)
        assert dialog.is_visible()
        assert page.get_by_text("验收已提交", exact=False).count() == 0
    finally:
        stop(process)


def test_browser_queued_acceptance_renders_a_disabled_gray_button(browser, tmp_path):
    page, process = logged_in(browser, tmp_path)
    try:
        queued = payload(state="queued")
        open_releases(page, queued, "累计验收功能聚合")
        submitted = page.get_by_role("button", name="验收通过 · 发布处理中")
        assert submitted.is_disabled()
    finally:
        stop(process)


def test_real_backend_acceptance_persists_across_refresh_and_service_restart(browser, tmp_path):
    """Drive the real FastAPI endpoint and SQLite instance; only Forge is isolated."""
    origin, process = boot_instance(tmp_path, acceptance_fixture=True)
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    posts = []
    page.on("request", lambda request: posts.append(request.post_data_json)
            if request.url.endswith("/api/v1/releases/accept") and request.method == "POST" else None)
    try:
        page.goto(origin + "/", wait_until="domcontentloaded", timeout=30000)
        page.fill("#login-password", ADMIN_PASSWORD)
        page.click("button.login-submit")
        page.get_by_role("banner").get_by_text("工作台").wait_for(timeout=20000)
        page.get_by_role("navigation", name="主导航").get_by_text("更新记录", exact=True).click()
        page.get_by_text("isolated acceptance").wait_for(timeout=10000)
        page.get_by_role("button", name="验收通过", exact=True).click()
        page.get_by_role("dialog").get_by_role("button", name="验收通过，提交发布").click()
        page.get_by_text("验收已通过，正式发布处理中", exact=False).wait_for(timeout=10000)
        assert posts == [{"sha": RUNNING, "version": "0.8.8"}]
        assert page.get_by_role("button", name="验收通过 · 发布处理中").is_disabled()
        assert page.get_by_role("button", name="验收不通过").is_disabled()
        state = page.evaluate("""async () => (await fetch('/api/release-notes')).json()""")
        assert state["acceptance"]["state"] == "queued"
        assert state["acceptance"]["authorization_recorded"] is True

        stop(process)
        origin, process = boot_instance(tmp_path, acceptance_fixture=True)
        page.goto(origin + "/", wait_until="domcontentloaded", timeout=30000)
        page.get_by_role("banner").get_by_text("工作台").wait_for(timeout=20000)
        page.get_by_role("navigation", name="主导航").get_by_text("更新记录", exact=True).click()
        page.get_by_role("button", name="验收通过 · 发布处理中").wait_for(timeout=10000)
        assert page.get_by_role("button", name="验收通过 · 发布处理中").is_disabled()
        assert page.get_by_role("button", name="验收不通过").is_disabled()
        assert posts == [{"sha": RUNNING, "version": "0.8.8"}]
    finally:
        page.close()
        stop(process)


def test_browser_coalesces_capabilities_refresh_and_surfaces_real_failure(browser, tmp_path):
    origin, process = boot_instance(tmp_path)
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    capability_calls = []
    page.add_init_script("setInterval(() => { window.dispatchEvent(new Event('focus')); document.dispatchEvent(new Event('visibilitychange')) }, 10)")
    def capabilities(route):
        capability_calls.append(route.request.url)
        time.sleep(0.4)  # Keep the first request in flight while focus events fire.
        route.fulfill(status=503, content_type="application/json",
                      body=json.dumps({"detail": "upstream secret detail"}))
    page.route("**/api/hostops/v1/agent-pool/capabilities", capabilities)
    try:
        page.goto(origin + "/", wait_until="domcontentloaded", timeout=30000)
        page.fill("#login-password", ADMIN_PASSWORD)
        page.click("button.login-submit")
        page.wait_for_selector("text=工作台", timeout=20000)
        page.get_by_role("navigation", name="主导航").get_by_text("Agent 管理", exact=True).click()
        page.get_by_text("Agent 权限状态暂不可用").wait_for(timeout=10000)
        page.get_by_text("CapabilitiesRequestFailed").wait_for(timeout=10000)
        assert len(capability_calls) == 1
        assert page.get_by_text("upstream secret detail").count() == 0
    finally:
        stop(process)


def test_browser_blocks_drift_and_does_not_treat_unavailable_as_empty(browser, tmp_path):
    page, process = logged_in(browser, tmp_path)
    try:
        drifted = payload(
            ready=False,
            reason="preview 已更新，当前页面仍是旧版，请等待自动部署后刷新",
            preview_sha="e" * 40,
        )
        open_releases(page, drifted, "preview 已更新，当前页面仍是旧版，请等待自动部署后刷新")
        assert page.get_by_text("累计验收功能聚合").count() >= 1
        accept = page.get_by_role("button", name=re.compile(r"^验\s*收\s*通\s*过$"))
        assert accept.is_disabled()
        accept.click(force=True)
        assert page.get_by_role("dialog").count() == 0

        unavailable = payload(features=[], features_unavailable=True)
        open_releases(page, unavailable, "累计功能清单暂时无法取得", replace=True)
        assert page.get_by_text("没有待发布的累计功能").count() == 0
        assert page.get_by_text("对比未列出可展示的变更").count() == 0
        hostile = payload(features=[
            {"pr": "445", "title": "<img src=x onerror=alert(1)>"},
            {"pr": None, "title": "direct commit"},
        ])
        open_releases(page, hostile, "direct commit", replace=True)
        assert page.locator("img[src='x']").count() == 0
        assert page.get_by_text("<img src=x onerror=alert(1)>").count() >= 1
        assert page.locator("a[href*='pull/445']").count() == 0
        assert page.get_by_text("direct commit").count() >= 1
    finally:
        stop(process)


def test_browser_carry_over_and_sha_drift_refuse_the_old_confirmation(browser, tmp_path):
    page, process = logged_in(browser, tmp_path)
    try:
        open_releases(page, payload(baseline_carried=True), "先前验收已因发布基线变化结转")
        assert page.get_by_text("查看验收或修复任务").count() == 0
        page.get_by_role("button", name=re.compile(r"^验\s*收\s*通\s*过$")).click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for()
        assert RUNNING in dialog.inner_text()
        page.get_by_role("button", name=re.compile(r"^取\s*消$")).click()
        moved = payload(baseline_carried=True)
        moved["running_sha"] = "c" * 40
        moved["acceptance"] = {**moved["acceptance"], "preview_sha": "c" * 40, "main_sha": MAIN}
        open_releases(page, moved, "cccccccccc", replace=True)
        running_card = page.locator(".ant-card").filter(has_text="当前运行版本")
        assert running_card.get_by_text("c" * 40).count() == 1
        assert running_card.get_by_text(RUNNING).count() == 0
        page.get_by_role("button", name=re.compile(r"^验\s*收\s*通\s*过$")).click()
        refreshed = page.locator(".ant-modal-content").last
        refreshed.wait_for()
        assert "c" * 40 in refreshed.inner_text()
        assert RUNNING not in refreshed.inner_text()
    finally:
        stop(process)
