"""Session authentication: PBKDF2 password, opaque database sessions, CSRF and origin checks."""
import hashlib
import hmac
import os
import secrets
import time
from datetime import timedelta
from threading import Lock
from fastapi import HTTPException, Request, Response
from sqlalchemy import select, delete
from sqlalchemy.orm import Session
from .models import AdminSession, utcnow
from . import admin_settings

COOKIE_NAME = "webapp_session"
TTL_HOURS = 12
SESSION_CLEANUP_BATCH = 100
_login_attempts = {}
_login_lock = Lock()
LOGIN_WINDOW_SECONDS = 900
LOGIN_CLIENT_LIMIT = 10
LOGIN_GLOBAL_LIMIT = 100

def hash_password(password: str) -> str:
    if len(password) < 12:
        raise ValueError("password must have at least 12 characters")
    salt = secrets.token_bytes(16)
    rounds = 310_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    return f"pbkdf2_sha256${rounds}${salt.hex()}${digest.hex()}"

def check_password(password: str, encoded: str) -> bool:
    try:
        scheme, rounds, salt, expected = encoded.split("$")
        if scheme != "pbkdf2_sha256" or not (310_000 <= int(rounds) <= 1_000_000):
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(actual, bytes.fromhex(expected))
    except (ValueError, TypeError):
        return False

def token_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()

def session_csrf(raw_session: str) -> str:
    """Derive a stable token from the secret cookie using a purpose-specific label."""
    return hmac.new(raw_session.encode(), b"webapp/csrf/v1", hashlib.sha256).hexdigest()


def loopback_origin(request: Request) -> str | None:
    """Recognize direct HTTP on this ASGI listener, never a remote/proxied host."""
    server = request.scope.get("server")
    if (request.scope.get("scheme") != "http" or not request.client
            or request.client.host != "127.0.0.1" or not server):
        return None
    port = server[1]
    if not isinstance(port, int) or not 1 <= port <= 65535:
        return None
    if any(name in request.headers for name in (
        "forwarded", "x-forwarded-for", "x-forwarded-host",
        "x-forwarded-proto", "x-forwarded-port", "cf-connecting-ip",
        "cf-ray", "x-real-ip",
    )):
        return None
    authority = "127.0.0.1" if port == 80 else f"127.0.0.1:{port}"
    if request.headers.getlist("host") != [authority]:
        return None
    return f"http://{authority}"


def session_cookie_name(request: Request) -> str:
    # Cookies are not scoped by TCP port. Separate local instances' cookie
    # names so logging into a second instance does not replace the first.
    if loopback_origin(request):
        return f"{COOKIE_NAME}_local_{request.scope['server'][1]}"
    return COOKIE_NAME


def session_cookie_secure(request: Request) -> bool:
    return not loopback_origin(request) and os.getenv("APP_COOKIE_SECURE", "true").lower() == "true"


def require_origin(request: Request):
    origin = request.headers.get("origin")
    local = loopback_origin(request)
    if local:
        if origin != local:
            raise HTTPException(403, "Origin not permitted")
        return
    configured = os.getenv("APP_PUBLIC_ORIGIN", "").rstrip("/")
    if origin:
        allowed = {configured} if configured else set()
        if os.getenv("APP_ALLOW_LOCAL_DEV") == "true":
            allowed.update({"http://127.0.0.1:5178", "http://localhost:5178", "http://127.0.0.1:18080", "http://localhost:18080"})
        if origin not in allowed:
            raise HTTPException(403, "Origin not permitted")

def login(request: Request, response: Response, db: Session, username: str, password: str):
    require_origin(request)
    expected_user = os.getenv("APP_ADMIN_USERNAME", "admin")
    from . import admin_credentials
    database_auth = admin_credentials.db_auth_enabled()
    encoded = ""
    if not database_auth:
        encoded = admin_settings.effective_password_hash() or os.getenv("APP_ADMIN_PASSWORD_HASH", "")
        if not encoded:
            raise HTTPException(503, "Admin password hash not configured")
    # The ASGI server determines the client using its trusted proxy settings.
    client = request.client.host if request.client else None
    attempt = object()
    with _login_lock:
        now = time.monotonic()
        for key, (_, failed_at) in tuple(_login_attempts.items()):
            if failed_at is not None and now - failed_at >= LOGIN_WINDOW_SECONDS:
                del _login_attempts[key]
        client_count = sum(source == client for source, _ in _login_attempts.values())
        if client_count >= LOGIN_CLIENT_LIMIT or len(_login_attempts) >= LOGIN_GLOBAL_LIMIT:
            raise HTTPException(429, "Too many unsuccessful login attempts; retry later")
        _login_attempts[attempt] = (client, None)

    failed = False
    try:
        if database_auth:
            try:
                failed = not admin_credentials.authenticate(db, username, password)
            except admin_credentials.CredentialError:
                failed = True
                raise HTTPException(503, "Administrator credential store is unavailable") from None
        else:
            user_ok = hmac.compare_digest(username.encode(), expected_user.encode())
            password_ok = check_password(password, encoded)
            failed = not (user_ok and password_ok)
    finally:
        with _login_lock:
            if failed:
                _login_attempts[attempt] = (client, time.monotonic())
            else:
                del _login_attempts[attempt]
    if failed:
        raise HTTPException(401, "Incorrect credentials")
    raw_token = secrets.token_urlsafe(48)
    raw_csrf = session_csrf(raw_token)
    issued_at = utcnow()
    expired_ids = (select(AdminSession.id)
                   .where(AdminSession.expires_at <= issued_at)
                   .order_by(AdminSession.expires_at, AdminSession.id)
                   .limit(SESSION_CLEANUP_BATCH))
    db.execute(delete(AdminSession).where(AdminSession.id.in_(expired_ids)),
               execution_options={"synchronize_session": False})
    row = AdminSession(token_hash=token_hash(raw_token), csrf_hash=token_hash(raw_csrf), username=expected_user,
                       expires_at=issued_at + timedelta(hours=TTL_HOURS))
    db.add(row)
    db.commit()
    response.set_cookie(key=session_cookie_name(request), value=raw_token, secure=session_cookie_secure(request),
                        httponly=True, samesite="strict", max_age=TTL_HOURS*3600, path="/api")
    return {"authenticated": True, "username": expected_user, "csrf_token": raw_csrf, "expires_in": TTL_HOURS*3600}

