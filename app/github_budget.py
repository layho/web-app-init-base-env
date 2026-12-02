"""Report actual GitHub request outcomes to the optional host budget."""

from contextlib import closing, contextmanager
from email.utils import parsedate_to_datetime
from email.parser import BytesHeaderParser
import fcntl
import hashlib
import json
from io import BufferedReader, BytesIO
import os
from pathlib import Path
import random
import re
import stat
import sqlite3
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

from .agent_service_client import RequestError, ServiceUnavailable, request


class BudgetDeferred(URLError):
    def __init__(self, reason, retry_at=None):
        super().__init__(reason)
        self.retry_at = retry_at


def credentials():
    path = os.getenv("BASE_AGENT_SOCKET", "")
    token_path = os.getenv("BASE_AGENT_APP_TOKEN_FILE", "")
    if not Path(path).is_absolute() or not Path(token_path).is_absolute():
        raise BudgetDeferred("GitHub budget has no scoped host credential")
    try:
        fd = os.open(token_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="ascii") as stream:
            file = os.fstat(fd)
            if not stat.S_ISREG(file.st_mode) or file.st_uid != os.geteuid() or file.st_mode & 0o077:
                raise ValueError("unsafe host credential")
            token = stream.read(81).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            raise ValueError("invalid host credential")
    except (OSError, ValueError):
        raise BudgetDeferred("GitHub budget credential unavailable") from None
    return path, token


def seconds(header, base, default=None):
    try:
        return max(0, int(header))
    except (ValueError, TypeError, OverflowError):
        try:
            return max(0, int(parsedate_to_datetime(header).timestamp()) - base)
        except (ValueError, TypeError, OverflowError):
            return default


def classify(status, headers, *, now, secondary=False):
    values = {"status": status}
    headers = {name.lower(): value for name, value in (headers or {}).items()}
    for name in ("limit", "remaining", "used", "reset"):
        raw = headers.get("x-ratelimit-" + name)
        if raw is not None and re.fullmatch(r"[0-9]{1,15}", raw):
            values[name] = int(raw)
    try:
        server_time = int(parsedate_to_datetime(headers.get("date")).timestamp())
    except (ValueError, TypeError, OverflowError):
        server_time = now
    if "reset" in values:
        values["expires"] = now + min(86400, max(0, values["reset"] - server_time))
    if status not in (403, 429):
        return values
    retry = seconds(headers.get("retry-after"), server_time)
    if values.get("remaining") == 0 and values.get("expires", 0) > now:
        values["retry_at"] = max(values["expires"] + 5, now + (retry or 0))
        values["throttle"] = 1
    elif status == 429 or retry is not None or secondary:
        values["retry_at"] = now + min(86400, max(1, retry if retry is not None else 60) + random.randint(0, 3))
        values["throttle"] = 2
    return values


def bucket_for(path):
    if path == "/graphql":
        return "graphql"
    if path.startswith("/search/"):
        return "code_search" if path == "/search/code" else "search"
    return "core"


def local_core_window():
    if os.getenv("BASE_GITHUB_BUDGET_ENABLED") != "true":
        return None
    try:
        path, token = credentials()
        snapshot = request(path, "/v1/github/budget/status", token=token)
    except (BudgetDeferred, RequestError, ServiceUnavailable):
        return None
    return next((row for row in snapshot["windows"]
                 if row["consumer"] == "core" and row["bucket"] == "core"), None)


def core_retry_at():
    window = local_core_window()
    retry = window["retry_at"] if window else 0
    return retry if retry > time.time() else None


def gh_json(path, fields, *, connection):
    command = ["gh", "api", "--hostname", "github.com"]
    if os.getenv("BASE_GITHUB_BUDGET_ENABLED") != "true":
        return json.loads(subprocess.check_output([*command, path, *fields], text=True, timeout=60))
    if "--method" in fields:
        method = fields[fields.index("--method") + 1]
    else:
        method = "POST" if fields else "GET"
    outward = Request("https://api.github.com/" + path.lstrip("/"), method=method)

    def invoke(outbound):
        process = subprocess.run([*command, "--include", path, *fields], capture_output=True, timeout=60)
        wire = process.stdout.replace(b"\r\n", b"\n")
        raw, separator, body = wire.partition(b"\n\n")
        status, _, headers = raw.partition(b"\n")
        match = re.match(rb"HTTP/\S+ ([1-5][0-9][0-9])(?: |$)", status)
        if not match or not separator:
            raise OSError("GitHub CLI returned no acknowledged HTTP response")
        code = int(match[1])
        metadata = BytesHeaderParser().parsebytes(headers)
        if code >= 400:
            raise HTTPError(outbound.full_url, code, "GitHub CLI request failed", metadata, BufferedReader(BytesIO(body)))
        if process.returncode:
            raise OSError("GitHub CLI did not confirm success")
        response = BytesIO(body)
        response.status, response.headers = code, metadata
        return response

    with open_github(outward, invoke, consumer="delivery", critical=True, connection=connection) as response:
        return json.load(response)


