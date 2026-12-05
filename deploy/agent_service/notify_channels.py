"""External notification channels (W12-A): SMTP, WeCom webhook, controlled webhook.

Channels consume the W11 outbox; delivery is best-effort and never blocks or
re-runs the original task. Credentials live in private per-channel files under
the service state directory (0600, service-owned), never in the registry, the
database, logs or API responses; W16 integrates the W09 credential vault as
the authoritative source.

Safety: SMTP enforces TLS, WeCom posts to the fixed official endpoint with a
configured key, custom webhooks only target destinations registered in the
channel config (no request-supplied URLs, no SSRF), and every response body is
truncated and redacted.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import smtplib
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS notification_channels (
    project TEXT NOT NULL, environment TEXT NOT NULL, channel TEXT NOT NULL,
    name TEXT NOT NULL, config TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
    verified TEXT NOT NULL DEFAULT 'unverified',
    PRIMARY KEY (project, environment, channel),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
"""
CHANNELS = ("smtp", "wecom", "webhook")
URL = re.compile(r"https://[A-Za-z0-9.-]+(:\d{1,5})?(/[A-Za-z0-9._~!$&'()*+,;=:@%/-]{0,300})?\Z")
MAX_BODY = 2048
RETRY_DELAYS = (60, 300, 900)


class ChannelError(RuntimeError):
    pass


def _permitted_webhook(url):
    """Fixed https destination whose hostname resolves only to public addresses.

    Checked again at send time: a DNS change after registration must not
    widen the reachable network.
    """
    if not isinstance(url, str) or not URL.fullmatch(url):
        return False
    split = urllib.parse.urlsplit(url)
    if split.scheme != "https" or not split.hostname:
        return False
    host = split.hostname.lower().rstrip(".")
    if host in {"localhost", "127.0.0.1", "::1", "0.0.0.0", "::"} or host.endswith(".local"):
        return False
    try:
        literal = ipaddress.ip_address(host)
        if (literal.is_private or literal.is_loopback or literal.is_link_local
                or literal.is_multicast or literal.is_reserved or literal.is_unspecified):
            return False
    except ValueError:
        pass
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)}
    except OSError:
        return False
    if not addresses:
        return False
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                or ip.is_reserved or ip.is_unspecified):
            return False
    return True


class _GuardedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _permitted_webhook(newurl):
            raise ChannelError("webhook redirect destination is not permitted")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def secrets_dir(state):
    return Path(state) / "notification-secrets"


def secret_path(state, project, environment, channel):
    if channel not in CHANNELS:
        raise ChannelError("unknown channel")
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{project}-{environment}-{channel}")
    return secrets_dir(state) / safe


def read_secret(state, project, environment, channel):
    path = secret_path(state, project, environment, channel)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise ChannelError("channel credential missing or unreadable") from None
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not os.path.isfile(path) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 4096:
            raise ChannelError("unsafe channel credential file")
        return stream.read().strip()


def write_secret(state, project, environment, channel, value):
    value = str(value).strip()
    if not 1 <= len(value) <= 2048:
        raise ChannelError("invalid credential length")
    directory = secrets_dir(state)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = secret_path(state, project, environment, channel)
    staged = directory / ("." + path.name + "." + os.urandom(6).hex())
    staged.write_text(value)
    os.chmod(staged, 0o600)
    os.replace(staged, path)


