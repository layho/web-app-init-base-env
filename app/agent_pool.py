"""Authenticated HostOps bridge to the installed Agent Service."""

import os
from pathlib import Path
import re
import stat
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from . import auth
from .agent_service_client import RequestError, ServiceUnavailable, request as agent_request
from .db import get_db

router = APIRouter(prefix="/agent-pool")
ROUTES = {
    "resources": "resources",
    "application": "register",
    "source": "source",
    "authorization": "execution/grant",
}


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["resources", "application", "source", "authorization"]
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


def call(scope, endpoint, data=None):
    path, token = connection(scope)
    try:
        return agent_request(path, "/v1/" + endpoint, token=token, data=data)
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


@router.post("")
def update(change: Change, request: Request, response: Response, db: Session = Depends(get_db)):
    verify(request, response, db)
    call("controller", ROUTES[change.action], change.values)
    return call("controller", "pool")


@router.get("/project")
def project(request: Request, response: Response, db: Session = Depends(get_db)):
    verify(request, response, db)
    return {**call("application", "identity"), **call("application", "sources"),
            **call("application", "execution/activity"), **call("application", "delivery/status")}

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
