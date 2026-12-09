"""Core API for the empty App workbench."""
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from pathlib import Path
import subprocess
from urllib.parse import quote
from typing import Annotated

from .agent_service_client import RequestError, ServiceUnavailable
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session
from starlette.middleware.gzip import GZipMiddleware

from . import admin_settings, auth, api_query_snapshot, development_tasks, feedback_progress, feedback_delivery, foundation_version, operations, page_contract, pr_tracking, pr_conflict_controls, manual_pr_actions, release_acceptance, pr_draft_controls
from .db import engine, get_db
from . import api_performance
from . import feedback_attachments, feedback_queue, feedback_tasks
from .models import UserFeedback
from .request_limits import RequestBodyLimits

def start_network_center():
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("NETWORK_CENTER_BACKGROUND") == "0":
        return
    try:
        from . import network_center
        network_center.start_background()
    except (OSError, ValueError):
        return


def start_host_resources():
    if os.getenv("PYTEST_CURRENT_TEST"):
        return
    try:
        from .host_resources import sampler
        sampler.start()
    except (OSError, ValueError):
        return


@asynccontextmanager
async def app_lifespan(_app):
    start_network_center()
    start_host_resources()
    if not os.getenv("PYTEST_CURRENT_TEST"):
        running_sha = os.getenv("APP_RUNNING_SHA", "")
        if pr_tracking.valid_sha(running_sha):
            api_query_snapshot.publish_runtime_state(running_sha=running_sha, version=app.version)
            try:
                snapshot = api_query_snapshot.read_current()
                if snapshot is None or snapshot.get("runtime_sha_mismatch"):
                    from scripts.sync_development_tasks import enqueue_refresh
                    enqueue_refresh(full=False)
            except (OSError, ValueError, TypeError):
                pass
    try:
        yield
    finally:
        if not os.getenv("PYTEST_CURRENT_TEST"):
            try:
                from .host_resources import sampler
                sampler.stop()
            except (OSError, ValueError):
                pass


RELEASE_NOTES = Path(__file__).with_name("release_notes.json")
VERSION_METADATA_CACHE = Path(__file__).resolve().parents[1] / "logs" / "deployed-version-metadata.json"
app = FastAPI(title="Web App Foundation", version=json.loads(RELEASE_NOTES.read_text(encoding="utf-8"))[0]["version"], docs_url="/docs" if os.getenv("APP_ENABLE_DOCS") == "true" else None, openapi_url="/openapi.json" if os.getenv("APP_ENABLE_DOCS") == "true" else None, lifespan=app_lifespan)
app.add_middleware(RequestBodyLimits)
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)


@app.middleware("http")
async def api_performance_metrics(request: Request, call_next):
    if not request.url.path.startswith("/api/"):
        return await call_next(request)
    supplied = request.headers.get("x-request-id", "")
    request_id = supplied if len(supplied) <= 80 and supplied.isascii() and supplied.isprintable() else None
    metrics = api_performance.begin(request_id)
    token = api_performance.bind(metrics)
    response = None
    try:
        response = await call_next(request)
        return response
    finally:
        status = response.status_code if response is not None else 500
        total = api_performance.finish(metrics, route=request.url.path, status=status)
        api_performance.reset(token)
        if response is not None:
            response.headers["X-Request-ID"] = metrics["request_id"]
            response.headers["Server-Timing"] = f"app;dur={total:.3f}"
            if metrics.get("generation"):
                response.headers["X-Snapshot-Generation"] = metrics["generation"]


@event.listens_for(engine, "before_cursor_execute")
def _api_db_query_started(_conn, _cursor, _statement, _parameters, context, _executemany):
    if api_performance._current.get() is not None:
        context._api_perf_started = time.perf_counter()


@event.listens_for(engine, "after_cursor_execute")
def _api_db_query_finished(_conn, _cursor, _statement, _parameters, context, _executemany):
    started = getattr(context, "_api_perf_started", None)
    if started is not None:
        api_performance.record("db_ms", (time.perf_counter() - started) * 1000)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
    if request.url.scheme == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def authorize(request: Request, db: Session = Depends(get_db)):
    started = time.perf_counter()
    try:
        return auth.authorize_request(request, db)
    finally:
        api_performance.record("auth_ms", (time.perf_counter() - started) * 1000)

class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)

