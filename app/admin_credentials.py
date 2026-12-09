"""Database-backed single-administrator credentials.

The database becomes the only source for the administrator login after a
one-time, read-only verified migration of the currently effective credential
(the historical environment/override resolution). Nothing here falls back to
the environment or the override file once the row exists: a database failure
is an explicit error, never a silent password change.
"""

from __future__ import annotations

import os
import re

from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .auth import check_password, hash_password
from .models import AdminSession, AdminUser, utcnow

PBKDF2 = re.compile(r"\Apbkdf2_sha256\$\d{6}\$[0-9a-f]{16,128}\$[0-9a-f]{16,256}\Z")
SLOT = 1
MIN_PASSWORD = 12
MAX_PASSWORD = 256


def db_auth_enabled() -> bool:
    """Return whether database-only administrator authentication is active.

    The switch defaults to off until the one-time credential migration is
    authorized and verified; while off, the legacy file/environment path keeps
    working unchanged."""
    return os.getenv("APP_ADMIN_DB_AUTH", "").strip() == "1"


class CredentialError(RuntimeError):
    """Explicit credential failure; the caller must fail closed."""


def effective_credentials():
    """Read-only resolution of the currently effective login credential.

    Mirrors the existing login resolution (override file first, then the
    environment) without writing anything and without revealing the hash."""
    from . import admin_settings

    username = os.getenv("APP_ADMIN_USERNAME", "admin").strip()
    if not username or len(username) > 128:
        raise CredentialError("effective administrator username is invalid")
    encoded = ""
    try:
        encoded = admin_settings.effective_password_hash() or ""
    except Exception:  # the override file is optional; a broken file is a blocker
        raise CredentialError("override credential file is unreadable") from None
    if not encoded:
        encoded = os.getenv("APP_ADMIN_PASSWORD_HASH", "").strip()
    if not encoded:
        raise CredentialError("no effective administrator password hash is configured")
    if not PBKDF2.fullmatch(encoded):
        raise CredentialError("effective password hash has an unexpected format")
    return {"username": username, "password_hash": encoded}


def diagnose(db: Session) -> dict:
    """Read-only state; never migrates and never reveals secrets."""
    try:
        rows = db.execute(select(AdminUser).order_by(AdminUser.id)).scalars().all()
    except SQLAlchemyError:
        return {"state": "table_unavailable", "blocked": True,
                "reason": "admin_users table is unavailable; apply the migration first"}
    if not rows:
        return {"state": "empty", "blocked": False, "row_count": 0}
    if len(rows) > 1:
        return {"state": "multiple_rows", "blocked": True, "row_count": len(rows)}
    row = rows[0]
    try:
        effective = effective_credentials()
    except CredentialError as error:
        return {"state": "migrated", "blocked": False, "row_count": 1,
                "username": row.username, "source": "database",
                "legacy": str(error)}
    same_user = row.username == effective["username"]
    same_hash = row.password_hash == effective["password_hash"]
    if same_user and same_hash:
        state = "in_sync"
    elif row.updated_at and row.created_at and row.updated_at > row.created_at:
        # A password change performed through the authenticated account route
        # intentionally rotates the database hash while the bootstrap env/file
        # credential stays untouched. The database is authoritative from then on.
        state = "rotated"
    else:
        state = "diverged"
    return {"state": state, "blocked": False, "row_count": 1, "username": row.username,
            "legacy_username": effective["username"],
            "source": "database" if state in {"in_sync", "rotated"} else "needs_review"}


def migrate(db: Session) -> dict:
    """One-time idempotent migration of the effective credential into the DB.

    - an existing row is never overwritten (database is authoritative);
    - the migration is transactional: a failure leaves no partial row;
    - the caller must have verified diagnose() is not blocked."""
    state = diagnose(db)
    if state["blocked"]:
        raise CredentialError(state.get("reason") or "credential state is blocked")
    if state["state"] == "migrated":
        return {"migrated": False, "reason": "database already authoritative"}
    if state["state"] in {"in_sync", "rotated"}:
        return {"migrated": False, "reason": "database is authoritative"}
    if state["state"] == "diverged":
        raise CredentialError("database credential diverges from the configured one; review required")
    effective = effective_credentials()
    try:
        with db.begin_nested():
            now = utcnow()
            db.add(AdminUser(id=1, slot=SLOT, username=effective["username"],
                             password_hash=effective["password_hash"],
                             created_at=now, updated_at=now))
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise CredentialError("administrator credential migration failed") from None
    return {"migrated": True, "username": effective["username"]}


def verify(db: Session) -> dict:
    row = db.execute(select(AdminUser)).scalars().first()
    if row is None:
        raise CredentialError("administrator credential is missing")
    rows = db.execute(select(AdminUser)).scalars().all()
    if len(rows) != 1:
        raise CredentialError("administrator table must hold exactly one row")
    if not PBKDF2.fullmatch(row.password_hash or "") or not row.username:
        raise CredentialError("administrator row is invalid")
    return {"ok": True, "username": row.username, "slot": row.slot}


def authenticate(db: Session, username: str, password: str) -> bool:
    """Database-only login check. A database failure is an explicit error."""
    try:
        row = db.execute(select(AdminUser)).scalars().first()
    except SQLAlchemyError:
        raise CredentialError("administrator credential store is unavailable") from None
    if row is None:
        raise CredentialError("administrator credential is missing")
    if not isinstance(username, str) or not isinstance(password, str):
        return False
    import hmac
    user_ok = hmac.compare_digest(username.encode(), row.username.encode())
    password_ok = check_password(password, row.password_hash)
    return bool(user_ok and password_ok)


def change_password(db: Session, current_password: str, new_password: str,
                    *, revoke_sessions: bool = False) -> dict:
    """Verify the current password and rotate the hash in one transaction."""
    if not isinstance(new_password, str) or not MIN_PASSWORD <= len(new_password) <= MAX_PASSWORD:
        raise CredentialError("new password length is invalid")
    row = db.execute(select(AdminUser)).scalars().first()
    if row is None:
        raise CredentialError("administrator credential is missing")
    if not check_password(current_password, row.password_hash):
        raise CredentialError("current password does not match")
    encoded = hash_password(new_password)
    try:
        with db.begin_nested():
            row.password_hash = encoded
            row.updated_at = utcnow()
            if revoke_sessions:
                db.execute(delete(AdminSession), execution_options={"synchronize_session": False})
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise CredentialError("password rotation failed") from None
    return {"rotated": True, "username": row.username, "sessions_revoked": revoke_sessions}