def session_row(request: Request, db: Session) -> AdminSession | None:
    raw = request.cookies.get(session_cookie_name(request))
    if not raw:
        return None
    row = db.scalar(select(AdminSession).where(AdminSession.token_hash == token_hash(raw)))
    if not row:
        return None
    now = utcnow()
    expires = row.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=now.tzinfo)
    if expires <= now:
        return None
    return row

def session_info(request: Request, db: Session):
    row = session_row(request, db)
    if row is None:
        raise HTTPException(401, "No active session")
    csrf = session_csrf(request.cookies[session_cookie_name(request)])
    return {"authenticated": True, "username": row.username, "csrf_token": csrf}

def authorize_request(request: Request, db: Session):
    bearer = request.headers.get("authorization", "")
    secret = os.getenv("APP_API_TOKEN", "")
    if secret and hmac.compare_digest(bearer, "Bearer " + secret):
        return "service"
    return authorize_session(request, db)


def authorize_session(request: Request, db: Session):
    row = session_row(request, db)
    if row is None:
        raise HTTPException(401, "Login required")
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        require_origin(request)
        csrf = request.headers.get("x-csrf-token", "")
        csrf_digest = token_hash(csrf)
        current_digest = token_hash(session_csrf(request.cookies[session_cookie_name(request)]))
        # Existing sessions can still use their last pre-upgrade token until expiry.
        if not (hmac.compare_digest(csrf_digest, current_digest)
                or hmac.compare_digest(csrf_digest, row.csrf_hash)):
            raise HTTPException(403, "CSRF token invalid")
    return row.username

def logout(request: Request, response: Response, db: Session):
    authorize_request(request, db)
    row = session_row(request, db)
    if row is not None:
        db.delete(row)
        db.commit()
    response.delete_cookie(session_cookie_name(request), path="/api", secure=session_cookie_secure(request), httponly=True, samesite="strict")
    return {"ok": True}


def change_password(request: Request, db: Session, old_password: str, new_password: str):
    """Change shared admin credential and revoke all sessions after persisting.

    The initial environment password remains bootstrap-only once overridden.
    """
    authorize_session(request, db)
    if len(new_password) < 12 or len(new_password) > 256:
        raise HTTPException(422, "新密码长度须为 12–256 个字符")
    from . import admin_credentials
    if admin_credentials.db_auth_enabled():
        if hmac.compare_digest(old_password, new_password):
            raise HTTPException(422, "新密码不能与当前密码相同")
        try:
            admin_credentials.change_password(db, old_password, new_password)
        except admin_credentials.CredentialError as error:
            message = str(error)
            if "does not match" in message:
                raise HTTPException(403, "当前密码错误") from None
            raise HTTPException(503, "凭据库不可用，旧密码保持有效") from None
        # The rotation and the old-session revocation share one transaction.
        db.execute(delete(AdminSession))
        db.commit()
        return {"changed": True, "sessions_revoked": True}
    current = admin_settings.read()
    encoded = current["password_hash"] or os.getenv("APP_ADMIN_PASSWORD_HASH", "")
    if not encoded or not check_password(old_password, encoded):
        raise HTTPException(403, "当前密码错误")
    if hmac.compare_digest(old_password, new_password):
        raise HTTPException(422, "新密码不能与当前密码相同")
    current["password_hash"] = hash_password(new_password)
    try:
        admin_settings.save(current)
    except (OSError, ValueError):
        raise HTTPException(503, "密码保存失败，旧密码保持有效") from None
    db.execute(delete(AdminSession))
    db.commit()
    return {"changed": True, "sessions_revoked": True}