@app.post("/api/login")
def login(req: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return auth.login(request, response, db, req.username, req.password)

@app.get("/api/session")
def current_session(request: Request, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return auth.session_info(request, db)

@app.post("/api/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return auth.logout(request, response, db)

class ChangePasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class RenameWorkspaceIn(BaseModel):
    workspace_name: str = Field(min_length=1, max_length=80)
    reference_name: str = Field(min_length=1, max_length=80)


@app.get("/api/branding")
def public_branding(response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        return admin_settings.public()
    except (OSError, ValueError):
        raise HTTPException(503, "应用名称暂不可用") from None


@app.get("/api/executions", dependencies=[Depends(authorize)])
def executions_history(response: Response, limit: int = 50):
    """Read-only real execution records for the application's own project."""
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if type(limit) is not int or not 1 <= limit <= 100:
        raise HTTPException(422, "参数无效")
    if not agent_pool.scope_available("application"):
        return {"available": False, "executions": []}
    try:
        rows = agent_pool.call("application", "execution/history", {"limit": limit}, allow_list=True)
    except (RequestError, ServiceUnavailable, HTTPException) as error:
        return {"available": False, "executions": [], "reason": type(error).__name__}
    if not isinstance(rows, list):
        raise HTTPException(503, "执行记录格式未知")
    return {"available": True, "executions": rows}


@app.get("/api/sessions", dependencies=[Depends(authorize)])
def sessions_activity(response: Response, after: int = 0, limit: int = 50):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 200:
        raise HTTPException(422, "游标参数无效")
    if not agent_pool.scope_available("application"):
        return {"available": False, "sessions": []}
    try:
        rows = agent_pool.call("application", "execution/sessions", allow_list=True)
    except (RequestError, ServiceUnavailable, HTTPException) as error:
        # An agent that does not serve this API is unavailable, not an
        # "unknown endpoint" surfaced to the browser. agent_pool translates an
        # agent 404/400/409/413 into HTTPException, so both forms are handled.
        return {"available": False, "sessions": [], "reason": type(error).__name__}
    if not isinstance(rows, list):
        raise HTTPException(503, "会话记录格式未知")
    return {"available": True, "sessions": rows}


@app.get("/api/sessions/messages", dependencies=[Depends(authorize)])
def sessions_messages(execution: int, after: int = 0, limit: int = 50, response: Response = None):
    """Cursor continued reading of one execution's public event stream."""
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if type(execution) is not int or execution <= 0 or type(after) is not int or after < 0 \
            or type(limit) is not int or not 1 <= limit <= 200:
        raise HTTPException(422, "参数无效")
    if not agent_pool.scope_available("application"):
        return {"available": False, "messages": [], "cursor": after}
    try:
        page = agent_pool.call("application", "execution/sessions/messages",
                               {"execution": execution, "after": after, "limit": limit})
    except (RequestError, ServiceUnavailable, HTTPException) as error:
        return {"available": False, "messages": [], "cursor": after, "reason": type(error).__name__}
    if not isinstance(page, dict):
        raise HTTPException(503, "会话消息格式未知")
    return {"available": True, **page}


@app.post("/api/sessions/takeover", dependencies=[Depends(authorize)])
def sessions_takeover(execution: int, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        body = agent_pool.call("application", "execution/sessions/takeover", {"execution": execution})
    except (RequestError, ServiceUnavailable, HTTPException) as error:
        raise HTTPException(503, "Agent 服务暂不可用：" + type(error).__name__) from None
    if not isinstance(body, dict):
        raise HTTPException(503, "接管摘要格式未知")
    return body


@app.get("/api/modules", dependencies=[Depends(authorize)])
def module_registry(response: Response):
    """Sealed startup inventory. This route cannot register or replace a module."""
    response.headers["Cache-Control"] = "no-store"
    inventory = getattr(app.state, "module_sdk_inventory", None)
    if not isinstance(inventory, tuple):
        raise HTTPException(503, "模块登记格式未知")
    rows = []
    for item in inventory:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or not isinstance(item.get("version"), str) or type(item.get("sdk_version")) is not int):
            raise HTTPException(503, "模块登记格式未知")
        rows.append({"id": item["id"], "version": item["version"], "sdk_version": item["sdk_version"]})
    return {"registration": "sealed", "modules": rows}


class NetworkRetestIn(BaseModel):
    target: str | None = None
    mode: str | None = None
    diagnosis: bool = False


@app.get("/api/network/status", dependencies=[Depends(authorize)])
def network_status(response: Response):
    from . import network_center
    response.headers["Cache-Control"] = "no-store"
    try:
        return network_center.view()
    except (OSError, ValueError) as error:
        raise HTTPException(503, f"网络中心探测暂不可用：{type(error).__name__}") from None


@app.post("/api/network/retest", dependencies=[Depends(authorize)])
def network_retest(response: Response, body: NetworkRetestIn | None = None):
    from . import network_center
    response.headers["Cache-Control"] = "no-store"
    body = body or NetworkRetestIn()
    try:
        result = network_center.enqueue(
            kind="retest" if body.target else "snapshot",
            target=body.target, mode=body.mode, diagnosis=body.diagnosis, start_worker=True)
    except (OSError, ValueError) as error:
        raise HTTPException(503, f"网络中心探测暂不可用：{type(error).__name__}") from None
    if not result["accepted"]:
        raise HTTPException(result["http_status"], result["reason"])
    payload = network_center.view()
    payload.update(accepted=True, ticket=result["ticket"])
    response.status_code = result["http_status"]
    return payload


@app.post("/api/network/rollback", dependencies=[Depends(authorize)])
def network_rollback(ticket: str, response: Response):
    from . import network_center
    response.headers["Cache-Control"] = "no-store"
    try:
        result = network_center.rollback(ticket)
    except (OSError, ValueError) as error:
        raise HTTPException(503, f"网络中心探测暂不可用：{type(error).__name__}") from None
    if result.get("rolled_back") is False:
        raise HTTPException(result.get("http_status", 409), result.get("reason", "无法撤回"))
    return result


@app.get("/api/notifications", dependencies=[Depends(authorize)])
def notifications_list(response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        return {"available": False, "messages": [], "subscriptions": [],
                "subscription_updates": "unsupported"}
    try:
        messages = agent_pool.call("application", "notifications", allow_list=True)
        subscriptions = agent_pool.call("application", "notifications/subscriptions", allow_list=True)
    except (RequestError, ServiceUnavailable, HTTPException) as error:
        return {"available": False, "messages": [], "subscriptions": [],
                "subscription_updates": "unsupported", "reason": type(error).__name__}
    if not isinstance(messages, list) or not isinstance(subscriptions, list):
        raise HTTPException(503, "通知记录格式未知")
    # The authenticated Agent API supports PUT /notifications/subscriptions; the
    # browser may offer changes whenever the application scope is available.
    return {"available": True, "messages": messages, "subscriptions": subscriptions,
            "subscription_updates": "supported"}


@app.get("/api/notifications/channels", dependencies=[Depends(authorize)])
def notification_channels(response: Response):
    from . import agent_pool
    from .notification_view import public_channels
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        return {"available": False, "channels": []}
    try:
        rows = public_channels(agent_pool.call("application", "notifications/channels"))
    except (RequestError, ServiceUnavailable, HTTPException) as error:
        return {"available": False, "channels": [], "reason": type(error).__name__}
    except ValueError:
        raise HTTPException(503, "通知渠道状态格式未知") from None
    return {"available": True, "channels": rows}


class ChannelUpsert(BaseModel):
    channel: str
    name: str = ""
    enabled: bool = True
    config: dict = Field(default_factory=dict)


class ChannelInstanceIn(BaseModel):
    channel: str
    name: str = ""
    enabled: bool = True
    config: dict = Field(default_factory=dict)
    instance_id: int | None = None


class NotificationQuery(BaseModel):
    before: int | None = None
    after: int | None = None
    created_after: int | None = None
    limit: int = 50
    event: str | None = None
    severity: str | None = None
    read: bool | None = None
    archived: bool | None = None


class NotificationBulk(BaseModel):
    sequences: list[int] = Field(default_factory=list)
    all: bool = False


class SubscriptionRule(BaseModel):
    event: str
    enabled: bool = True
    quiet_start: int = 0
    quiet_end: int = 0
    digest: bool = False
    digest_hour: int = 9
    channels: list[str] = Field(default_factory=lambda: ["inapp"])
    recipients: list[str] = Field(default_factory=list)


class NotificationSettingsIn(BaseModel):
    default_recipients: list[str] | None = None
    recipient_groups: list[str] | None = None
    timezone: str | None = None
    quiet_start: int | None = None
    quiet_end: int | None = None
    weekday_enabled: bool | None = None
    weekend_enabled: bool | None = None
    severity_normal: bool | None = None
    severity_important: bool | None = None
    severity_urgent: bool | None = None
    urgent_break_quiet: bool | None = None


class DeliveryQuery(BaseModel):
    limit: int = 100
    channel: str | None = None
    state: str | None = None
    event: str | None = None
    after: int | None = None


@app.put("/api/notifications/channels", dependencies=[Depends(authorize)])
def notifications_channel_upsert(body: ChannelUpsert, response: Response):
    """Register or edit one delivery channel; secrets are never part of config."""
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/channels",
                               {"channel": body.channel, "name": body.name,
                                "config": body.config, "enabled": body.enabled},
                               method="PUT")
    except (RequestError, ServiceUnavailable, HTTPException) as error:
        raise HTTPException(503, "渠道登记失败：" + type(error).__name__) from None


@app.post("/api/notifications/channels/test", dependencies=[Depends(authorize)])
def notifications_channel_test(channel: str, response: Response = None):
    """Ask the service to send one real test notification to the channel."""
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/channels/test", {"channel": channel})
    except (RequestError, ServiceUnavailable, HTTPException) as error:
        raise HTTPException(503, "渠道测试失败：" + type(error).__name__) from None


@app.post("/api/notifications/read", dependencies=[Depends(authorize)])
def notifications_read(sequence: int, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/read", {"sequence": sequence})
    except (RequestError, ServiceUnavailable, HTTPException) as error:
        # An agent that does not serve this API must not leak its own detail.
        raise HTTPException(503, "Agent 服务暂不可用：" + type(error).__name__) from None


@app.get("/api/notifications/subscriptions", dependencies=[Depends(authorize)])
def notifications_subscriptions(response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        return {"available": False, "subscriptions": [], "reason": "当前实例未配置 Agent 服务权限"}
    try:
        return {"available": True,
                "subscriptions": agent_pool.call("application", "notifications/subscriptions",
                                                 allow_list=True)}
    except (RequestError, ServiceUnavailable, HTTPException) as error:
        return {"available": False, "subscriptions": [], "reason": type(error).__name__}


@app.put("/api/notifications/subscriptions", dependencies=[Depends(authorize)])
def notifications_subscription(event: str, enabled: bool, quiet_start: int = 0, quiet_end: int = 0,
                               digest: bool = False, digest_hour: int = 9, response: Response = None):
    """Forward one subscription change to the notification service.

    The agent validates the event, the quiet window and the digest hour; an
    unavailable service answers 503 with the error class, never a fake 200."""
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/subscriptions",
                               {"event": event, "enabled": enabled, "quiet_start": quiet_start,
                                "quiet_end": quiet_end, "digest": digest, "digest_hour": digest_hour},
                               method="PUT")
    except (RequestError, ServiceUnavailable, HTTPException) as error:
        raise HTTPException(503, "Agent 服务暂不可用：" + type(error).__name__) from None




@app.post("/api/notifications/query", dependencies=[Depends(authorize)])
def notifications_query(body: NotificationQuery, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    payload = body.model_dump(exclude_none=True)
    try:
        return agent_pool.call("application", "notifications/query", payload, allow_list=True)
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "通知查询失败：" + type(error).__name__) from None


@app.get("/api/notifications/stats", dependencies=[Depends(authorize)])
def notifications_stats(response: Response):
    response.headers["Cache-Control"] = "no-store"
    snapshot = current_api_query_snapshot()
    if snapshot is None:
        return {"today": 0, "delivered": 0, "abnormal": 0, "unread": 0,
                "available": False, "stale": True, "snapshot_state": "initializing"}
    stored = snapshot.get("notification_stats")
    if not isinstance(stored, dict):
        stored = {"today": 0, "delivered": 0, "abnormal": 0, "unread": 0,
                  "available": False, "stale": True,
                  "sanitized_error": "NotificationStatsProjectionMissing"}
    stats = dict(stored)
    notification_status = api_query_snapshot.module_status(snapshot, "notifications")
    stats.update(snapshot_state="ready", generation=snapshot.get("generation"), sync_status=notification_status)
    if notification_status.get("stale", True):
        stats.update(available=False, stale=True, sanitized_error="BackgroundSyncFailed")
    return stats


@app.post("/api/notifications/detail", dependencies=[Depends(authorize)])
def notifications_detail(sequence: int, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/detail", {"sequence": sequence})
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "通知详情读取失败：" + type(error).__name__) from None


@app.post("/api/notifications/read-all", dependencies=[Depends(authorize)])
def notifications_read_all(response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/read-all", {})
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "全部标记已读失败：" + type(error).__name__) from None


@app.post("/api/notifications/archive", dependencies=[Depends(authorize)])
def notifications_archive(body: NotificationBulk, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/archive",
                               {"sequences": body.sequences, "all": body.all})
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "归档失败：" + type(error).__name__) from None


@app.post("/api/notifications/clear", dependencies=[Depends(authorize)])
def notifications_clear(body: NotificationBulk, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/clear",
                               {"sequences": body.sequences, "all": body.all})
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "清理失败：" + type(error).__name__) from None


@app.put("/api/notifications/subscriptions/rule", dependencies=[Depends(authorize)])
def notifications_subscription_rule(body: SubscriptionRule, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/subscriptions/rule",
                               body.model_dump(), method="PUT")
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "订阅规则保存失败：" + type(error).__name__) from None


@app.post("/api/notifications/subscriptions/delete", dependencies=[Depends(authorize)])
def notifications_subscription_delete(event: str, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/subscriptions/delete", {"event": event})
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "订阅规则删除失败：" + type(error).__name__) from None


@app.post("/api/notifications/subscriptions/reset", dependencies=[Depends(authorize)])
def notifications_subscription_reset(response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/subscriptions/reset", {})
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "恢复默认订阅失败：" + type(error).__name__) from None


@app.get("/api/notifications/settings", dependencies=[Depends(authorize)])
def notifications_settings(response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        return {"available": False, "default_recipients": [], "recipient_groups": [],
                "timezone": "Asia/Shanghai", "quiet_start": 0, "quiet_end": 0,
                "weekday_enabled": True, "weekend_enabled": True,
                "severity_normal": True, "severity_important": True,
                "severity_urgent": True, "urgent_break_quiet": True}
    try:
        return {**agent_pool.call("application", "notifications/settings"), "available": True}
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        return {"available": False, "default_recipients": [], "recipient_groups": [],
                "timezone": "Asia/Shanghai", "quiet_start": 0, "quiet_end": 0,
                "weekday_enabled": True, "weekend_enabled": True,
                "severity_normal": True, "severity_important": True,
                "severity_urgent": True, "urgent_break_quiet": True,
                "reason": type(error).__name__}


@app.put("/api/notifications/settings", dependencies=[Depends(authorize)])
def notifications_settings_update(body: NotificationSettingsIn, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/settings",
                               body.model_dump(exclude_none=True), method="PUT")
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "通知设置保存失败：" + type(error).__name__) from None


@app.get("/api/notifications/channels/list", dependencies=[Depends(authorize)])
def notifications_channels_list(response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        return {"available": False, "channels": []}
    try:
        return {"available": True,
                "channels": agent_pool.call("application", "notifications/channels/list", allow_list=True)}
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        return {"available": False, "channels": [], "reason": type(error).__name__}


@app.put("/api/notifications/channels/instance", dependencies=[Depends(authorize)])
def notifications_channel_instance(body: ChannelInstanceIn, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/channels/instance", body.model_dump(),
                               method="PUT")
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "渠道实例保存失败：" + type(error).__name__) from None


@app.post("/api/notifications/channels/test-instance", dependencies=[Depends(authorize)])
def notifications_channel_test_instance(channel: str, instance_id: int | None = None,
                                        response: Response = None):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/channels/test-instance",
                               {"channel": channel, "instance_id": instance_id})
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "渠道测试失败：" + type(error).__name__) from None


