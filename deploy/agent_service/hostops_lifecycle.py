"""Scope HostOps requests inside the existing dedicated Agent Service process.

The deployment owner provides a separate, expiring delegation. An app token,
executor token, Web session, or legacy controller token is not a delegation.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import fcntl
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

from . import application_lifecycle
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
UNSCOPED_READ_OPERATIONS = {"service.status", "request.status"}
READ_OPERATIONS = UNSCOPED_READ_OPERATIONS | {
    "service.plan", "service.uninstall.plan", "resource.cleanup.plan", "generation.plan"}
GRANT_FIELDS = {"fingerprint", "repository", "environment", "generation", "revision",
                "expires_at", "permissions"}
REGISTRATION_OPERATIONS = {
    "agent.status": "request_id", "agent.register": "request_id", "agent.credential": "credential_request_id",
    "agent.source": "source_operation_id", "agent.quiesce": "quiesce_id",
    "agent.drain": "drain_id", "agent.unregister": "unregister_id", "agent.restore": "restore_id",
}
OPERATIONS = {"service.status", "service.start", "service.stop", "service.restart",
              "service.install", "service.uninstall", "resource.cleanup", "automation.prepare", "generation.advance"
              } | READ_OPERATIONS | REGISTRATION_OPERATIONS.keys()
RESOURCE_IDS = {"web", "db", "updater", "feedback", "agent-poll", "agent-project",
                "agent-coordinator", "coordinator-runtime", "registration",
                "agent-app-token", "agent-forge-token", "agent-git-helper", "agent-workspace", "coordinator-data",
                "agent-poll-out", "agent-poll-err", "agent-project-out", "agent-project-err", "automation-inventory",
                "generation"}


def _strict_object(fields):
    result = {}
    for key, value in fields:
        if key in result:
            raise ValueError("duplicate policy field")
        result[key] = value
    return result


def _read_grants():
    try:
        # The macOS service has a named search ACE on this directory and a
        # separate read ACE on the fixed grant file. It cannot list siblings.
        root = os.open(POLICY.parent, getattr(os, "O_SEARCH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW)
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
        if (type(grant) is not dict or not GRANT_FIELDS <= grant.keys() <= GRANT_FIELDS | {"registration", "renew_until"}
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
    if "renew_until" in grant and (type(grant["renew_until"]) is not int
            or grant["expires_at"] > grant["renew_until"]):
        raise ServiceError(503, "hostops_delegation_unavailable")
    if grant["expires_at"] <= now:
        raise ServiceError(403, "hostops_delegation_expired")
    return grant


def _bound_request(token, payload, *, load_grants=_read_grants, now=None):
    """Derive the target and authorization revision from host-owned delegation."""
    if type(payload) is not dict or set(payload) not in (REQUEST_FIELDS, REQUEST_FIELDS | {"target"}):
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
    target = payload.get("target")
    expected = {field: grant[field] for field in ("repository", "environment", "generation")}
    if operation in REGISTRATION_OPERATIONS:
        binding = grant.get("registration")
        if type(binding) is not dict:
            raise ServiceError(403, "hostops_registration_not_approved")
        expected.update({field: binding.get(field) for field in ("provider", "forge_instance")})
    if ("target" in payload and (type(target) is not dict or type(target.get("generation")) is not int
                                 or target != expected)):
        raise ServiceError(403, "hostops_target_mismatch")
    if target is None and operation not in UNSCOPED_READ_OPERATIONS:
        raise ServiceError(400, "hostops_target_required")
    request = {**{field: payload[field] for field in REQUEST_FIELDS},
               "schema": 2, "app_id": hashlib.sha256(grant["repository"].encode("ascii")).hexdigest(),
               "environment": grant["environment"], "generation": grant["generation"],
               "policy_revision": grant["revision"]}
    return request, grant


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


def forward(token, body, *, check_business, load_grants=_read_grants, transport=_forward_local,
            fence=None):
    """Entry for the dedicated local controller after checking business state.

    The route must supply a trusted business-state checker. A lost socket
    response is indeterminate and is never treated as an invitation to repeat
    the operation with a different request ID.
    """
    if type(body) is not dict or not isinstance(body.get("operation"), str):
        raise ServiceError(400, "hostops_request_invalid")
    policy_lock = nullcontext() if body["operation"] in READ_OPERATIONS else (fence or _policy_fence)()
    with _lifecycle_slot(), policy_lock:
        body = dict(body)
        has_credentials = "credentials" in body
        credentials = body.pop("credentials", None)
        request, grant = _bound_request(token, body, load_grants=load_grants)
        if request["operation"] in REGISTRATION_OPERATIONS:
            raise ServiceError(400, "hostops_request_invalid")
        if request["operation"] == "automation.prepare":
            if (request["resource_id"] != "automation-inventory" or request["environment"] != "preview"
                    or type(credentials) is not dict or set(credentials) != {"application", "forge"}
                    or not isinstance(credentials["application"], str) or not TOKEN.fullmatch(credentials["application"])
                    or not isinstance(credentials["forge"], str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{20,300}", credentials["forge"])
                    or len({token, credentials["application"], credentials["forge"]}) != 3):
                raise ServiceError(400, "hostops_request_invalid")
            request["credentials"] = credentials
        elif has_credentials:
            raise ServiceError(400, "hostops_request_invalid")
        if check_business(grant["repository"], request) is not True:
            raise ServiceError(409, "hostops_business_generation_unverified")
        if grant["expires_at"] <= int(time.time()):
            raise ServiceError(403, "hostops_delegation_expired")
        return transport(request)


def match_registered_application(db, repository, request):
    """Require the current Agent registration or the generation being prepared."""
    instances = db.execute(
        """SELECT DISTINCT provider, forge_instance FROM application_lifecycle
           WHERE repository=? AND environment=? LIMIT 2""",
        (repository, request["environment"]),
    ).fetchall()
    if len(instances) > 1:
        return False
    latest = db.execute(
        """SELECT registration_generation, state FROM application_lifecycle
           WHERE repository=? AND environment=?
           ORDER BY registration_generation DESC LIMIT 1""",
        (repository, request["environment"]),
    ).fetchone()
    if request["operation"] in {"resource.cleanup", "resource.cleanup.plan"}:
        return (request["environment"] == "preview" and latest is not None
                and latest["registration_generation"] == request["generation"] and latest["state"] == "removed")
    preparing = request["operation"] in {
        "service.plan", "service.install", "service.uninstall.plan", "service.uninstall", "request.status",
        "generation.advance", "generation.plan"}
    if latest is None:
        if request["environment"] == "main" and request["operation"] in {"generation.advance", "generation.plan"}:
            return True
        # Main's automation registration belongs to the scheduler. app-init
        # checks that lifecycle before uninstall; this bridge can only send
        # fixed job operations that the independent host registry authorizes.
        if request["environment"] == "main" and request.get("resource_id") in {"web", "db", "updater", "feedback"}:
            return request["operation"] in OPERATIONS - REGISTRATION_OPERATIONS.keys() - {
                "resource.cleanup", "resource.cleanup.plan"}
        return preparing and request["generation"] == 1
    if (preparing and request["operation"] != "generation.advance" and latest["state"] == "removed"
            and latest["registration_generation"] + 1 == request["generation"]):
        return True
    conditions = {
        "generation.advance": {"removed"}, "generation.plan": {"active", "removed"},
        "service.uninstall": {"drained", "removed"},
        "service.uninstall.plan": {"active", "quiescing", "draining", "drained",
                                   "unregistering", "unregister_failed", "removed"},
        "service.stop": {"active", "drained"}, "request.status": {"active", "drained", "removed"},
    }.get(request["operation"], {"active"})
    return (latest["registration_generation"] == request["generation"] and latest["state"] in conditions)


@contextmanager
def _lifecycle_slot():
    """Serialize the bridge's privileged service and business-state operations."""
    if not _SLOT.acquire(blocking=False):
        raise ServiceError(503, "hostops_busy")
    try:
        yield
    finally:
        _SLOT.release()


