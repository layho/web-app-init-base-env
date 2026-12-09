"""Session authentication: PBKDF2 password, opaque database sessions, CSRF and origin checks."""
import hashlib
import hmac
import ipaddress
import os
import secrets
import time
from datetime import timedelta
from threading import Lock
from urllib.parse import urlsplit
from fastapi import HTTPException, Request, Response
from sqlalchemy import select, delete
from sqlalchemy.orm import Session
from .models import AdminSession, utcnow
from . import admin_settings

COOKIE_NAME = "webapp_session"
SESSION_TTL = timedelta(days=10)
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


# Headers a reverse proxy or tunnel adds. A direct local or LAN browser does not.
_FORWARDED_HEADERS = (
    "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
    "x-forwarded-port", "cf-connecting-ip", "cf-ray", "x-real-ip",
)
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def configured_origins():
    """Public site plus explicitly configured extra origins. Not a wildcard."""
    origins = set()
    public = os.getenv("APP_PUBLIC_ORIGIN", "").rstrip("/")
    if public:
        origins.add(public)
    for item in os.getenv("APP_ALLOWED_ORIGINS", "").split(","):
        item = item.strip().rstrip("/")
        if item.startswith("http://") or item.startswith("https://"):
            origins.add(item)
    if os.getenv("APP_ALLOW_LOCAL_DEV") == "true":
        origins.update({
            "http://127.0.0.1:5178", "http://localhost:5178",
            "http://127.0.0.1:18080", "http://localhost:18080",
        })
    return origins


def _host_port(value, scheme):
    parsed = urlsplit("//" + value)
    if not parsed.hostname:
        return None
    default = 443 if scheme == "https" else 80
    port = parsed.port if parsed.port is not None else default
    if not 1 <= port <= 65535:
        return None
    return parsed.hostname, port


def direct_browser_origin(request: Request):
    """Origin of a browser that connected straight to this process.

    Tunnel and proxy requests carry forwarding headers and must use a
    configured origin instead. A public client cannot claim a LAN origin.
    """
    if any(name in request.headers for name in _FORWARDED_HEADERS):
        return None
    client = request.client.host if request.client else None
    try:
        client_ip = ipaddress.ip_address(client)
    except (ValueError, TypeError):
        return None
    if not (client_ip.is_loopback or client_ip.is_private or client_ip.is_link_local):
        return None
    server = request.scope.get("server") or (None, None)
    server_port = server[1] if len(server) > 1 else None
    if not isinstance(server_port, int):
        return None
    hosts = request.headers.getlist("host")
    if len(hosts) != 1:
        return None
    scheme = request.scope.get("scheme")
    if scheme not in {"http", "https"}:
        return None
    parsed = _host_port(hosts[0], scheme)
    if parsed is None or parsed[1] != server_port:
        return None
    hostname = parsed[0]
    if client_ip.is_loopback:
        if hostname not in _LOOPBACK_HOSTS:
            return None
    else:
        try:
            host_ip = ipaddress.ip_address(hostname)
        except ValueError:
            return None
        if not (host_ip.is_loopback or host_ip.is_private or host_ip.is_link_local):
            return None
    if (scheme == "http" and server_port == 80) or (scheme == "https" and server_port == 443):
        suffix = ""
    else:
        suffix = f":{server_port}"
    shown = f"[{hostname}]" if ":" in hostname else hostname
    return f"{scheme}://{shown}{suffix}"


def origin_allowed(request: Request, *, required=False):
    origin = request.headers.get("origin")
    if not origin:
        return not required
    if origin in configured_origins():
        return True
    return origin == direct_browser_origin(request)


def require_origin(request: Request):
    if not origin_allowed(request):
        raise HTTPException(403, "Origin not permitted")


def cookie_secure(request: Request):
    """Secure cookies stick on HTTPS and on loopback. Plain LAN HTTP cannot store them."""
    if os.getenv("APP_COOKIE_SECURE", "true").lower() != "true":
        return False
    origin = request.headers.get("origin") or ""
    if origin.startswith("http://"):
        host = urlsplit(origin).hostname
        if host not in _LOOPBACK_HOSTS:
            return False
    return True


def _check_login_credentials(db: Session, username: str, password: str) -> str:
    """Resolve and verify one login attempt against the configured store.

    When database auth is enabled the database is the only source: a missing
    row is migrated once from the effective legacy credential, and any database
    failure is an explicit error instead of a silent fallback. Otherwise the
    legacy file/environment resolution is preserved unchanged.
    """
    from . import admin_credentials

    if admin_credentials.db_auth_enabled():
        try:
            admin_credentials.migrate(db)
            authenticated = admin_credentials.authenticate(db, username, password)
        except admin_credentials.CredentialError:
            raise HTTPException(503, "管理员凭据数据库暂不可用") from None
        if not authenticated:
            raise HTTPException(401, "Incorrect credentials")
        try:
            verified = admin_credentials.verify(db)
        except admin_credentials.CredentialError:
            raise HTTPException(503, "管理员凭据数据库暂不可用") from None
        return verified["username"]

    expected_user = os.getenv("APP_ADMIN_USERNAME", "admin")
    encoded = admin_settings.effective_password_hash() or os.getenv("APP_ADMIN_PASSWORD_HASH", "")
    if not encoded:
        raise HTTPException(503, "Admin password hash not configured")
    user_ok = hmac.compare_digest(username.encode(), expected_user.encode())
    password_ok = check_password(password, encoded)
    if not (user_ok and password_ok):
        raise HTTPException(401, "Incorrect credentials")
    return expected_user

def login(request: Request, response: Response, db: Session, username: str, password: str):
    require_origin(request)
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
        expected_user = _check_login_credentials(db, username, password)
    except HTTPException as exc:
        if exc.status_code == 401:
            failed = True
        else:
            raise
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
                       expires_at=issued_at + SESSION_TTL)
    db.add(row)
    db.commit()
    max_age = int(SESSION_TTL.total_seconds())
    response.set_cookie(key=COOKIE_NAME, value=raw_token, secure=cookie_secure(request),
                        httponly=True, samesite="strict", max_age=max_age, path="/api")
    return {"authenticated": True, "username": expected_user, "csrf_token": raw_csrf, "expires_in": max_age}

def session_row(request: Request, db: Session) -> AdminSession | None:
    raw = request.cookies.get(COOKIE_NAME)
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
    csrf = session_csrf(request.cookies[COOKIE_NAME])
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
        current_digest = token_hash(session_csrf(request.cookies[COOKIE_NAME]))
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
    response.delete_cookie(COOKIE_NAME, path="/api", secure=cookie_secure(request), httponly=True, samesite="strict")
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
            admin_credentials.migrate(db)
            admin_credentials.change_password(db, old_password, new_password, revoke_sessions=True)
        except admin_credentials.CredentialError as error:
            message = str(error)
            if "current password does not match" in message:
                raise HTTPException(403, "当前密码错误") from None
            if "new password length is invalid" in message:
                raise HTTPException(422, "新密码长度须为 12–256 个字符") from None
            raise HTTPException(503, "密码保存失败，旧密码保持有效") from None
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