@app.post("/api/notifications/channels/delete", dependencies=[Depends(authorize)])
def notifications_channel_delete(instance_id: int, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/channels/delete", {"id": instance_id})
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "渠道删除失败：" + type(error).__name__) from None


@app.post("/api/notifications/channels/references", dependencies=[Depends(authorize)])
def notifications_channel_references(instance_id: int, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/channels/references", {"id": instance_id})
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "关联关系读取失败：" + type(error).__name__) from None


@app.post("/api/notifications/deliveries", dependencies=[Depends(authorize)])
def notifications_deliveries(body: DeliveryQuery, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        return {"available": False, "deliveries": []}
    try:
        return {"available": True,
                "deliveries": agent_pool.call("application", "notifications/deliveries",
                                              body.model_dump(exclude_none=True), allow_list=True)}
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        return {"available": False, "deliveries": [], "reason": type(error).__name__}


@app.post("/api/notifications/deliveries/retry", dependencies=[Depends(authorize)])
def notifications_delivery_retry(sequence: int, response: Response):
    from . import agent_pool
    response.headers["Cache-Control"] = "no-store"
    if not agent_pool.scope_available("application"):
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        return agent_pool.call("application", "notifications/deliveries/retry", {"sequence": sequence})
    except HTTPException:
        raise
    except (RequestError, ServiceUnavailable) as error:
        raise HTTPException(503, "投递重试失败：" + type(error).__name__) from None



@app.get("/api/v1/account/settings", dependencies=[Depends(authorize)])
def account_settings(response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        return admin_settings.public()
    except (OSError, ValueError):
        raise HTTPException(503, "读取应用设置失败") from None


@app.post("/api/v1/account/settings")
def rename_workspace(req: RenameWorkspaceIn, request: Request, response: Response, db: Session = Depends(get_db)):
    auth.authorize_session(request, db)
    response.headers["Cache-Control"] = "no-store"
    try:
        names = {"workspace_name": admin_settings.validate_name(req.workspace_name),
                 "reference_name": admin_settings.validate_name(req.reference_name)}
        admin_settings.update_names(names["workspace_name"], names["reference_name"])
        return names
    except (OSError, ValueError) as exc:
        raise HTTPException(422 if isinstance(exc, ValueError) else 503,
                            str(exc) if isinstance(exc, ValueError) else "设置保存失败") from None


@app.post("/api/v1/account/password")
def update_password(req: ChangePasswordIn, request: Request, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return auth.change_password(request, db, req.current_password, req.new_password)


@app.get("/api/health")
def health():
    # Authorization answers 401 before the feedback route body. This probe is
    # what the deploy health check can see without a session or a second service.
    try:
        page_contract.feedback_overlay_smoke(pr_tracking.runtime_mode())
    except Exception:
        return Response(content='{"status":"unavailable"}', media_type="application/json",
                        status_code=503)
    return {"status": "ok"}


class DevelopmentDocumentIn(BaseModel):
    name: str = Field(min_length=1, max_length=180)
    content: str = Field(min_length=1)


class FeedbackIn(BaseModel):
    category: str = Field(pattern="^(bug|suggestion|acceptance)$")
    message: str = Field(min_length=5, max_length=12000)
    task_name: str | None = Field(default=None, max_length=160)
    version_enabled: bool = True
    screenshots: list[str] = Field(default_factory=list, max_length=9)
    documents: list[DevelopmentDocumentIn] = Field(default_factory=list, max_length=3)


def feedback_identity(req):
    """Validate the optional human task identity and return stored fields."""
    try:
        target_version = None
        if (req.version_enabled and isinstance(req.task_name, str) and req.task_name.strip()
                and os.getenv("APP_BASE_PREVIEW") == "1"):
            snapshot = current_api_query_snapshot()
            running_sha = os.getenv("APP_RUNNING_SHA", "")
            release = snapshot.get("release_notes") if isinstance(snapshot, dict) else None
            status = api_query_snapshot.module_status(snapshot, "release_notes") if snapshot else {}
            if (not isinstance(snapshot, dict) or snapshot.get("running_sha") != running_sha
                    or status.get("stale") is True):
                raise HTTPException(503, "版本目标同步暂不可用，请稍后重试")
            target_version = feedback_tasks.target_version_from_projection(release)
            if target_version is None:
                raise HTTPException(503, "无法根据 Main 与 Preview 的版本记录确定任务目标版本")
        name, version, enabled = feedback_tasks.task_identity(
            req.task_name, req.version_enabled, target_version=target_version)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return name, version, enabled


def feedback_files(req):
    """Normalize screenshots and development documents, or reject the submission."""
    try:
        images = feedback_attachments.normalize(req.screenshots)
        documents = feedback_attachments.normalize_documents(
            [{"name": item.name, "content": item.content} for item in req.documents])
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return images, documents


def store_feedback_files(feedback_id, images, documents):
    """Save attachments. A later failure removes files created by this attempt."""
    saved_images = False
    try:
        if images:
            feedback_attachments.save("feedback", feedback_id, images)
            saved_images = True
        if documents:
            feedback_attachments.save_documents(feedback_id, documents)
    except (OSError, ValueError):
        if saved_images:
            try:
                feedback_attachments.remove_saved("images", feedback_id)
            except OSError:
                pass
        if documents:
            try:
                feedback_attachments.remove_saved("documents", feedback_id)
            except OSError:
                pass
        raise


@app.post("/api/v1/feedback", dependencies=[Depends(authorize)])
def submit_feedback(req: FeedbackIn, db: Session = Depends(get_db)):
    task_name, version, enabled = feedback_identity(req)
    row = UserFeedback(category=req.category, message=req.message.strip(),
                       task_name=task_name, version=version, version_enabled=enabled,
                       status=feedback_queue.submission_status(req.category))
    if len(row.message) < 5:
        raise HTTPException(422, "Feedback too short")
    images, documents = feedback_files(req)
    db.add(row)
    db.flush()
    if images or documents:
        try:
            store_feedback_files(row.id, images, documents)
        except (OSError, ValueError):
            db.rollback()
            raise HTTPException(503, "附件保存失败，反馈未提交") from None
    db.commit()
    return {"id": row.id, "status": row.status}

class FeedbackDraftIn(BaseModel):
    category: str = Field(pattern="^(bug|suggestion|acceptance)$")
    message: str = Field(default="", max_length=12000)
    task_name: str | None = Field(default=None, max_length=160)
    version_enabled: bool = True


@app.post("/api/v1/feedback/drafts", dependencies=[Depends(authorize)])
def create_feedback_draft(req: FeedbackDraftIn, db: Session = Depends(get_db)):
    task_name, version, enabled = feedback_identity(req)
    row = UserFeedback(category=req.category, message=req.message.strip(),
                       task_name=task_name, version=version, version_enabled=enabled, status="draft")
    db.add(row)
    db.commit()
    return {"id": row.id, "status": row.status}


@app.put("/api/v1/feedback/drafts/{feedback_id}", dependencies=[Depends(authorize)])
def edit_feedback_draft(feedback_id: int, req: FeedbackDraftIn, db: Session = Depends(get_db)):
    task_name, version, enabled = feedback_identity(req)
    result = db.execute(update(UserFeedback).where(UserFeedback.id == feedback_id,
        UserFeedback.status == "draft", UserFeedback.github_issue_number.is_(None))
        .values(category=req.category, message=req.message.strip(),
                task_name=task_name, version=version, version_enabled=enabled))
    if result.rowcount != 1:
        raise HTTPException(409, "Only unsent drafts can be edited")
    db.commit()
    return {"id": feedback_id, "status": "draft"}


@app.post("/api/v1/feedback/drafts/{feedback_id}/submit", dependencies=[Depends(authorize)])
def submit_feedback_draft(feedback_id: int, req: FeedbackIn, db: Session = Depends(get_db)):
    message = req.message.strip()
    if len(message) < 5:
        raise HTTPException(422, "Feedback too short")
    task_name, version, enabled = feedback_identity(req)
    images, documents = feedback_files(req)
    status = feedback_queue.submission_status(req.category)
    result = db.execute(update(UserFeedback).where(UserFeedback.id == feedback_id,
        UserFeedback.status == "draft", UserFeedback.github_issue_number.is_(None))
        .values(category=req.category, message=message, task_name=task_name,
                version=version, version_enabled=enabled, status=status))
    if result.rowcount != 1:
        raise HTTPException(409, "Draft already submitted or unavailable")
    if images or documents:
        try:
            store_feedback_files(feedback_id, images, documents)
        except (OSError, ValueError):
            db.rollback()
            raise HTTPException(503, "附件保存失败，反馈未提交") from None
    db.commit()
    return {"id": feedback_id, "status": status}


@app.get("/api/v1/attachments/{scope}/{key}/{attachment_id}", dependencies=[Depends(authorize)])
def get_attachment(scope: str, key: str, attachment_id: str):
    try:
        data = feedback_attachments.read(scope, key, attachment_id)
    except (OSError, ValueError):
        raise HTTPException(404, "截图不存在") from None
    return Response(data, media_type="image/jpeg", headers={"Cache-Control":"private, no-store", "X-Content-Type-Options":"nosniff"})


@app.get("/api/v1/development-documents/{scope}/{key}/{document_id}", dependencies=[Depends(authorize)])
def get_development_document(scope: str, key: str, document_id: str):
    try:
        meta, data = feedback_attachments.read_document(scope, key, document_id)
    except (OSError, ValueError, json.JSONDecodeError):
        raise HTTPException(404, "开发文档不存在") from None
    fallback = "document.pdf" if meta["kind"] == "pdf" else "document.html"
    headers = {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'",
        "Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(meta['name'], safe='')}",
    }
    # HTML prototypes are downloaded as plain text so the browser does not execute them.
    media = "application/pdf" if meta["kind"] == "pdf" else "text/plain; charset=utf-8"
    return Response(data, media_type=media, headers=headers)

def gitea_issue_states(numbers, *, include_status=False):
    """Fetch current forge states for real (non-legacy) feedback issues.

    Legacy GitHub-era numbers must never be resolved through the Gitea forge:
    the same number can belong to an unrelated Gitea issue.
    """
    result = {}
    failed = False
    failure_codes = set()
    failed_numbers = {}
    target = pr_tracking.target()
    if (release_acceptance.forge_provider() != "gitea"
            or not release_acceptance.github_token()
            or not isinstance(target, tuple) or len(target) != 2
            or not isinstance(target[0], str)):
        return {"states": result, "stale": True, "sanitized_error": "ForgeUnavailable"} if include_status else result
    repository = target[0]
    for number in list(dict.fromkeys(numbers))[:100]:
        if type(number) is not int or number <= 0:
            continue
        try:
            row = release_acceptance.github(
                f"/repos/{repository}/issues/{number}", consumer="delivery")
        except release_acceptance.AcceptanceError as exc:
            failed = True
            message = str(exc)
            code = next((status for status in (401, 403, 404, 408, 429, 500, 502, 503, 504)
                         if f"GH-REST-{status}" in message), None)
            failure_codes.add(f"HTTP{code}" if code else "ForgeUnavailable")
            failed_numbers[str(number)] = f"HTTP{code}" if code else "ForgeUnavailable"
            continue
        except (OSError, ValueError, KeyError, TypeError):
            failed = True
            failure_codes.add("ForgeUnavailable")
            failed_numbers[str(number)] = "ForgeUnavailable"
            continue
        if isinstance(row, dict) and row.get("number") == number:
            result[number] = {"state": row.get("state"),
                             "closed_at": row.get("closed_at")}
    missing_numbers = [int(number) for number, code in failed_numbers.items() if code == "HTTP404"]
    return ({"states": result, "stale": failed, "failed_numbers": failed_numbers,
             "missing_numbers": missing_numbers,
             "sanitized_error": ("GiteaIssueStatusUnavailable (" + ", ".join(sorted(failure_codes)) + ")")
             if failed else None}
            if include_status else result)


@app.get("/api/v1/feedback", dependencies=[Depends(authorize)])
def list_feedback(response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    rows = db.scalars(select(UserFeedback).order_by(UserFeedback.id.desc()).limit(100)).all()
    progress = feedback_progress.load_cache()
    pr_cache = pr_tracking.snapshot() if pr_tracking.enabled() else {"prs": []}
    prs = pr_cache.get("prs", []) if not pr_cache.get("stale") else []
    from . import agent_branch_link
    execution = agent_branch_link.annotate_from_activity(feedback_queue.execution_evidence(), prs)
    runtime = pr_tracking.runtime_mode()
    try:
        gitea_feedback = release_acceptance.forge_provider() == "gitea"
    except (OSError, ValueError, TypeError):
        gitea_feedback = False
    snapshot = current_api_query_snapshot()
    from scripts.sync_development_tasks import refresh_status
    task_sync = refresh_status()
    feedback_status = snapshot.get("feedback_issue_states", {}) if snapshot else {}
    issue_states = feedback_status.get("states", {}) if isinstance(feedback_status, dict) else {}
    feedback_states_stale = (snapshot is None
                             or not isinstance(feedback_status, dict)
                             or feedback_status.get("stale", True)
                             or api_query_snapshot.module_status(snapshot, "feedback_issue_states").get("stale", True))
    feedback_issue_sync_status = api_query_snapshot.module_status(snapshot, "feedback_issue_states") if snapshot else {
        "state": "initializing", "stale": True, "sanitized_error": "SnapshotUnavailable",
        "last_attempt_at": None, "last_success_at": None, "last_failure_at": None,
        "consecutive_failures": 0, "next_retry_at": None,
    }
    if isinstance(issue_states, dict):
        issue_states = {int(key): value for key, value in issue_states.items() if str(key).isdigit()}
    result = []
    for x in rows:
        detail = feedback_progress.feedback_details(progress, x.id, x.github_issue_number)
        legacy = bool(detail.get("legacy")) or detail.get("overall_status") == "legacy_migration_record"
        activity = execution.get(str(x.github_issue_number))
        feedback = {
            "created_at": x.created_at.isoformat() if x.created_at else None,
            "synced_at": x.synced_at.isoformat() if x.synced_at else None,
            "github_issue_number": x.github_issue_number,
            **detail,
        }
        if x.status == "draft":
            feedback["overall_status"] = "draft"
        feedback = feedback_delivery.with_execution(feedback, activity)
        extra = {}
        if x.status == "draft":
            extra = {"phase_text": "草稿", "executor_label": "尚未提交",
                     "next_trigger_label": "提交后进入同步队列"}
        elif x.github_issue_number is None:
            feedback["overall_status"] = "pending_sync"
            extra = {"phase_text": "待同步到代码平台", "executor_label": "尚未进入 Agent 调度",
                     "next_trigger_label": "等待反馈同步任务"}
        elif not gitea_feedback:
            # GitHub-era runtime keeps the comment-derived progress cache.
            extra = {}
        elif legacy:
            extra = {"legacy": True,
                     "issue_label": f"历史 Issue #{x.github_issue_number}（已迁移）",
                     "issue_url": None,
                     "phase_text": "已迁移的历史记录，不参与当前 Gitea 执行",
                     "executor_label": "历史记录，不再调度",
                     "next_trigger_label": "—（历史记录）"}
        elif gitea_feedback and feedback_states_stale:
            extra = {"issue_state_stale": True,
                     "issue_sync_status": feedback_issue_sync_status,
                     "phase_text": "Issue 同步异常 · 保留上次交付状态",
                     "executor_label": "状态暂不可用",
                     "next_trigger_label": "等待后台同步恢复"}
        else:
            observed = issue_states.get(x.github_issue_number) or {}
            state = (activity or {}).get("state")
            agent = (activity or {}).get("agent")
            if observed.get("state") == "closed" and state not in {"leased", "started", "pending", "claimed"}:
                # A closed forge issue is not user acceptance. Do not copy
                # closed_at into accepted_at; that made the list say 已验收.
                if feedback.get("overall_status") in {None, "", "awaiting_claim", "pending_sync"}:
                    feedback["overall_status"] = "issue_closed"
                extra = {"phase_text": "Issue 已关闭 · 尚无验收证据",
                         "executor_label": (f"{agent} · Issue 已关闭" if agent else "Issue 已关闭"),
                         "next_trigger_label": "—（Issue 已关闭，不代表已验收）"}
            elif state in ("leased", "started"):
                feedback["overall_status"] = "in_progress"
                extra = {"phase_text": "Agent 正在执行",
                         "executor_label": f"{agent or 'agent'} · 执行中",
                         "next_trigger_label": "执行器心跳中"}
            elif state in ("pending", "claimed"):
                feedback["overall_status"] = "claimed"
                extra = {"phase_text": "已领取，等待执行",
                         "executor_label": f"{agent or 'agent'} · 等待执行",
                         "next_trigger_label": "Agent 调度轮询中"}
            elif state == "completed":
                feedback["overall_status"] = "submitted"
                extra = {"phase_text": "开发完成，等待交付证据",
                         "executor_label": f"{agent} · 执行完成" if agent else "执行完成",
                         "next_trigger_label": "等待 CI / 合并 / 验收"}
            else:
                feedback["overall_status"] = "awaiting_claim"
                extra = {"phase_text": "待 Agent 领取",
                         "executor_label": "等待 Agent 领取",
                         "next_trigger_label": "Agent poller 约每 60 秒轮询"}
        delivery = page_contract.apply_feedback_surface(
            feedback_delivery, {**feedback_delivery.timeline(feedback, prs), **extra}, runtime)
        if extra.get("issue_state_stale"):
            feedback["issue_state_stale"] = True
            feedback["sync_error"] = feedback_status.get("sanitized_error") or "IssueStateStale"
        # Chain evidence replaces the coarse execution hint. Failures win
        # over "waiting for the next stage", including when the issue is closed.
        steps = {row["key"]: row["state"] for row in delivery.get("steps", [])}
        # The feedback table reads the top-level summary fields, not the
        # nested delivery object. Keep them derived from the same evidence.
        if "phase_text" in delivery:
            extra["phase_text"] = delivery["phase_text"]
        if "next_trigger_label" in delivery:
            extra["next_trigger_label"] = delivery["next_trigger_label"]
        if x.status != "draft" and steps.get("accepted") == "complete":
            feedback["overall_status"] = "accepted"
        if extra.get("issue_url", "") is None:
            issue_url = None
        else:
            issue_url = extra.get("issue_url") or forge_page_url(x.github_issue_number, "issues")
        result.append({
            "delivery": delivery,
            "id": x.id, "category": x.category, "message": x.message, "status": x.status,
            "task_name": x.task_name, "version": x.version, "version_enabled": x.version_enabled,
            "attachments": feedback_attachments.listing("feedback", x.id),
            "documents": feedback_attachments.document_listing("feedback", x.id),
            "github_issue_number": x.github_issue_number,
            "issue_url": issue_url,
            "pr_url": forge_page_url(feedback.get("developer_pr"), "pulls"),
            "created_at": x.created_at.isoformat() if x.created_at else None,
            "synced_at": x.synced_at.isoformat() if x.synced_at else None,
            **feedback,
            **extra,
            **({"overall_status": "draft"} if x.status == "draft" else {}),
        })
    return result

def deployment_block_reason(sha):
    status = operations.deploy_status(sha)
    if status["locked"] or status["state"] in {"request_waiting", "request_unacknowledged"}:
        return "部署请求尚未完成，请等待本机健康检查后刷新"
    if status["rollback_failed"] or status["state"] not in {"update_ok", "update_no_change", "unknown"}:
        return "更新器尚无有效完成回执，请检查系统日志并刷新"
    return ""


def forge_page_url(number, kind):
    """Browser page for an issue or pull on the configured forge, or None."""
    if type(number) is not int or not 0 < number < 10_000_000 or kind not in {"issues", "pulls"}:
        return None
    try:
        from .forge_provider import issue_web_url
        repo = release_acceptance.bound_repository()
        if not isinstance(repo, str):
            return None
        url = issue_web_url(repo, number)
    except (ValueError, TypeError, OSError):
        return None
    if kind == "pulls":
        slug = "/pulls/" if release_acceptance.forge_provider() == "gitea" else "/pull/"
        if "/issues/" not in url:
            return None
        url = url.replace("/issues/", slug, 1)
    if (url.startswith("https://github.com/") or url.startswith("http://127.0.0.1:")
            or url.startswith("http://localhost:")):
        return url
    return None


def forge_repository_url():
    sample = forge_page_url(1, "issues")
    if not isinstance(sample, str) or "/issues/" not in sample:
        return None
    return sample.rsplit("/issues/", 1)[0]


def project_acceptance_features(aggregated):
    """Keep the acceptance page on the aggregator's facts, nothing else."""
    if not isinstance(aggregated, dict) or aggregated.get("features_unavailable") is True:
        return {"features": [], "features_unavailable": True}
    raw = aggregated.get("features")
    if not isinstance(raw, list):
        return {"features": [], "features_unavailable": True}
    items = []
    for row in raw[:50]:
        if not isinstance(row, dict):
            continue
        title = row.get("title")
        if not isinstance(title, str):
            continue
        lines = title.splitlines()
        title = (lines[0] if lines else "")[:160].strip()
        if not title:
            continue
        number = row.get("pr")
        if type(number) is not int or not 0 < number < 10_000_000:
            number = None
        source = row.get("source")
        if source not in {"github", "gitea", "legacy_import", "unlinked"}:
            source = "github" if number else "unlinked"
        item = {"pr": number, "title": title, "source": source}
        url = row.get("url")
        if isinstance(url, str) and (
                url.startswith("https://github.com/")
                or url.startswith("http://127.0.0.1:")
                or url.startswith("http://localhost:")):
            item["url"] = url
        items.append(item)
    return {"features": items, "features_unavailable": False}


def acceptance_feature_list(acceptance, running_sha):
    """Project the existing Main-to-candidate list. Failure stays non-blocking."""
    if not acceptance.get("enabled"):
        return {"features": [], "features_unavailable": False}
    main = acceptance.get("main_sha")
    if not release_acceptance.valid_sha(running_sha) or not release_acceptance.valid_sha(main):
        return {"features": [], "features_unavailable": True}
    if running_sha == main:
        return {"features": [], "features_unavailable": False}
    # Refreshing the page must not spend the critical delivery budget submit() uses.
    return project_acceptance_features(
        release_acceptance.features(main, running_sha, consumer="core"))


def candidate_update_details(running_sha, tracking_data=None):
    """Immutable merge-SHA metadata; version notes must not masquerade as PR changes.

    Gitea delivery leaves the PR open and merge_commit_sha empty. The running
    SHA is the Actions tested merge already recorded on a delivered row.
    """
    if os.getenv("APP_BASE_PREVIEW") != "1" or not pr_tracking.valid_sha(running_sha):
        return {}
    gitea = release_acceptance.forge_provider() == "gitea"
    result = {}
    data = (tracking_data if tracking_data is not None else
            pr_tracking.snapshot(pr_tracking.merge_active_snapshot(pr_tracking.read_snapshot())))
    for row in data.get("prs", []):
        number = row.get("number")
        if type(number) is not int or number <= 0:
            continue
        if gitea:
            tested = (row.get("test") or {}).get("tested_merge")
            if row.get("delivered_preview") is True and pr_tracking.valid_sha(tested):
                sha = tested
            elif row.get("merge_state") == "merged" and pr_tracking.valid_sha(row.get("merge_sha")):
                sha = row["merge_sha"]
            else:
                continue
            url = forge_page_url(number, "pulls") or ""
        else:
            sha = row.get("merge_sha")
            if row.get("merge_state") != "merged" or not pr_tracking.valid_sha(sha):
                continue
            url = f"https://github.com/layho/web-app-init-base-env/pull/{number}"
        result[sha] = {"number": number, "title": str(row.get("title") or "")[:300],
                       "url": url,
                       "test_state": (row.get("test") or {}).get("state"),
                       "published_in_main": row.get("published_in_main") is True,
                       "acceptance_decision": (row.get("acceptance") or {}).get("decision")}
    if release_acceptance.enabled():
        try:
            if gitea:
                # Do not adopt a PR merely because /commits/{sha}/pulls lists it.
                # Fill the body only for the number already chosen by tested_merge.
                selected = result.get(running_sha)
                number = selected.get("number") if isinstance(selected, dict) else None
                if type(number) is not int:
                    return result
                pr = release_acceptance.api(f"/pulls/{number}")
                if isinstance(pr, dict) and pr.get("number") == number:
                    result[running_sha] = {**selected,
                        "title": str(pr.get("title") or selected.get("title") or "")[:300],
                        "body": str(pr.get("body") or "")[:4000]}
                return result
            # The association endpoint may also list unrelated containing PRs.
            # Require the exact merged commit and the repository's Preview base.
            rows = release_acceptance.api(f"/commits/{running_sha}/pulls?per_page=100")
            for row in rows if isinstance(rows, list) else []:
                number = row.get("number")
                if (row.get("merge_commit_sha") != running_sha or not row.get("merged_at")
                        or (row.get("base") or {}).get("ref") != "preview"
                        or type(number) is not int or number <= 0):
                    continue
                # Fetch the precise PR to obtain the body if the association response omits it.
                pr = row
                if not isinstance(pr.get("body"), str):
                    pr = release_acceptance.api(f"/pulls/{number}")
                if pr.get("merge_commit_sha") != running_sha or not pr.get("merged_at"):
                    continue
                result[running_sha] = {**result.get(running_sha, {}), "number": number,
                    "title": str(pr.get("title") or "")[:300], "body": str(pr.get("body") or "")[:4000],
                    "url": f"https://github.com/layho/web-app-init-base-env/pull/{number}"}
                break
        except (release_acceptance.AcceptanceError, OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
    return result


def deployed_version_metadata(shas):
    """Read version metadata from exact locally available commits, without fetching."""
    import re
    root = Path(__file__).resolve().parents[1]
    result = {}
    target = pr_tracking.target()
    try:
        identity = json.dumps([release_acceptance.forge_provider(), release_acceptance.forge_base(),
                              target[0] if target else None], separators=(",", ":"))
    except release_acceptance.AcceptanceError:
        identity = "invalid"
    try:
        saved = json.loads(VERSION_METADATA_CACHE.read_text(encoding="utf-8"))
        entries = saved.get("entries", {}) if saved.get("schema") == 1 else {}
        if not isinstance(entries, dict):
            entries = {}
    except (OSError, ValueError, TypeError):
        entries = {}
    changed = False

    def run_git(args):
        started = time.perf_counter()
        api_performance.increment("git_subprocesses")
        try:
            return subprocess.run(args, capture_output=True, text=True, timeout=2, check=True)
        finally:
            api_performance.record("git_ms", (time.perf_counter() - started) * 1000)

    for sha in dict.fromkeys(shas):
        if not pr_tracking.valid_sha(sha):
            continue
        key = identity + "|" + sha
        cached = entries.get(key)
        if isinstance(cached, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+-]{0,39}", cached):
            result[sha] = cached
            api_performance.increment("cache_hits")
            continue
        try:
            entry = run_git(["git", "-C", str(root), "cat-file", "-s", f"{sha}:app/release_notes.json"])
            if not 0 < int(entry.stdout.strip()) <= 1048576:
                continue
            raw = run_git(["git", "-C", str(root), "show", f"{sha}:app/release_notes.json"])
            notes = json.loads(raw.stdout)
            version = notes[0]["version"]
            if isinstance(version, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+-]{0,39}", version):
                result[sha] = version
                entries[key] = version
                changed = True
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, IndexError):
            continue
    if changed:
        VERSION_METADATA_CACHE.parent.mkdir(parents=True, exist_ok=True)
        if len(entries) > 4096:
            entries = dict(list(entries.items())[-4096:])
        fd, name = tempfile.mkstemp(prefix=VERSION_METADATA_CACHE.name + ".",
                                    suffix=".tmp", dir=VERSION_METADATA_CACHE.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"schema": 1, "entries": entries}, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, VERSION_METADATA_CACHE)
        finally:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass
    return result


def current_api_query_snapshot():
    return api_query_snapshot.read_current()


def build_release_notes_projection(running_sha, releases, deployments, tracking_data):
    """Expensive release projection, called only by the background sync worker."""
    acceptance = release_acceptance.state(running_sha)
    readiness = release_acceptance.acceptance_readiness(
        running_sha, app.version, releases[0]["version"], deployments
    ) if acceptance.get("enabled") else {
        "ready": False, "reason": "当前状态不允许提交验收"
    }
    if acceptance.get("enabled"):
        block_reason = deployment_block_reason(running_sha)
        if block_reason:
            readiness.update(ready=False, reason=block_reason)
    updates = candidate_update_details(running_sha, tracking_data)
    versions = deployed_version_metadata([running_sha, acceptance.get("main_sha"),
                                          readiness.get("preview_sha"),
                                          *(row["sha"] for row in deployments)])
    features = acceptance_feature_list(acceptance, running_sha)
    acceptance_body = {**acceptance, **readiness, **features,
                       "ready": readiness["ready"] and acceptance.get("state") == "not_requested"
                               and "is_published" in acceptance
                               and acceptance.get("state") != "unknown"
                               and features.get("features_unavailable") is not True}
    issue_url = forge_page_url(acceptance.get("issue"), "issues")
    if issue_url:
        acceptance_body["issue_url"] = issue_url
    return {"version": app.version, "running_sha": running_sha,
            "versions_by_sha": versions, "releases": releases,
            "deployments": deployments,
            "candidate_mode": os.getenv("APP_BASE_PREVIEW") == "1",
            "candidate_updates": updates, "acceptance": acceptance_body}


def reconcile_local_acceptance(acceptance, running_sha, snapshot_sha, projection_success_at=None):
    """Bind projected acceptance state to the serving SHA and durable receipt.

    A task-sync snapshot can race a submit or a Preview deployment. Never carry
    a prior SHA's decision onto the current runtime, and let the exact local
    receipt win over a projection that predates (or missed) its Gitea issue.
    This helper is intentionally local-only for the GET path.
    """
    value = dict(acceptance) if isinstance(acceptance, dict) else {}
    if pr_tracking.valid_sha(running_sha) and snapshot_sha != running_sha:
        value.update(state="unknown", ready=False, is_published=False,
                     reason="当前运行候选已变化，等待该 SHA 的发布状态快照重建",
                     features=[], features_unavailable=True,
                     snapshot_candidate_mismatch=True)
        value.pop("issue", None)
        value.pop("issue_url", None)
    submission = release_acceptance.local_submission(running_sha)
    if not submission:
        return value
    value.update(decision="accepted", authorization_recorded=True,
                 accepted_at=submission.get("accepted_at"))
    same_issue = (submission.get("issue") is not None
                  and submission.get("issue") == value.get("issue"))
    current_snapshot_published = (snapshot_sha == running_sha
                                  and value.get("state") == "published"
                                  and value.get("is_published") is True)
    projection_is_newer = False
    if isinstance(projection_success_at, str):
        try:
            projected_at = datetime.fromisoformat(projection_success_at.replace("Z", "+00:00"))
            accepted_at = datetime.fromisoformat(submission["accepted_at"].replace("Z", "+00:00"))
            projection_is_newer = (projected_at.tzinfo is not None and accepted_at.tzinfo is not None
                                   and projected_at > accepted_at)
        except ValueError:
            pass
    terminal_for_issue = (current_snapshot_published
                          or (same_issue and value.get("state") == "blocked" and projection_is_newer))
    if terminal_for_issue or value.get("baseline_carried") is True:
        return value
    if submission["state"] == "published":
        value.update(submission, enabled=True, state="published", is_published=True,
                     ready=False, reason="该运行 SHA 已有持久化验收记录")
    else:
        value.update(submission, enabled=True, state="queued", is_published=False,
                     ready=False, reason="验收记录已持久化，正式发布正在处理")
    return value


@app.get("/api/release-notes", dependencies=[Depends(authorize)])
def release_notes(response: Response):
    response.headers["Cache-Control"] = "no-store"
    snapshot = current_api_query_snapshot()
    if snapshot is None:
        releases = json.loads(RELEASE_NOTES.read_text(encoding="utf-8"))
        running_sha = os.getenv("APP_RUNNING_SHA", "unknown")
        acceptance = reconcile_local_acceptance(
            {"enabled": release_acceptance.enabled(), "state": "unknown", "ready": False,
             "stale": True, "reason": "发布状态快照正在初始化"},
            running_sha, None)
        return {"version": app.version, "running_sha": running_sha,
                "versions_by_sha": {}, "releases": releases, "deployments": [],
                "candidate_mode": os.getenv("APP_BASE_PREVIEW") == "1", "candidate_updates": {},
                "acceptance": acceptance,
                "snapshot_state": "initializing", "stale": True}
    result = dict(snapshot.get("release_notes") or {})
    release_status = api_query_snapshot.module_status(snapshot, "release_notes")
    current_running_sha = os.getenv("APP_RUNNING_SHA", "unknown")
    snapshot_running_sha = result.get("running_sha")
    if pr_tracking.valid_sha(current_running_sha):
        if snapshot_running_sha != current_running_sha:
            result["snapshot_running_sha"] = snapshot_running_sha
        result["running_sha"] = current_running_sha
    result["version"] = app.version
    stale = release_status.get("stale", True)
    acceptance = reconcile_local_acceptance(
        result.get("acceptance"), current_running_sha, snapshot_running_sha,
        release_status.get("last_success_at"))
    result["acceptance"] = acceptance
    # Queue state remains queued until publication completes; the owner's
    # durable decision is already accepted. Project it only onto this version's
    # current history row, without mutating release_notes.json.
    if (acceptance.get("decision") == "accepted"
            and acceptance.get("authorization_recorded") is True
            and isinstance(result.get("releases"), list) and result["releases"]
            and isinstance(result["releases"][0], dict)
            and result["releases"][0].get("version") == result.get("version")):
        result["releases"][0] = {**result["releases"][0], "acceptance_status": "accepted"}
    if pr_tracking.runtime_mode() == "single":
        from . import agent_branch_link
        try:
            deploy_state = operations.deploy_status(current_running_sha).get("state")
        except (OSError, ValueError, TypeError, KeyError):
            deploy_state = None
        result = agent_branch_link.mark_deployed_release(result, deploy_state)
    if stale:
        if release_status.get("sanitized_error") == "SnapshotExpired":
            stale_reason = "发布状态快照已过期；已保留上次结果，等待后台同步"
        elif release_status.get("sanitized_error"):
            stale_reason = "发布证据同步异常；已保留上次验收状态"
        else:
            stale_reason = "发布状态快照已过期；已保留上次结果，等待后台同步"
        acceptance.update(ready=False, stale=True,
                          reason=stale_reason)
    result.update(snapshot_state="ready", stale=stale,
                  sync_state=release_status.get("state", snapshot.get("sync_state")),
                  sanitized_error=release_status.get("sanitized_error"),
                  generation=snapshot.get("generation"), acceptance=acceptance,
                  sync_status=release_status)
    return result


class ReleaseAcceptanceIn(BaseModel):
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    version: str = Field(min_length=1, max_length=40)


class ReleaseRejectIn(ReleaseAcceptanceIn):
    reason: str = Field(min_length=5, max_length=2000)
    screenshots: list[str] = Field(default_factory=list, max_length=9)

@app.post("/api/v1/releases/reject")
def reject_release(req: ReleaseRejectIn, request: Request, db: Session = Depends(get_db)):
    auth.authorize_session(request, db)
    if not auth.origin_allowed(request, required=True):
        raise HTTPException(403, "请在基座验收站提交拒绝")
    notes = json.loads(RELEASE_NOTES.read_text(encoding="utf-8"))
    if notes[0]["version"] != req.version or not notes[0].get("acceptance_required"):
        raise HTTPException(409, "当前版本不匹配或无需验收")
    if not release_acceptance.enabled() or req.version != app.version or req.sha != os.getenv("APP_RUNNING_SHA"):
        raise HTTPException(409, "仅允许拒绝当前基座候选版本")
    try:
        images = feedback_attachments.normalize(req.screenshots)
        return release_acceptance.reject(req.sha, req.version, req.reason.strip(), images)
    except (ValueError, release_acceptance.AcceptanceError) as exc:
        raise HTTPException(409, str(exc)) from None
    except OSError:
        raise HTTPException(503, "验收拒绝记录保存失败") from None

@app.post("/api/v1/releases/accept")
def accept_release(req: ReleaseAcceptanceIn, request: Request, response: Response, db: Session = Depends(get_db)):
    auth.authorize_session(request, db)
    if not auth.origin_allowed(request, required=True):
        raise HTTPException(403, "请在基座验收站确认发布")
    if not release_acceptance.enabled():
        raise HTTPException(403, "仅基座验收站允许发起正式发布")
    response.headers["Cache-Control"] = "no-store"
    notes = json.loads(RELEASE_NOTES.read_text(encoding="utf-8"))
    if req.version != app.version or notes[0]["version"] != req.version or not notes[0].get("acceptance_required"):
        raise HTTPException(409, "当前版本不匹配或无需验收")
    deployments = operations.recent_operations(operations.OPERATIONS_LOG, deployments_only=True)
    block_reason = deployment_block_reason(req.sha)
    if block_reason:
        raise HTTPException(409, block_reason)
    deployed = bool(deployments and deployments[0]["sha"] == req.sha and deployments[0]["code"] in {"install_ok", "update_ok"})
    try:
        result = release_acceptance.submit(req.sha, req.version, deployed)
        if result.get("state") not in {"queued", "published"}:
            return result
        try:
            from scripts.sync_development_tasks import enqueue_refresh
            refresh = enqueue_refresh(full=False)
            result = {**result, "projection_refresh": {
                "state": refresh.get("state", "unknown"),
                "task_id": refresh.get("task_id"),
            }}
        except Exception as exc:
            result = {**result, "projection_refresh": {
                "state": "failed", "reason": type(exc).__name__,
            }}
        return result
    except (release_acceptance.AcceptanceError, KeyError, TypeError, OSError) as exc:
        message = str(exc) if isinstance(exc, release_acceptance.AcceptanceError) else "验收请求失败，请检查本机发布日志"
        raise HTTPException(409, message) from None


@app.get("/api/v1/project-info", dependencies=[Depends(authorize)])
def project_info(response: Response, refresh: bool = False):
    response.headers["Cache-Control"] = "no-store"
    info_file = Path(__file__).with_name("project_info.json")
    data = json.loads(info_file.read_text(encoding="utf-8"))
    snapshot = current_api_query_snapshot()
    version_state = snapshot.get("foundation_version") if snapshot else None
    data["foundation_version"] = version_state or {"latest": None, "stale": True,
                                                   "state": "initializing"}
    data["snapshot_state"] = "ready" if snapshot else "initializing"
    data["snapshot_stale"] = (snapshot is None or
                               api_query_snapshot.module_status(snapshot, "version").get("stale", True))
    if snapshot is not None:
        data["sync_statuses"] = snapshot.get("module_statuses", {})
        from scripts.sync_development_tasks import refresh_status
        data["refresh_status"] = refresh_status()
    repository_url = forge_repository_url()
    if repository_url:
        data["repository_url"] = repository_url
    return data


@app.post("/api/v1/project-info/refresh", status_code=202, dependencies=[Depends(authorize)])
def request_project_info_refresh(response: Response):
    response.headers["Cache-Control"] = "no-store"
    from scripts.sync_development_tasks import enqueue_refresh
    state = enqueue_refresh(full=False)
    if state.get("state") == "failed" and state.get("phase") == "rate_limit":
        raise HTTPException(429, "Gitea API 处于限流冷却期；已有版本信息仍可查看")
    return {"accepted": state.get("state") in {"queued", "running"},
            "state": state.get("state", "unknown"), "task_id": state.get("task_id")}


@app.get("/api/v1/development-tasks", dependencies=[Depends(authorize)])
def list_development_tasks(response: Response, refresh: bool = False,
                           limit: Annotated[int | None, Query(gt=0, le=500)] = None,
                           offset: Annotated[int, Query(ge=0, le=100000)] = 0,
                           generation: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
                           order: Annotated[str, Query(pattern="^(number_desc|number_asc|updated|work)$")] = "number_desc"):
    response.headers["Cache-Control"] = "no-store"
    from scripts.sync_development_tasks import refresh_status, active_refresh_status
    snapshot = current_api_query_snapshot()
    if snapshot and isinstance(snapshot.get("generation"), str):
        api_performance.set_generation(snapshot["generation"])
    refresh_state = refresh_status()
    active_state = active_refresh_status()
    task_failed = (refresh_state.get("state") in {"failed", "interrupted"}
                   and refresh_state.get("phase") in {None, "issues", "pulls"})
    if snapshot is None:
        return {"tasks": [], "synced_at": None, "stale": True, "unified": True,
                "snapshot_state": "initializing", "sync_state": refresh_state.get("state", "unknown"),
                "refresh_status": refresh_state, "active_refresh_status": active_state,
                "issue_poll": {"state": "initializing"},
                "pr_tracking": {"prs": [], "stale": True,
                                "manual_actions_available": manual_pr_actions.configured()}}
    tracking = dict(snapshot.get("pr_tracking") or {"prs": [], "stale": True})
    tracking["manual_actions_available"] = manual_pr_actions.configured()
    task_status = api_query_snapshot.module_status(snapshot, "tasks")
    task_status = dict(task_status)
    if task_failed:
        task_status.update(state="failed", stale=True,
                           sanitized_error=task_status.get("sanitized_error") or "BackgroundSyncFailed")
    stale = task_status.get("stale", True)
    if active_state.get("state") == "failed" or (refresh_state.get("state") in {"failed", "interrupted"}
                                                  and refresh_state.get("phase") in {None, "pulls"}):
        tracking["stale"] = True
    tasks = snapshot.get("tasks", [])
    result = {"tasks": tasks, "synced_at": snapshot.get("synced_at"),
              "stale": stale, "unified": True, "snapshot_state": "ready",
              "generation": snapshot.get("generation"),
              "sync_state": "failed" if task_failed and task_status.get("stale") else task_status.get("state", snapshot.get("sync_state", "unknown")),
              "sanitized_error": task_status.get("sanitized_error"), "sync_status": task_status,
              "refresh_status": refresh_state, "active_refresh_status": active_state,
              "issue_poll": snapshot.get("issue_poll", {}), "pr_tracking": tracking}
    if limit is not None:
        current_generation = snapshot.get("generation")
        if generation is not None and generation != current_generation:
            raise HTTPException(409, "Task snapshot generation changed; restart pagination")
        summary = snapshot.get("task_summary")
        if not isinstance(summary, dict):
            summary = development_tasks.task_summary(tasks)
        priority = {"blocked": 0, "review": 1, "testing": 2, "active": 3,
                    "todo": 4, "done": 5, "closed": 6}
        def page_key(task):
            pr_numbers = task.get("pr_numbers") if isinstance(task.get("pr_numbers"), list) else []
            task_number = task.get("number") if type(task.get("number")) is int else 0
            number = max([task_number, *(n for n in pr_numbers if type(n) is int)])
            try:
                updated = datetime.fromisoformat(str(task.get("updated_at") or "").replace("Z", "+00:00")).timestamp()
            except (ValueError, OverflowError, OSError):
                updated = 0
            category = development_tasks.task_category(task)
            if order == "number_asc":
                return task_number
            if order == "updated":
                return (-updated, -task_number)
            if order == "work":
                return (priority.get(category, 4), -updated, -task_number)
            return number
        ordered = sorted(tasks, key=page_key, reverse=order == "number_desc")
        page = ordered[offset:offset + limit]
        result.update(tasks=page, total_tasks=len(tasks), offset=offset,
                      page_limit=limit, next_offset=offset + len(page),
                      has_more=offset + len(page) < len(tasks), page_order=order,
                      task_summary=summary)
    retry_at = refresh_state.get("retry_at")
    if isinstance(retry_at, str):
        try:
            parsed_retry = datetime.fromisoformat(retry_at)
            if parsed_retry.tzinfo is not None and parsed_retry.timestamp() > time.time():
                result["github_retry_at"] = int(parsed_retry.timestamp())
        except (ValueError, OverflowError):
            pass
    return result


@app.post("/api/v1/development-tasks/active-refresh", status_code=202)
def request_active_refresh(request: Request, db: Session = Depends(get_db)):
    auth.authorize_session(request, db)
    if not pr_tracking.enabled():
        raise HTTPException(503, "No verified repository")
    from scripts.sync_development_tasks import enqueue_active_refresh
    try:
        return enqueue_active_refresh()
    except OSError:
        raise HTTPException(503,"活跃PR同步进程启动失败") from None

@app.post("/api/v1/development-tasks/refresh", status_code=202)
def request_task_refresh(request: Request, db: Session = Depends(get_db), full: bool = False):
    auth.authorize_session(request, db)
    if not pr_tracking.enabled():
        raise HTTPException(503, "No verified repository")
    from scripts.sync_development_tasks import enqueue_refresh
    return enqueue_refresh(full=full)


class DraftReleaseIn(BaseModel):
    number: int = Field(ge=1, le=1000000)
    head: str = Field(pattern=r"^[0-9a-f]{40}$")


@app.post("/api/v1/pr-drafts/release")
def release_draft_pr(req: DraftReleaseIn, request: Request, response: Response,
                     db: Session = Depends(get_db)):
    # Admin session + CSRF + same-origin are mandatory; service API tokens
    # must never authorize GitHub PR mutations.
    auth.authorize_session(request, db)
    response.headers["Cache-Control"] = "no-store"
    try:
        return pr_draft_controls.release(req.number, req.head)
    except (pr_draft_controls.DraftReleaseError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(409, str(exc) if isinstance(exc, pr_draft_controls.DraftReleaseError)
                            else "PR 状态已变化，请刷新后重试") from None


class ConflictRepairIn(BaseModel):
    number: int = Field(ge=1, le=1000000)
    head: str = Field(pattern=r"^[0-9a-f]{40}$")
    base: str = Field(pattern=r"^[0-9a-f]{40}$")


@app.post("/api/v1/pr-conflicts/repair")
def request_conflict_repair(req: ConflictRepairIn, request: Request, response: Response,
                            db: Session = Depends(get_db)):
    # A logged-in administrator must explicitly confirm the current HEAD and
    # base. Never accept a browser-specified repository or GitHub token.
    auth.authorize_session(request, db)
    response.headers["Cache-Control"] = "no-store"
    try:
        return pr_conflict_controls.request_repair(req.number, req.head, req.base)
    except (pr_conflict_controls.ConflictError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(409, str(exc) if isinstance(exc, pr_conflict_controls.ConflictError)
                            else "PR 已变化，请刷新后重试") from None


class ManualPRActionIn(BaseModel):
    number: int = Field(ge=1, le=1000000)
    head: str = Field(pattern=r"^[0-9a-f]{40}$")
    base: str = Field(pattern=r"^[0-9a-f]{40}$")


@app.get("/api/v1/pr-actions/failure-detail")
def pr_failure_detail(number: int, head: str, base: str, request: Request, response: Response,
                      db: Session = Depends(get_db)):
    auth.authorize_session(request, db)
    response.headers["Cache-Control"] = "no-store"
    try:
        return pr_tracking.failure_delivery_detail(number, head, base)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@app.post("/api/v1/pr-actions/retry-receipt", status_code=202)
def retry_pr_failure_receipt(req: ManualPRActionIn, request: Request, response: Response,
                             db: Session = Depends(get_db)):
    auth.authorize_session(request, db)
    response.headers["Cache-Control"] = "no-store"
    try:
        return pr_tracking.retry_failure_delivery(req.number, req.head, req.base)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    except (OSError, subprocess.SubprocessError):
        raise HTTPException(503, "回执发送器调用失败，请检查宿主服务") from None


@app.post("/api/v1/pr-actions/test", status_code=202)
def manual_test_pr(req: ManualPRActionIn, request: Request, response: Response,
                   db: Session = Depends(get_db)):
    auth.authorize_session(request, db)
    response.headers["Cache-Control"] = "no-store"
    try:
        return manual_pr_actions.request_test(req.number, req.head, req.base)
    except manual_pr_actions.ManualActionError as exc:
        raise HTTPException(409, str(exc)) from None


@app.post("/api/v1/pr-actions/merge-check", status_code=202)
def manual_merge_pr(req: ManualPRActionIn, request: Request, response: Response,
                    db: Session = Depends(get_db)):
    auth.authorize_session(request, db)
    response.headers["Cache-Control"] = "no-store"
    try:
        return manual_pr_actions.request_merge(req.number, req.head, req.base)
    except manual_pr_actions.ManualActionError as exc:
        raise HTTPException(409, str(exc)) from None


@app.get("/api/v1/system-logs", dependencies=[Depends(authorize)])
def system_logs(request: Request, response: Response, db: Session = Depends(get_db)):
    from . import integration_diagnostics
    auth.authorize_session(request, db)
    response.headers["Cache-Control"] = "no-store"
    return {"events": operations.recent_operations(operations.OPERATIONS_LOG), "integration": integration_diagnostics.read_queue(), "preview_attempts": integration_diagnostics.preview_evidence()}


@app.get("/api/v1/deploy/status", dependencies=[Depends(authorize)])
def deployment_status(response: Response):
    response.headers["Cache-Control"] = "no-store"
    snapshot = current_api_query_snapshot()
    if snapshot is None:
        return {"state": "initializing", "stale": True,
                "snapshot_state": "initializing", "reason": "部署状态快照正在初始化"}
    status = dict(snapshot.get("deploy_status") or {"state": "unavailable"})
    deployment_status = api_query_snapshot.module_status(snapshot, "deployment")
    current_running_sha = os.getenv("APP_RUNNING_SHA", "unknown")
    if pr_tracking.valid_sha(current_running_sha):
        status["runtime_sha"] = current_running_sha
        if status.get("running_sha") != current_running_sha:
            status["snapshot_running_sha"] = status.get("running_sha")
        status["running_sha"] = current_running_sha
    status.update(stale=deployment_status.get("stale", True), generation=snapshot.get("generation"),
                  snapshot_state="ready", sanitized_error=deployment_status.get("sanitized_error"),
                  sync_status=deployment_status)
    if status["stale"]:
        status["reason"] = "部署状态同步异常；已保留上次结果" if deployment_status.get("sanitized_error") else "部署状态快照已过期；等待后台同步"
    return status


@app.get("/api/v1/deploy/check", dependencies=[Depends(authorize)])
def check_deploy_update(response: Response):
    response.headers["Cache-Control"] = "no-store"
    snapshot = current_api_query_snapshot()
    if snapshot is None:
        return {"state": "unavailable", "stale": True,
                "reason": "更新状态快照正在初始化", "snapshot_state": "initializing"}
    result = dict(snapshot.get("deploy_check") or {"state": "unavailable"})
    deploy_module = api_query_snapshot.module_status(snapshot, "deployment")
    result.update(stale=deploy_module.get("stale", True),
                  generation=snapshot.get("generation"),
                  sanitized_error=deploy_module.get("sanitized_error"), sync_status=deploy_module)
    if result["stale"]:
        result["state"] = "unavailable"
        result["reason"] = "更新状态快照已过期；等待后台同步"
    return result


@app.post("/api/v1/deploy/update", status_code=202)
def trigger_update(request: Request, response: Response, db: Session = Depends(get_db)):
    auth.authorize_session(request, db)
    response.headers["Cache-Control"] = "no-store"
    target = operations.updater_target()
    if not target:
        raise HTTPException(503, "当前环境未配置手动部署")
    try:
        operations.request_update(target)
    except (OSError, subprocess.SubprocessError):
        raise HTTPException(503, "无法启动更新任务，请查看 Mac 上的更新服务") from None
    return {"accepted": True}


@app.get("/api/version")
def version(response: Response):
    response.headers["Cache-Control"] = "no-store"
    snapshot = current_api_query_snapshot()
    runtime = snapshot.get("runtime_version") if snapshot else None
    valid_runtime = (isinstance(runtime, dict)
                     and isinstance(runtime.get("version"), str)
                     and isinstance(runtime.get("running_sha"), str)
                     and type(runtime.get("manual_update_available")) is bool)
    # The process environment is the source of truth for the code currently
    # serving this request. A matching but pre-deploy snapshot can remain fresh
    # for several minutes and must not make the updater mistake the old SHA for
    # the candidate it just started.
    running_sha = os.getenv("APP_RUNNING_SHA", "unknown")
    if not pr_tracking.valid_sha(running_sha):
        running_sha = "unknown"
    result = {
        "version": app.version,
        "running_sha": running_sha,
        "manual_update_available": (runtime["manual_update_available"] if valid_runtime else False),
    }
    version_module = api_query_snapshot.module_status(snapshot, "version") if snapshot else {"stale": True}
    result.update(snapshot_state="ready" if snapshot else "initializing",
                  stale=snapshot is None or version_module.get("stale", True) or not valid_runtime,
                  generation=snapshot.get("generation") if snapshot else None,
                  sync_status=version_module)
    if result["stale"]:
        result["manual_update_available"] = False
        result["sanitized_error"] = ((version_module.get("sanitized_error") if snapshot else None)
                                     or ("RuntimeVersionProjectionMissing" if snapshot and not valid_runtime else None))
    return result


from .hostops import router as hostops_router
app.include_router(hostops_router)

from .control_routes_w11 import router as control_w11_router
app.include_router(control_w11_router)

from .module_sdk import mount_modules
from app_modules.registry import MODULES
mount_modules(app, MODULES)


# HTML is never reusable across deployments; hashed assets keep normal caching.
class FoundationStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        if path.rstrip("/") == "hostops":
            path = "index.html"
        response = await super().get_response(path, scope)
        if path in {"", ".", "index.html"} or response.headers.get("content-type","").startswith("text/html"):
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Pragma"] = "no-cache"
        return response


# Cloudflare forwards the API and the React build to the same local service.
frontend_dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"
if frontend_dist.joinpath("index.html").is_file():
    app.mount("/", FoundationStaticFiles(directory=str(frontend_dist), html=True), name="frontend")
