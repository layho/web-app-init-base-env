"""Authenticated HostOps bridge to the installed Agent Service."""

import os
from pathlib import Path
import re
import stat
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from . import auth, host_service_console
from .agent_service_client import RequestError, ServiceUnavailable, request as agent_request
from .db import get_db

router = APIRouter(prefix="/agent-pool")
ROUTES = {
    "resources": "resources",
    "application": "register",
    "source": "source",
    "source_control": "source/control",
    "application_control": "application/control",
    "lifecycle_authorization": "application/lifecycle/grant",
    "authorization": "execution/grant",
    "github_budget": "github/budget/bind",
    "scheduling": "scheduling",
}


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["resources", "application", "source", "source_control", "application_control", "authorization", "lifecycle_authorization", "github_budget", "scheduling"]
    values: dict


def connection(scope):
    path = os.getenv("BASE_AGENT_SOCKET", "")
    name = "BASE_AGENT_CONTROLLER_TOKEN_FILE" if scope == "controller" else "BASE_AGENT_APP_TOKEN_FILE"
    secret = os.getenv(name, "")
    if not Path(path).is_absolute() or not Path(secret).is_absolute():
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    try:
        fd = os.open(secret, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="ascii") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_size > 80):
                raise ValueError("invalid credential file")
            token = stream.read(81).strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", token):
            raise ValueError("invalid credential")
    except (OSError, ValueError):
        raise HTTPException(503, "Agent 服务凭据不可用") from None
    return path, token


def configured_host_identity():
    host = os.getenv("HOSTOPS_HOST_ID", "")
    secret = os.getenv("HOSTOPS_AGENT_TOKEN", "")
    if (os.getenv("HOSTOPS_ENABLED") == "true"
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}", host)
            and re.fullmatch(r"[A-Za-z0-9_-]{32,256}", secret)):
        return host, secret
    return None


def scope_available(scope):
    try:
        path, token = connection(scope)
        agent_request(path, "/v1/pool" if scope == "controller" else "/v1/identity", token=token)
    except (HTTPException, RequestError):
        return False
    except ServiceUnavailable as error:
        # The locally provisioned grant remains usable for diagnostics while
        # the service is offline. Permission errors and invalid replies fail closed.
        if not isinstance(error.__cause__, (FileNotFoundError, ConnectionRefusedError, TimeoutError)):
            return False
        if scope == "application":
            return True
        return configured_host_identity() is not None
    return True


def require_controller(request, db):
    actor = auth.authorize_session(request, db)
    if not scope_available("controller"):
        raise HTTPException(403, "当前实例没有宿主管理权限")
    return actor


def host_diagnostics_available():
    return host_service_console.enabled() and configured_host_identity() is not None


@router.get("/capabilities")
def capabilities(request: Request, response: Response, db: Session = Depends(get_db)):
    verify(request, response, db)
    from . import api_query_snapshot
    snapshot = api_query_snapshot.read_current()
    if snapshot is None:
        return {"host_management": False, "application_agent": False,
                "host_diagnostics": False, "available": False, "stale": True,
                "snapshot_state": "initializing"}
    stored = snapshot.get("capabilities")
    if not isinstance(stored, dict):
        stored = {"host_management": False, "application_agent": False,
                  "host_diagnostics": False, "available": False, "stale": True,
                  "sanitized_error": "CapabilitiesProjectionMissing"}
    result = dict(stored)
    status = api_query_snapshot.module_status(snapshot, "capabilities")
    result.update(snapshot_state="ready", generation=snapshot.get("generation"), sync_status=status)
    if status.get("stale", True):
        result.update(available=False, stale=True, sanitized_error="BackgroundSyncFailed")
    return result


@router.get("/github-budget")
def github_budget(request: Request, response: Response, db: Session = Depends(get_db)):
    verify(request, response, db)
    controller = scope_available("controller")
    application = scope_available("application")
    if not controller and not application:
        raise HTTPException(503, "当前实例未配置 Agent 服务权限")
    snapshot = call("controller", "github/budget/host") if controller else call("application", "github/budget/status")
    if os.getenv("BASE_GITHUB_BUDGET_ENABLED") != "true":
        return {**snapshot, "runtime": "disabled"}
    if not application:
        return {**snapshot, "runtime": "unavailable"}
    try:
        local = call("application", "github/budget/status") if controller else snapshot
    except HTTPException:
        return {**snapshot, "runtime": "unavailable"}
    bound = {window["consumer"] for window in local["windows"]}
    missing = sorted({"core", "feedback"} - bound)
    return {**snapshot, "runtime": "unbound" if missing else "enabled", "missing": missing}


def call(scope, endpoint, data=None, *, allow_list=False, method=None):
    path, token = connection(scope)
    try:
        return agent_request(path, "/v1/" + endpoint, token=token, data=data, allow_list=allow_list,
                             method=method)
    except RequestError as error:
        if error.status in (400, 404, 409, 413):
            raise HTTPException(error.status, str(error)) from None
        raise HTTPException(503, "Agent 服务拒绝了当前实例的授权") from None
    except ServiceUnavailable:
        raise HTTPException(503, "Agent 服务暂时不可用") from None


def verify(request, response, db):
    auth.authorize_session(request, db)
    response.headers["Cache-Control"] = "no-store"


@router.get("")
def pool(request: Request, response: Response, db: Session = Depends(get_db)):
    verify(request, response, db)
    return call("controller", "pool")


@router.get("/lifecycle-summary")
def lifecycle_summary(project: str, environment: str, registration_generation: int,
                      request: Request, response: Response, db: Session = Depends(get_db)):
    verify(request, response, db)
    return call("controller", "application/lifecycle/summary", {
        "project": project,
        "environment": environment,
        "registration_generation": registration_generation,
    })


@router.post("")
def update(change: Change, request: Request, response: Response, db: Session = Depends(get_db)):
    verify(request, response, db)
    call("controller", ROUTES[change.action], change.values)
    return call("controller", "pool")


@router.get("/project")
def project(request: Request, response: Response, db: Session = Depends(get_db)):
    verify(request, response, db)
    return {**call("application", "identity"), **call("application", "sources"),
            **call("application", "execution/activity"), **call("application", "delivery/status"),
            "grants": call("application", "grants")["grants"]}

class ProjectAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["accept", "run", "instruction", "control"]
    values: dict = Field(max_length=3)


@router.post("/project")
def project_action(change: ProjectAction, request: Request, response: Response, db: Session = Depends(get_db)):
    verify(request, response, db)
    routes = {"accept": "delivery/accept", "run": "execution/prioritize",
              "instruction": "execution/instruction", "control": "execution/control"}
    return call("application", routes[change.action], change.values)