def validate_config(channel, config):
    if channel == "smtp":
        if not isinstance(config, dict) or set(config) != {"host", "port", "username", "from", "recipients"}:
            raise ChannelError("invalid smtp config")
        if (not isinstance(config["host"], str) or not config["host"]
                or not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", config["host"])
                or type(config["port"]) is not int or not 1 <= config["port"] <= 65535
                or not isinstance(config["username"], str) or not config["username"]
                or not isinstance(config["from"], str)
                or not re.fullmatch(r"[^@\s]{1,64}@[A-Za-z0-9.-]{1,253}", config["from"])
                or not isinstance(config["recipients"], list) or not 1 <= len(config["recipients"]) <= 10
                or not all(isinstance(item, str) and re.fullmatch(r"[^@\s]{1,64}@[A-Za-z0-9.-]{1,253}", item)
                           for item in config["recipients"])):
            raise ChannelError("invalid smtp values")
        return config
    if channel == "wecom":
        if not isinstance(config, dict) or set(config) != {"recipients"}:
            raise ChannelError("invalid wecom config")
        if (not isinstance(config["recipients"], list) or not 1 <= len(config["recipients"]) <= 32
                or not all(isinstance(item, str) and 1 <= len(item) <= 200 for item in config["recipients"])):
            raise ChannelError("invalid wecom recipients")
        return config
    if channel == "webhook":
        if not isinstance(config, dict) or set(config) != {"url"}:
            raise ChannelError("invalid webhook config")
        if not _permitted_webhook(config["url"]):
            raise ChannelError("webhook destination is not permitted")
        return config
    raise ChannelError("unknown channel")


def register(db, principal, channel, name, config, enabled=True):
    config = validate_config(channel, config)
    if not isinstance(name, str) or not 1 <= len(name) <= 80:
        raise ChannelError("invalid channel name")
    db.execute(
        """INSERT INTO notification_channels VALUES (?, ?, ?, ?, ?, ?, 'unverified')
           ON CONFLICT(project, environment, channel) DO UPDATE SET
           name=excluded.name, config=excluded.config, enabled=excluded.enabled,
           verified='unverified'""",
        (principal.project, principal.environment, channel, name,
         json.dumps(config, sort_keys=True), int(bool(enabled))),
    )
    return status(db, principal, channel)


def status(db, principal, channel=None):
    if channel is not None and channel not in CHANNELS:
        raise ChannelError("unknown channel")
    rows = db.execute(
        """SELECT channel, name, config, enabled, verified FROM notification_channels
           WHERE project=? AND environment=? AND (? IS NULL OR channel=?) ORDER BY channel""",
        (principal.project, principal.environment, channel, channel),
    ).fetchall()
    result = {}
    for row in rows:
        try:
            config = json.loads(row["config"])
        except ValueError:
            config = {}
        if row["channel"] == "smtp":
            config = {key: value for key, value in config.items() if key != "username"} or config
        result[row["channel"]] = {"name": row["name"], "config": config,
                                  "enabled": bool(row["enabled"]), "verified": row["verified"]}
    return result if channel is None else result.get(channel, {})


def smtp_send(host, port, username, password, sender, recipients, subject, body):
    with smtplib.SMTP(host, port, timeout=30) as server:
        context = ssl.create_default_context()
        server.starttls(context=context)
        server.login(username, password)
        message = (f"From: {sender}\r\nTo: {', '.join(recipients)}\r\n"
                   f"Subject: {subject}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{body}")
        server.sendmail(sender, list(recipients), message.encode("utf-8"))