@contextmanager
def open_github(outbound, opener, *, consumer, critical=False, connection=None):
    if os.getenv("BASE_GITHUB_BUDGET_ENABLED") != "true":
        with opener(outbound) as response:
            yield response
        return
    url = urlsplit(outbound.full_url)
    if url.scheme != "https" or url.netloc != "api.github.com":
        raise BudgetDeferred("unexpected GitHub API destination")
    path, token = connection or credentials()

    def call(operation, data):
        return request(path, "/v1/github/budget/" + operation, token=token, data=data)

    try:
        bucket = bucket_for(url.path)
        operation = "graphql" if bucket == "graphql" else "read" if outbound.get_method() == "GET" else "write"
        reservation = call("reserve", {"consumer": consumer, "bucket": bucket, "operation": operation, "critical": critical})
    except (ServiceUnavailable, RequestError):
        raise BudgetDeferred("GitHub host budget unavailable") from None
    if not reservation["admitted"]:
        raise BudgetDeferred(reservation["reason"], reservation["retry_at"])
    observation = {}
    try:
        with opener(outbound) as response:
            observation = classify(response.status, response.headers, now=int(time.time()))
            yield response
    except HTTPError as error:
        # Do not consume the caller's error stream. peek is available for
        # urllib HTTPResponse errors and allows classifying secondary 403s.
        secondary = False
        peek = getattr(error.fp, "peek", None)
        if error.code == 403 and peek:
            try:
                inspection = peek(2048)[:2048].lower()
                secondary = b"secondary rate limit" in inspection or b"abuse detection" in inspection
            except OSError:
                pass
        observation = classify(error.code, error.headers, now=int(time.time()), secondary=secondary)
        raise
    finally:
        try:
            call("finish", {"lease": reservation["lease"], "observation": observation})
        except (RequestError, ServiceUnavailable):
            # The admission expires on its own. Preserve the original result,
            # especially a write whose remote outcome must be reconciled.
            pass


def json_read(outbound, opener, *, consumer, critical=False):
    """Reuse only short-lived diagnostic GETs within one app and authorization."""
    directory = Path(os.getenv("BASE_GITHUB_READ_CACHE_DIR", ""))
    url = urlsplit(outbound.full_url)
    if (os.getenv("BASE_GITHUB_BUDGET_ENABLED") != "true" or not directory.is_absolute()
            or outbound.get_method() != "GET" or critical or consumer not in {"core", "feedback"}
            or url.scheme != "https" or url.netloc != "api.github.com" or not url.path.startswith("/repos/")):
        with open_github(outbound, opener, consumer=consumer, critical=critical) as response:
            return json.load(response)
    meta = directory.lstat()
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_mode & 0o077:
        raise BudgetDeferred("GitHub read cache directory must be private")
    connection = credentials()
    auth = outbound.get_header("Authorization", "")
    identity = hashlib.sha256((consumer + "\n" + outbound.full_url + "\n" + auth + "\n" + connection[1]).encode()).hexdigest()
    fd = os.open(directory / "reads.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise BudgetDeferred("GitHub read cache lock is unsafe")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BudgetDeferred("GitHub diagnostic refresh is already running", int(time.time()) + 3) from None
        return cached_json(outbound, opener, directory, identity, consumer, connection)


def cached_json(outbound, opener, directory, identity, consumer, connection):
    with closing(sqlite3.connect(directory / "reads.sqlite3", timeout=2)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS reads (
                   key TEXT PRIMARY KEY, etag TEXT, checked INTEGER NOT NULL, document BLOB NOT NULL)""")
        row = db.execute("SELECT etag,checked,document FROM reads WHERE key=?", (identity,)).fetchone()
        now = int(time.time())
        if row and 0 <= now - row[1] <= 12:
            path, token = connection
            try:
                request(path, "/v1/github/budget/cache-hit", token=token,
                        data={"consumer": consumer, "bucket": bucket_for(urlsplit(outbound.full_url).path)})
            except (RequestError, ServiceUnavailable):
                pass
            return json.loads(row[2])
        if row and row[0]:
            outbound.add_header("If-None-Match", row[0])
        try:
            with open_github(outbound, opener, consumer=consumer, connection=connection) as response:
                raw = response.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    return json.loads(raw + response.read())
                payload = json.loads(raw)
                tag = response.headers.get("ETag")
                if tag and not re.fullmatch(r'(?:W/)?"[^"\r\n]{1,255}"', tag):
                    tag = None
        except HTTPError as error:
            if error.code != 304 or not row or not row[0]:
                raise
            error.close()
            tag, raw, payload = row[0], row[2], json.loads(row[2])
        db.execute("INSERT OR REPLACE INTO reads VALUES (?,?,?,?)", (identity, tag, int(time.time()), raw))
        db.execute("DELETE FROM reads WHERE key IN (SELECT key FROM reads ORDER BY checked DESC LIMIT -1 OFFSET 128)")
        return payload
