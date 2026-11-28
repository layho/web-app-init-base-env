"""Explicitly bound, non-production W01/W02/W05 HTTP entry.

No global engine, fixture ports, request-selected paths or signing keys.
The operator provides an already configured isolated engine and server
signer. This app is not mounted by app.main and cannot publish or deploy.
The private temporary root is an isolation boundary for cooperating users,
not protection from a malicious process with the same UID.
"""
from __future__ import annotations

import os
import stat
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.control_delivery.ports import BlockedAuth, BlockedDeploy, BlockedEvents, BlockedRemote, BlockedSchedule
from app.control_delivery.service import DeliveryService, _hash
from app.control_diagnostics.safe_io import open_root
from app.control_events.engine import Engine
from app.control_joint.receipts import verify_isolated_business_commit
from app.control_joint.root import temporary_root

_FIELDS = {"signed", "payload"}
_PAYLOAD = {"author_id", "feedback_id", "category", "body"}
_MAX_REQUEST = 64 * 1024


def create_isolated_feedback_app(root: Path, *, engine: Engine, event_signer) -> FastAPI:
    """Construct a separate ASGI app for an explicit isolated runtime."""
    checked = temporary_root(str(root))
    if not checked["ok"]:
        raise ValueError("private temporary control root required")
    root = checked["path"]
    if (not isinstance(engine, Engine) or not engine.isolated
            or engine.production_protocol_enabled or not callable(event_signer)
            or engine.root != root):
        raise ValueError("isolated engine must be bound to the control root")
    fd = open_root(root)
    try:
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("private temporary control root required")
        try:
            os.mkdir("delivery", mode=0o700, dir_fd=fd)
        except FileExistsError:
            pass
        child = os.open("delivery", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        try:
            info = os.fstat(child)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError("private delivery journal required")
        finally:
            os.close(child)
        service = DeliveryService(
            root / "delivery", auth=BlockedAuth(), events=BlockedEvents(),
            schedule=BlockedSchedule(), deploy=BlockedDeploy(), remote=BlockedRemote(),
            clock=lambda: int(time.time()), intent_engine=engine,
            intent_signer=event_signer, require_business_signature=True,
        )
    finally:
        os.close(fd)

    app = FastAPI(title="Isolated feedback runtime", docs_url=None, redoc_url=None, openapi_url=None)

    def response(status, code, **fields):
        return JSONResponse({"code": code, "production_effective": False, **fields},
                            status_code=status, headers={"Cache-Control": "no-store"})

    def submit(request):
        if not isinstance(request, dict) or set(request) != _FIELDS:
            return response(422, "SCHEMA_UNSUPPORTED")
        signed, payload = request["signed"], request["payload"]
        if (not isinstance(signed, dict) or not isinstance(payload, dict)
                or set(payload) != _PAYLOAD
                or any(not isinstance(v, str) for v in payload.values())):
            return response(422, "SCHEMA_UNSUPPORTED")
        if engine.production_protocol_enabled or not engine.isolated:
            return response(403, "NOT_AUTHORIZED")
        scope = {"repo": signed.get("repo_id"), "app_id": signed.get("app_id"),
                 "task_id": signed.get("task_id")}
        key, revision = signed.get("idempotency_key"), signed.get("expected_revision")
        try:
            current = open_root(root)
            try:
                info = os.fstat(current)
                if ((info.st_dev, info.st_ino) != identity or info.st_uid != os.getuid()
                        or stat.S_IMODE(info.st_mode) != 0o700):
                    return response(409, "CONTROL_ROOT_CHANGED")
            finally:
                os.close(current)
            result = service.submit_feedback(actor=signed, scope=scope, **payload,
                                             idempotency_key=key, expected_revision=revision)
            if not result.ok:
                return response(result.http, result.code, state=result.state)
            # Same deterministic coordinates as the committed W05 transaction.
            # The receipt is independently checked against W01 and local CAS,
            # not inferred from result.ok or a caller-supplied success flag.
            digest = _hash(payload)
            idem = _hash({"principal": payload["author_id"], "repo": scope["repo"],
                          "task_id": scope["task_id"], "operation": "feedback.submit", "key": key})
            event_id = service._event_id({"idem_key": idem, "payload_hash": digest,
                                         "object_id": payload["feedback_id"], "object_kind": "feedback"},
                                        "feedback.submitted")
            proof = verify_isolated_business_commit(
                root, events_root=engine.root, event_id=event_id, repo_id=scope["repo"],
                app_id=scope["app_id"], task_id=scope["task_id"],
                request_digest=digest, expected_revision=revision,
            )
            if (proof.get("status") != "verified_isolated"
                    or proof.get("business_signature_verified") is not True):
                return response(409, "SIDE_EFFECT_UNKNOWN", retry_allowed=False)
            return response(200, result.code, state=result.state,
                            feedback_id=payload["feedback_id"], event_id=event_id,
                            receipt_status="verified_isolated", replayed=result.replayed)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            # Do not echo filesystem paths, payloads, or signing material.
            return response(409, "SIDE_EFFECT_UNKNOWN", retry_allowed=False)

    @app.post("/isolated/w05/feedback")
    async def feedback(request: Request):
        import asyncio
        import json

        async def bounded_body():
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > _MAX_REQUEST:
                    return None
                body.extend(chunk)
            return body
        try:
            raw = await asyncio.wait_for(bounded_body(), timeout=30)
            if raw is None:
                return response(413, "REQUEST_TOO_LARGE")
            data = json.loads(raw)
        except asyncio.TimeoutError:
            return response(408, "REQUEST_TIMEOUT")
        except (ValueError, UnicodeError, RecursionError):
            return response(422, "SCHEMA_UNSUPPORTED")
        return await run_in_threadpool(submit, data)

    return app