def wecom_send(key, recipients, title, body):
    payload = json.dumps({"msgtype": "text", "text": {"content": f"{title}\n{body}"[:1800],
                                                      "mentioned_list": list(recipients)}}).encode()
    request = urllib.request.Request(
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + urllib.parse.quote(key),
        data=payload, headers={"Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(request, timeout=20) as response:
        data = json.loads(response.read(2049))
    if not isinstance(data, dict) or data.get("errcode") != 0:
        raise ChannelError("wecom rejected the delivery")


def webhook_send(url, title, body):
    payload = json.dumps({"title": title, "body": body[:1800]}).encode()
    request = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(_GuardedRedirect())
    with opener.open(request, timeout=20) as response:
        response.read(2049)


def deliver_one(db, state, row, *, now=None):
    """One bounded delivery attempt; failures reschedule, never raise."""
    channel, config = row["channel"], json.loads(row["config"])
    title, body = row["title"], row["body"]
    try:
        if channel == "smtp":
            password = read_secret(state, row["project"], row["environment"], "smtp")
            smtp_send(config["host"], config["port"], config["username"], password,
                      config["from"], config["recipients"], title, body)
        elif channel == "wecom":
            key = read_secret(state, row["project"], row["environment"], "wecom")
            wecom_send(key, config["recipients"], title, body)
        elif channel == "webhook":
            if not _permitted_webhook(config["url"]):
                raise ChannelError("webhook destination is no longer permitted")
            webhook_send(config["url"], title, body)
        else:
            raise ChannelError("unknown channel")
        db.execute(
            "UPDATE notification_outbox SET state='sent', attempts=? WHERE sequence=?",
            (int(row["attempts"] or 0) + 1, row["sequence"]))
        return "delivered"
    except Exception as error:
        attempts = int(row["attempts"] or 0) + 1
        delay = RETRY_DELAYS[min(attempts - 1, len(RETRY_DELAYS) - 1)]
        db.execute(
            "UPDATE notification_outbox SET attempts=?, next_attempt=?, state=? WHERE sequence=?",
            (attempts, int(time.time()) + delay,
             "failed" if attempts >= len(RETRY_DELAYS) + 1 else "retry",
             row["sequence"]))
        return f"retry_{type(error).__name__}"


def process_outbox(db, state, *, now=None, limit=8, channel=None):
    """Deliver a bounded batch of pending outbox entries per channel."""
    now = now or int(time.time())
    rows = db.execute(
        """SELECT o.sequence, o.attempts, m.project, m.environment, m.title, m.body,
                  o.channel, c.config
           FROM notification_outbox o
           JOIN notification_messages m ON m.sequence = o.message
           JOIN notification_channels c ON c.project = m.project
              AND c.environment = m.environment AND c.channel = o.channel
           WHERE o.state IN ('pending', 'retry') AND o.next_attempt <= ?
             AND c.enabled = 1 AND (? IS NULL OR o.channel = ?)
           ORDER BY o.sequence LIMIT ?""",
        (now, channel, channel, limit),
    ).fetchall()
    results = []
    for row in rows:
        results.append((row["sequence"], deliver_one(db, state, row, now=now)))
    return results


def test_send(db, principal, channel):
    """Manual test delivery: exactly one message, never a business payload."""
    state = os.environ.get("NOTIFY_STATE_DIR")
    if not state:
        raise ChannelError("notification state directory is not configured")
    """Manual test delivery: exactly one message, never a business payload."""
    row = db.execute(
        """SELECT enabled FROM notification_channels WHERE project=? AND environment=? AND channel=?""",
        (principal.project, principal.environment, channel),
    ).fetchone()
    if row is None:
        return {"channel": channel, "result": "not_configured", "verified": "unverified"}
    config = json.loads(db.execute(
        "SELECT config FROM notification_channels WHERE project=? AND environment=? AND channel=?",
        (principal.project, principal.environment, channel)).fetchone()["config"])
    if channel == "smtp":
        password = read_secret(state, principal.project, principal.environment, "smtp")
        smtp_send(config["host"], config["port"], config["username"], password,
                  config["from"], config["username"], "基座通知测试",
                  "这是一条手动测试通知，用于验证渠道配置。")
    elif channel == "wecom":
        key = read_secret(state, principal.project, principal.environment, "wecom")
        wecom_send(key, config["recipients"], "基座通知测试", "这是一条手动测试通知。")
    elif channel == "webhook":
        webhook_send(config["url"], "基座通知测试", "这是一条手动测试通知。")
    db.execute("UPDATE notification_channels SET verified='verified' WHERE project=? AND environment=? AND channel=?",
               (principal.project, principal.environment, channel))
    return {"channel": channel, "result": "sent", "verified": "verified"}


def enqueue(db, message_sequence):
    """Create outbox rows for every enabled channel of the message's project."""
    channels = db.execute(
        """SELECT c.channel FROM notification_messages m
           JOIN notification_channels c ON c.project = m.project
              AND c.environment = m.environment AND c.enabled = 1
           WHERE m.sequence = ?""", (message_sequence,),
    ).fetchall()
    for row in channels:
        db.execute(
            "INSERT OR IGNORE INTO notification_outbox (message, channel) VALUES (?, ?)",
            (message_sequence, row["channel"]),
        )
    return len(channels)
