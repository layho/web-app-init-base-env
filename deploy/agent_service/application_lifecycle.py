"""Generation-bound lifecycle identity and status projection for applications."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import plistlib
import stat
import re
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from .store import ServiceError

SCHEMA = """
CREATE TABLE IF NOT EXISTS application_lifecycle (
    app_id TEXT NOT NULL, environment TEXT NOT NULL, registration_generation INTEGER NOT NULL,
    provider TEXT NOT NULL, forge_instance TEXT NOT NULL, repository TEXT NOT NULL,
    project TEXT NOT NULL, registration_request_id TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL, operation_id TEXT, last_operation_id TEXT,
    last_operation_state TEXT, source_states TEXT NOT NULL DEFAULT '{}',
    credential_request_id TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY (app_id, environment, registration_generation)
);
CREATE INDEX IF NOT EXISTS application_lifecycle_project
    ON application_lifecycle(project, environment, registration_generation);
CREATE UNIQUE INDEX IF NOT EXISTS application_lifecycle_single_project
    ON application_lifecycle(project, environment) WHERE state <> 'removed';
CREATE TABLE IF NOT EXISTS application_lifecycle_source_operations (
    operation_id TEXT PRIMARY KEY, app_id TEXT NOT NULL, environment TEXT NOT NULL,
    registration_generation INTEGER NOT NULL, payload_hash TEXT NOT NULL, response TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS application_lifecycle_operations (
    operation_id TEXT PRIMARY KEY, app_id TEXT NOT NULL, environment TEXT NOT NULL,
    registration_generation INTEGER NOT NULL, action TEXT NOT NULL
);
"""

ENVIRONMENTS = {"main", "preview"}
APP_ID = re.compile(r"[0-9a-f]{64}\Z")
UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")


def canonical_api_base(value):
    if not isinstance(value, str) or len(value) > 300:
        raise ServiceError(400, "identity_mismatch")
    try:
        parts = urlsplit(value)
        if (parts.scheme.lower() not in {"http", "https"} or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.query or parts.fragment):
            raise ValueError
        host = parts.hostname.encode("idna").decode("ascii").lower()
        if ":" in host:
            host = "[" + host + "]"
        port = parts.port
        if port is not None and not ((parts.scheme.lower() == "http" and port == 80)
                                     or (parts.scheme.lower() == "https" and port == 443)):
            host += ":" + str(port)
        path = re.sub(r"/{2,}", "/", parts.path or "").rstrip("/")
        if ".." in path.split("/") or "%" in path:
            raise ValueError
        return urlunsplit((parts.scheme.lower(), host, path, "", ""))
    except (UnicodeError, ValueError):
        raise ServiceError(400, "identity_mismatch") from None


def configured_forge(*, public_service, poll_unit=Path(
        "/Library/LaunchDaemons/com.layho.base-agent.preview-poll.plist")):
    settings = os.environ
    keys = ("APP_FORGE_PROVIDER", "APP_FORGE_BASE_URL")
    if public_service and not any(key in settings for key in keys):
        try:
            fd = os.open(poll_unit, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            pass
        except OSError:
            raise ServiceError(503, "forge_configuration_invalid") from None
        else:
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                    raise ServiceError(503, "forge_configuration_invalid")
                try:
                    settings = plistlib.load(stream).get("EnvironmentVariables", {})
                except (AttributeError, ValueError, plistlib.InvalidFileException):
                    raise ServiceError(503, "forge_configuration_invalid") from None
    if not isinstance(settings, (dict, type(os.environ))):
        raise ServiceError(503, "forge_configuration_invalid")
    provider, base = (settings.get(key) for key in keys)
    if provider is None and base is None:
        return "github", "https://api.github.com"
    if provider not in ("github", "gitea") or not isinstance(base, str):
        raise ServiceError(503, "forge_configuration_invalid")
    return provider, base


def identity_document(value, *, provider=None, api_base=None):
    if not isinstance(value, dict) or set(value) != {
            "app_id", "provider", "forge_instance", "repository", "environment"}:
        raise ServiceError(400, "identity_mismatch")
    repo = value.get("repository")
    env = value.get("environment")
    actual_provider = value.get("provider")
    if (not isinstance(repo, str) or len(repo) > 200 or not re.fullmatch(
            r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo)
            or any(part in (".", "..") for part in repo.split("/"))
            or env not in ENVIRONMENTS or actual_provider not in {"github", "gitea"}):
        raise ServiceError(400, "identity_mismatch")
    repo = repo.lower()
    instance = canonical_api_base(value.get("forge_instance"))
    if provider is not None and actual_provider != str(provider).strip().lower():
        raise ServiceError(409, "identity_mismatch")
    if api_base is not None and instance != canonical_api_base(api_base):
        raise ServiceError(409, "identity_mismatch")
    expected = hashlib.sha256(
        f"app-init-lifecycle-v1\n{actual_provider}\n{instance}\n{repo}".encode("utf-8")
    ).hexdigest()
    if value.get("app_id") != expected or APP_ID.fullmatch(str(value.get("app_id"))) is None:
        raise ServiceError(409, "identity_mismatch")
    return {"app_id": expected, "provider": actual_provider, "forge_instance": instance,
            "repository": repo, "environment": env}


def valid_uuid(value):
    if not isinstance(value, str) or UUID_TEXT.fullmatch(value) is None:
        raise ServiceError(400, "invalid_payload")
    try:
        if str(UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise ServiceError(400, "invalid_payload") from None
    return value


def require_legacy_mutation_allowed(db, project, environment):
    """Fail closed when a generation-bound registration must use lifecycle APIs."""
    if db.execute(
            "SELECT 1 FROM application_lifecycle WHERE project=? AND environment=? LIMIT 1",
            (project, environment)).fetchone():
        raise ServiceError(409, "generation_bound_lifecycle_required")


def now():
    return datetime.now(timezone.utc).isoformat()


def row_identity(row):
    return {"app_id": row["app_id"], "provider": row["provider"],
            "forge_instance": row["forge_instance"], "repository": row["repository"],
            "environment": row["environment"]}


def status_response(row, *, pending=0, leased=0, running=0, pending_events=0,
                    pending_candidates=0, candidate_side_effects=0, code="ok"):
    state = row["state"]
    return {
        "schema": 1, "identity": row_identity(row),
        "registration_generation": row["registration_generation"],
        "registration_request_id": row["registration_request_id"],
        "operation_id": row["operation_id"] or row["last_operation_id"], "state": state,
        "fence": {"source_ingestion": state != "active", "executor_claims": state != "active"},
        "agent": {"pending_executions": pending, "leased_executions": leased,
                  "running_executions": running, "pending_events": pending_events,
                  "pending_candidates": pending_candidates,
                  "candidate_side_effects": candidate_side_effects},
        "authorization": {"application_credential": (
            "not_issued" if not row["credential_request_id"]
            else "active" if state == "active" else "revoked" if state == "removed" else "fenced")},
        "updated_at": row["updated_at"], "code": code,
    }
