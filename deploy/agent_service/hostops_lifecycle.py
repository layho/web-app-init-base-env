"""Scope HostOps requests inside the existing dedicated Agent Service process.

The deployment owner provides a separate, expiring delegation. An app token,
executor token, Web session, or legacy controller token is not a delegation.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
from threading import BoundedSemaphore
import time

from .store import ServiceError


POLICY = Path("/private/var/db/base-agent/config/hostops-lifecycle.json")
ENDPOINT = Path("/private/var/db/base-maintenance-ipc/lifecycle.sock")
ROUTE = "/v1/hostops/application-lifecycle"
MAX_BODY = 3072
_SLOT = BoundedSemaphore(1)
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
REQUEST_FIELDS = {"request_id", "correlation_id", "operation", "resource_id"}
GRANT_FIELDS = {"fingerprint", "repository", "environment", "generation", "revision",
                "expires_at", "permissions"}
OPERATIONS = {"service.status", "service.start", "service.stop", "service.restart",
              "service.install", "service.uninstall", "request.status", "resource.cleanup"}
RESOURCE_IDS = {"web", "db", "updater", "feedback", "coordinator-runtime"}


def _strict_object(fields):
    result = {}
    for key, value in fields:
        if key in result:
            raise ValueError("duplicate policy field")
        result[key] = value
    return result


def _read_grants():
    try:
        root = os.open(POLICY.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            parent = os.fstat(root)
            if parent.st_uid != 0 or parent.st_mode & 0o022:
                raise ValueError("untrusted delegation directory")
            fd = os.open(POLICY.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
            with os.fdopen(fd, "rb") as stream:
                item = os.fstat(stream.fileno())
                if (not stat.S_ISREG(item.st_mode) or item.st_uid != 0 or item.st_mode & 0o037
                        or item.st_nlink != 1 or item.st_size > 65536):
                    raise ValueError("untrusted delegation file")
                raw = stream.read(65537)
        finally:
            os.close(root)
        if len(raw) > 65536:
            raise ValueError("delegation file too large")
        grants = json.loads(raw, object_pairs_hook=_strict_object)
        if not isinstance(grants, list) or len(grants) > 100:
            raise ValueError("invalid delegation inventory")
        return grants
    except (OSError, ValueError, RecursionError):
        raise ServiceError(503, "hostops_delegation_unavailable") from None


def _verified_grant(grants, token, now):
    fingerprint = hashlib.sha256(token.encode("ascii")).hexdigest()
    matches = []
    for grant in grants:
        if (type(grant) is not dict or set(grant) != GRANT_FIELDS
                or not isinstance(grant["fingerprint"], str) or not SHA.fullmatch(grant["fingerprint"])):
            raise ServiceError(503, "hostops_delegation_unavailable")
        if hmac.compare_digest(fingerprint, grant["fingerprint"]):
            matches.append(grant)
    if len(matches) != 1:
        raise ServiceError(403, "hostops_delegation_required")
    grant = matches[0]
    permissions = grant["permissions"]
    if (not isinstance(grant["repository"], str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", grant["repository"])
            or grant["repository"] == "layho/web-app-init-base-env"
            or grant["environment"] not in ("main", "preview")
            or any(type(grant[key]) is not int or grant[key] <= 0
                   for key in ("generation", "revision", "expires_at"))
            or type(permissions) is not dict or not set(permissions) <= OPERATIONS
            or any(type(roles) is not list
                   or any(not isinstance(role, str) or role not in RESOURCE_IDS for role in roles)
                   for roles in permissions.values())):
        raise ServiceError(503, "hostops_delegation_unavailable")
    if grant["expires_at"] <= now:
        raise ServiceError(403, "hostops_delegation_expired")
    return grant


def _bound_request(token, payload, *, load_grants=_read_grants, now=None):
    """Derive the target and authorization revision from host-owned delegation."""
    if type(payload) is not dict or set(payload) != REQUEST_FIELDS:
        raise ServiceError(400, "hostops_request_invalid")
    for key in ("request_id", "correlation_id"):
        if not isinstance(payload[key], str) or not UUID.fullmatch(payload[key]):
            raise ServiceError(400, "hostops_request_invalid")
    operation, resource = payload["operation"], payload["resource_id"]
    if (not isinstance(operation, str) or not isinstance(resource, str)
            or operation not in OPERATIONS or resource not in RESOURCE_IDS):
        raise ServiceError(400, "hostops_request_invalid")
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ServiceError(403, "hostops_delegation_required")
    grant = _verified_grant(load_grants(), token, int(time.time()) if now is None else now)
    if resource not in grant["permissions"].get(operation, ()):
        raise ServiceError(403, "hostops_action_out_of_scope")
    request = {**payload, "schema": 2, "app_id": hashlib.sha256(grant["repository"].encode("ascii")).hexdigest(),
               "environment": grant["environment"], "generation": grant["generation"],
               "policy_revision": grant["revision"]}
    return request, grant["repository"]


def build_request(token, payload, *, load_grants=_read_grants, now=None):
    request, _repository = _bound_request(token, payload, load_grants=load_grants, now=now)
    return request


def _forward_local(request):
    sent = False
    try:
        parent = ENDPOINT.parent.lstat()
        endpoint = ENDPOINT.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o077
                or not stat.S_ISSOCK(endpoint.st_mode) or endpoint.st_uid != 0
                or endpoint.st_mode & 0o077):
            raise ServiceError(503, "hostops_endpoint_untrusted")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(30)
            connection.connect(str(ENDPOINT))
            peer = connection.getsockopt(0, socket.LOCAL_PEERCRED, 76)
            if len(peer) < 8 or struct.unpack_from("=I", peer, 4)[0] != 0:
                raise ServiceError(503, "hostops_endpoint_untrusted")
            wire = json.dumps(request, sort_keys=True, separators=(",", ":")).encode("ascii")
            sent = True
            connection.sendall(wire + b"\n")
            with connection.makefile("rb") as stream:
                frame = stream.readline(4098)
        if not frame.endswith(b"\n") or len(frame) > 4097:
            raise ValueError("incomplete receipt")
        result = json.loads(frame, object_pairs_hook=_strict_object)
        if (type(result) is not dict or result.get("schema") != 2
                or type(result.get("accepted")) is not bool or not isinstance(result.get("code"), str)
                or (result["accepted"] and any(
                    result.get(key) != request[key] for key in ("request_id", "correlation_id")))):
            raise ValueError("invalid lifecycle receipt")
        return result
    except ServiceError:
        raise
    except (OSError, ValueError, RecursionError, AttributeError):
        code = "hostops_unknown_outcome" if sent else "hostops_unavailable"
        raise ServiceError(503, code) from None


def forward(token, body, *, check_business, load_grants=_read_grants, transport=_forward_local):
    """Entry for the dedicated local controller after checking business state.

    The route must supply a trusted business-state checker. A lost socket
    response is indeterminate and is never treated as an invitation to repeat
    the operation with a different request ID.
    """
    request, repository = _bound_request(token, body, load_grants=load_grants)
    if check_business(repository, request) is not True:
        raise ServiceError(409, "hostops_business_generation_unverified")
    if not _SLOT.acquire(blocking=False):
        raise ServiceError(503, "hostops_busy")
    try:
        return transport(request)
    finally:
        _SLOT.release()


def match_registered_application(db, repository, request):
    """Require one current Agent Service lifecycle row for the delegated repository."""
    instances = db.execute(
        """SELECT DISTINCT provider, forge_instance FROM application_lifecycle
           WHERE repository=? AND environment=? LIMIT 2""",
        (repository, request["environment"]),
    ).fetchall()
    if len(instances) != 1:
        return False
    latest = db.execute(
        """SELECT registration_generation, state FROM application_lifecycle
           WHERE repository=? AND environment=?
           ORDER BY registration_generation DESC LIMIT 1""",
        (repository, request["environment"]),
    ).fetchone()
    if latest is None:
        return False
    conditions = {"removed"} if request["operation"] == "resource.cleanup" else {"active"}
    return (latest["registration_generation"] == request["generation"]
            and latest["state"] in conditions)