@contextmanager
def _policy_fence():
    """Hold the host policy's shared lock while dispatching a scoped write."""
    try:
        parent = ENDPOINT.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o077:
            raise ValueError("untrusted policy lock directory")
        fd = os.open(ENDPOINT.with_name("policy.lock"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as lock:
            item = os.fstat(lock.fileno())
            if not stat.S_ISREG(item.st_mode) or item.st_uid != 0 or item.st_mode & 0o077 or item.st_nlink != 1:
                raise ValueError("untrusted policy lock")
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            yield
    except BlockingIOError:
        raise ServiceError(503, "hostops_busy") from None
    except (OSError, ValueError):
        raise ServiceError(503, "hostops_policy_fence_unavailable") from None


def register_application(store, token, body, *, load_grants=_read_grants,
                         fence=_policy_fence, transport=_forward_local):
    """Prepare the business generation through its existing registration transaction."""
    if type(body) is not dict:
        raise ServiceError(400, "hostops_request_invalid")
    with _lifecycle_slot(), fence():
        return _register_application(store, token, body, load_grants, transport)


def _register_application(store, token, body, load_grants, transport):
    body = dict(body)
    application_token = body.pop("application_token", None)
    plan = body.pop("plan", False)
    wire, grant = _bound_request(token, body, load_grants=load_grants)
    registration = grant.get("registration")
    operation = wire["operation"]
    field = REGISTRATION_OPERATIONS.get(operation)
    if (type(plan) is not bool or not field or wire["resource_id"] != "registration" or type(registration) is not dict
            or wire["request_id"] != registration.get(field)
            or registration.get("provider") not in ("github", "gitea")
            or (operation == "agent.credential" and (
                not isinstance(application_token, str) or not TOKEN.fullmatch(application_token)))
            or (operation != "agent.credential" and application_token is not None)
            or (operation == "agent.source" and grant["environment"] != "preview")):
        raise ServiceError(403, "hostops_registration_not_approved")
    repository = grant["repository"]
    provider = registration["provider"]
    instance = application_lifecycle.canonical_api_base(registration.get("forge_instance"))
    app_id = hashlib.sha256(f"app-init-lifecycle-v1\n{provider}\n{instance}\n{repository}".encode()).hexdigest()
    identity = {"app_id": app_id, "repository": repository, "provider": provider,
                "forge_instance": instance, "environment": grant["environment"]}
    project = re.sub(r"[^a-z0-9-]+", "-", repository.rsplit("/", 1)[-1]).strip("-")[:40].strip("-") or "app"
    authorization = transport(wire)
    if not authorization["accepted"]:
        if authorization.get("code") in {"POLICY_STALE", "GENERATION_STALE", "RESOURCE_MISMATCH"}:
            raise ServiceError(409, "hostops_business_generation_unverified")
        if authorization.get("code") in {"UNAVAILABLE", "BUSY", "OPERATION_UNAVAILABLE"}:
            raise ServiceError(503, "hostops_registration_unavailable")
        raise ServiceError(403, "hostops_registration_not_approved")
    if plan:
        return {"schema": 2, "accepted": True, "code": "OK", "request_id": wire["request_id"],
                "correlation_id": wire["correlation_id"]}
    with store.transaction() as db:
        if grant["expires_at"] <= int(time.time()):
            raise ServiceError(403, "hostops_delegation_expired")
        if operation == "agent.status":
            result = store.lifecycle_status(db, {"identity": identity, "registration_request_id": wire["request_id"]})
        elif operation == "agent.register":
            result = store.lifecycle_register(db, identity, project, wire["request_id"])
            if result.get("state") != "active":
                raise ServiceError(409, "hostops_business_generation_unverified")
        elif operation == "agent.credential":
            result = store.lifecycle_credential(
                db, identity, grant["generation"], project, wire["request_id"], application_token)
        elif operation == "agent.source":
            result = store.lifecycle_source(
                db, identity, grant["generation"], wire["request_id"],
                "preview-demand", provider, repository, "preview-demand")
        else:
            perform = {"agent.quiesce": store.lifecycle_quiesce, "agent.drain": store.lifecycle_drain,
                       "agent.unregister": store.lifecycle_unregister, "agent.restore": store.lifecycle_restore}[operation]
            result = perform(db, identity, grant["generation"], wire["request_id"])
        if result.get("registration_generation") != grant["generation"]:
            raise ServiceError(409, "hostops_business_generation_unverified")
        return {"schema": 2, "accepted": True, "code": "OK", "request_id": wire["request_id"],
                "correlation_id": wire["correlation_id"], "registration": result}
