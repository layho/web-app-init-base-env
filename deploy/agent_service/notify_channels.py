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
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL, environment TEXT NOT NULL, channel TEXT NOT NULL,
    name TEXT NOT NULL, config TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
    verified TEXT NOT NULL DEFAULT 'unverified',
    config_generation INTEGER NOT NULL DEFAULT 1,
    secret_generation INTEGER NOT NULL DEFAULT 0,
    verified_config_generation INTEGER NOT NULL DEFAULT 0,
    verified_secret_generation INTEGER NOT NULL DEFAULT 0,
    test_sent_at INTEGER NOT NULL DEFAULT 0,
    builtin INTEGER NOT NULL DEFAULT 0,
    UNIQUE (project, environment, channel, name),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
"""
MIGRATION_ALTERS = (
    "ALTER TABLE notification_outbox ADD COLUMN claimed_until INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE notification_outbox ADD COLUMN delivered_at INTEGER",
    "ALTER TABLE notification_outbox ADD COLUMN unknown_at INTEGER",
    "ALTER TABLE notification_outbox ADD COLUMN idempotency TEXT",
    "ALTER TABLE notification_outbox ADD COLUMN channel_instance INTEGER",
    "ALTER TABLE notification_outbox ADD COLUMN last_attempt INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE notification_outbox ADD COLUMN last_error TEXT",
    "ALTER TABLE notification_outbox ADD COLUMN created INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE notification_outbox ADD COLUMN recipients TEXT",
)
TEST_SEND_INTERVAL = 5
CLAIM_TTL = 300
STATES = ("pending", "claimed", "delivered", "retry", "unknown", "failed", "cancelled")


def _table_columns(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate_channels(db):
    columns = _table_columns(db, "notification_channels")
    if "id" in columns:
        return
    if not columns:
        # The notifications core can run before the channel schema is installed;
        # create the instance table directly instead of copying a missing table.
        db.execute("""
            CREATE TABLE notification_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project TEXT NOT NULL, environment TEXT NOT NULL, channel TEXT NOT NULL,
                name TEXT NOT NULL, config TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
                verified TEXT NOT NULL DEFAULT 'unverified',
                config_generation INTEGER NOT NULL DEFAULT 1,
                secret_generation INTEGER NOT NULL DEFAULT 0,
                verified_config_generation INTEGER NOT NULL DEFAULT 0,
                verified_secret_generation INTEGER NOT NULL DEFAULT 0,
                test_sent_at INTEGER NOT NULL DEFAULT 0,
                builtin INTEGER NOT NULL DEFAULT 0,
                UNIQUE (project, environment, channel, name),
                FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
            )""")
        return
    db.execute("""
        CREATE TABLE notification_channels_v2 (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL, environment TEXT NOT NULL, channel TEXT NOT NULL,
            name TEXT NOT NULL, config TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
            verified TEXT NOT NULL DEFAULT 'unverified',
            config_generation INTEGER NOT NULL DEFAULT 1,
            secret_generation INTEGER NOT NULL DEFAULT 0,
            verified_config_generation INTEGER NOT NULL DEFAULT 0,
            verified_secret_generation INTEGER NOT NULL DEFAULT 0,
            test_sent_at INTEGER NOT NULL DEFAULT 0,
            builtin INTEGER NOT NULL DEFAULT 0,
            UNIQUE (project, environment, channel, name),
            FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
        )""")
    db.execute("""
        INSERT INTO notification_channels_v2
            (project, environment, channel, name, config, enabled, verified, config_generation,
             secret_generation, verified_config_generation, verified_secret_generation,
             test_sent_at, builtin)
        SELECT project, environment, channel, name, config, enabled, verified,
               config_generation, secret_generation, verified_config_generation,
               verified_secret_generation, test_sent_at, 0
        FROM notification_channels""")
    db.execute("DROP TABLE notification_channels")
    db.execute("ALTER TABLE notification_channels_v2 RENAME TO notification_channels")


def _migrate_outbox(db):
    for statement in MIGRATION_ALTERS:
        try:
            db.execute(statement)
        except Exception:
            pass
    db.execute("DROP INDEX IF EXISTS notification_outbox_unique")
    db.execute("""
        UPDATE notification_outbox SET channel_instance = (
            SELECT c.id FROM notification_channels c
            JOIN notification_messages m ON m.sequence = notification_outbox.message
            WHERE c.project = m.project AND c.environment = m.environment
              AND c.channel = notification_outbox.channel
            ORDER BY c.id LIMIT 1)
        WHERE channel_instance IS NULL""")
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS notification_outbox_unique
        ON notification_outbox(message, channel, channel_instance)""")


def ensure_schema(db):
    """Idempotent schema additions for state databases created before V0.8.2."""
    _migrate_channels(db)
    _migrate_outbox(db)
    db.commit()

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


def secret_path(state, project, environment, channel, instance_id=None):
    if channel not in CHANNELS:
        raise ChannelError("unknown channel")
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{project}-{environment}-{channel}")
    if instance_id is not None:
        safe = f"{safe}-i{int(instance_id)}"
    return secrets_dir(state) / safe


def _read_secret_file(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ChannelError("channel credential missing or unreadable") from None
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not os.path.isfile(path) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 4096:
            raise ChannelError("unsafe channel credential file")
        return stream.read().strip()


def read_secret(state, project, environment, channel, instance_id=None):
    path = secret_path(state, project, environment, channel, instance_id)
    try:
        return _read_secret_file(path)
    except ChannelError:
        # Channels migrated from the single-instance V0.8.0 schema keep their
        # credential at the legacy (instance-less) path until re-provisioned.
        if instance_id is None:
            raise
        return _read_secret_file(secret_path(state, project, environment, channel))


def write_secret(state, project, environment, channel, value, db=None, instance_id=None):
    """Store one private secret; with a db handle the generation is bumped and
    the channel's verification is invalidated immediately."""
    value = str(value).strip()
    if not 1 <= len(value) <= 2048:
        raise ChannelError("invalid credential length")
    directory = secrets_dir(state)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = secret_path(state, project, environment, channel, instance_id)
    staged = directory / ("." + path.name + "." + os.urandom(6).hex())
    staged.write_text(value)
    os.chmod(staged, 0o600)
    os.replace(staged, path)
    if db is not None:
        if instance_id is not None:
            db.execute(
                "UPDATE notification_channels SET secret_generation=secret_generation+1,"
                " verified='unverified' WHERE id=? AND project=? AND environment=? AND channel=?",
                (instance_id, project, environment, channel))
        else:
            db.execute(
                "UPDATE notification_channels SET secret_generation=secret_generation+1,"
                " verified='unverified' WHERE project=? AND environment=? AND channel=?",
                (project, environment, channel))
        db.commit()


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


def _masked_config(channel, config):
    if channel == "smtp":
        masked = {key: value for key, value in config.items()
                  if key not in ("username", "from")}
        if "recipients" in masked:
            masked["recipients"] = _mask_recipients(masked["recipients"])
        return masked
    if channel == "wecom":
        return {"recipients": _mask_recipients(config.get("recipients"))}
    if channel == "webhook":
        return {"url": _mask_url(config.get("url"))}
    return config


def _mask_recipients(recipients):
    values = recipients if isinstance(recipients, list) else []
    masked = []
    for item in values:
        if not isinstance(item, str):
            continue
        if "@" in item:
            local, _, domain = item.partition("@")
            masked.append((local[:2] + "***@" if len(local) > 2 else "***@") + domain)
        else:
            masked.append(item[:2] + "***" if len(item) > 2 else item)
    return masked


def _mask_url(url):
    if not isinstance(url, str):
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.hostname and parsed.scheme == "https":
            return f"{parsed.scheme}://{parsed.hostname}{'/***' if parsed.path not in ('', '/') else ''}"
    except ValueError:
        pass
    return ""


def _channel_item(row, masked=True):
    try:
        config = json.loads(row["config"])
    except (ValueError, TypeError):
        config = {}
    item = {"id": row["id"], "channel": row["channel"], "name": row["name"],
            "config": _masked_config(row["channel"], config) if masked else config,
            "enabled": bool(row["enabled"]), "verified": row["verified"],
            "builtin": bool(row["builtin"])}
    return item


def _merge_edit_config(channel, existing, incoming):
    if not isinstance(existing, dict):
        existing = {}
    if channel == "smtp":
        merged = dict(existing)
        for key in ("host", "port", "username", "from"):
            if incoming.get(key) not in (None, ""):
                merged[key] = incoming[key]
        if incoming.get("recipients"):
            merged["recipients"] = incoming["recipients"]
        return validate_config(channel, merged)
    if channel == "wecom":
        merged = dict(existing)
        if incoming.get("recipients"):
            merged["recipients"] = incoming["recipients"]
        return validate_config(channel, merged)
    if channel == "webhook":
        merged = dict(existing)
        if incoming.get("url"):
            merged["url"] = incoming["url"]
        return validate_config(channel, merged)
    return validate_config(channel, incoming)


def register(db, principal, channel, name, config, enabled=True, instance_id=None,
             *, create_new=False):
    ensure_schema(db)
    if not isinstance(name, str) or not 1 <= len(name) <= 80:
        raise ChannelError("invalid channel name")
    if instance_id is None and not create_new:
        instance_id = db.execute(
            """SELECT id FROM notification_channels
               WHERE project=? AND environment=? AND channel=? ORDER BY id LIMIT 1""",
            (principal.project, principal.environment, channel),
        ).fetchone()
        instance_id = None if instance_id is None else instance_id["id"]
    if instance_id is not None:
        row = db.execute(
            "SELECT channel, config FROM notification_channels"
            " WHERE id=? AND project=? AND environment=?",
            (instance_id, principal.project, principal.environment),
        ).fetchone()
        if row is None:
            raise ChannelError("channel instance not found in this project")
        if row["channel"] != channel:
            raise ChannelError("channel type cannot be changed")
        try:
            existing = json.loads(row["config"] or "{}")
        except ValueError:
            existing = {}
        config = _merge_edit_config(channel, existing, config)
        encoded = json.dumps(config, sort_keys=True)
        db.execute(
            """UPDATE notification_channels SET name=?, config=?, enabled=?,
               config_generation=config_generation+1, verified='unverified'
               WHERE id=? AND project=? AND environment=?""",
            (name, encoded, int(bool(enabled)), instance_id, principal.project,
             principal.environment))
        db.commit()
        return {"updated": instance_id}
    config = validate_config(channel, config)
    encoded = json.dumps(config, sort_keys=True)
    db.execute(
        """INSERT INTO notification_channels
           (project, environment, channel, name, config, enabled)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(project, environment, channel, name) DO UPDATE SET
           config=excluded.config, enabled=excluded.enabled,
           config_generation=config_generation+1,
           verified='unverified'""",
        (principal.project, principal.environment, channel, name, encoded,
         int(bool(enabled))),
    )
    db.commit()
    row = db.execute(
        """SELECT id FROM notification_channels
           WHERE project=? AND environment=? AND channel=? AND name=?""",
        (principal.project, principal.environment, channel, name),
    ).fetchone()
    return {"id": row["id"] if row else None, "channel": channel}


def list_channels(db, principal):
    ensure_schema(db)
    rows = db.execute(
        """SELECT id, channel, name, config, enabled, verified, builtin
           FROM notification_channels
           WHERE project=? AND environment=? ORDER BY id""",
        (principal.project, principal.environment),
    ).fetchall()
    result = [_channel_item(row) for row in rows]
    result.insert(0, {"id": None, "channel": "inapp", "name": "站内通知", "config": {},
                      "enabled": True, "verified": "verified", "builtin": True})
    return result


def status(db, principal, channel=None):
    ensure_schema(db)
    if channel is not None and channel not in CHANNELS:
        raise ChannelError("unknown channel")
    rows = db.execute(
        """SELECT id, channel, name, config, enabled, verified, builtin
           FROM notification_channels
           WHERE project=? AND environment=? AND (? IS NULL OR channel=?)
           ORDER BY id""",
        (principal.project, principal.environment, channel, channel),
    ).fetchall()
    result = {}
    for row in rows:
        item = _channel_item(row)
        if row["channel"] not in result:
            result[row["channel"]] = item
    if channel is None:
        return result
    return result.get(channel, {})


def channel_references(db, principal, instance_id):
    """Subscriptions or pending deliveries that still reference a channel."""
    ensure_schema(db)
    row = db.execute(
        "SELECT channel FROM notification_channels WHERE id=? AND project=? AND environment=?",
        (instance_id, principal.project, principal.environment),
    ).fetchone()
    if row is None:
        return {"exists": False, "channel": None, "subscriptions": [], "pending": 0}
    channel = row["channel"]
    subscriptions = []
    for event, channels in db.execute(
            "SELECT event, channels FROM notification_subscriptions WHERE project=? AND environment=?",
            (principal.project, principal.environment)).fetchall():
        import json as _json
        try:
            decoded = _json.loads(channels or "[]")
        except ValueError:
            decoded = []
        if channel in decoded:
            subscriptions.append(event)
    for event, channels in db.execute(
            "SELECT event, channels FROM notification_global_subscriptions").fetchall():
        import json as _json
        try:
            decoded = _json.loads(channels or "[]")
        except ValueError:
            decoded = []
        if channel in decoded:
            subscriptions.append(f"global:{event}")
    pending = db.execute(
        """SELECT COUNT(*) AS total FROM notification_outbox
           WHERE channel_instance=? AND state IN ('pending','retry','claimed')""",
        (instance_id,),
    ).fetchone()["total"]
    return {"exists": True, "channel": channel, "subscriptions": subscriptions, "pending": pending}


def delete_channel(db, principal, instance_id):
    ensure_schema(db)
    row = db.execute(
        "SELECT channel, name FROM notification_channels WHERE id=? AND project=? AND environment=?",
        (instance_id, principal.project, principal.environment),
    ).fetchone()
    if row is None:
        raise ChannelError("channel instance not found in this project")
    if bool(row["channel"] == "inapp"):
        raise ChannelError("the in-app channel is built-in and cannot be deleted")
    references = channel_references(db, principal, instance_id)
    if references["subscriptions"] or references["pending"]:
        raise ChannelError("channel is still referenced by subscriptions or pending deliveries")
    db.execute("DELETE FROM notification_channels WHERE id=? AND project=? AND environment=?",
               (instance_id, principal.project, principal.environment))
    db.commit()
    return {"deleted": instance_id}

class AmbiguousDelivery(ChannelError):
    """The request may have reached the provider; the result is unknown."""


def _smtp_recipients(recipients):
    """A bare string is one address, never a sequence of characters."""
    if isinstance(recipients, str):
        raise ChannelError("invalid smtp recipients")
    if (not isinstance(recipients, (list, tuple)) or not recipients
            or not all(isinstance(item, str) and item and "@" in item for item in recipients)):
        raise ChannelError("invalid smtp recipients")
    return list(recipients)


def smtp_message(sender, recipients, subject, body):
    from email.message import EmailMessage
    addresses = _smtp_recipients(recipients)
    message = EmailMessage()
    message["From"] = sender
    message["To"] = ", ".join(addresses)
    message["Subject"] = subject
    message.set_content(body)
    return message


def smtp_send(host, port, username, password, sender, recipients, subject, body):
    """Port 465 speaks TLS from the first byte. Every other port must STARTTLS
    before AUTH, and a failed upgrade does not fall back to cleartext."""
    addresses = _smtp_recipients(recipients)
    message = smtp_message(sender, addresses, subject, body)
    context = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=30, context=context)
    else:
        server = smtplib.SMTP(host, port, timeout=30)
    try:
        if port != 465:
            server.starttls(context=context)
        server.login(username, password)
    except Exception:
        server.close()
        raise
    try:
        server.sendmail(sender, addresses, message.as_bytes())
    except (ConnectionError, TimeoutError, OSError) as error:
        raise AmbiguousDelivery(f"smtp result unknown: {type(error).__name__}") from error
    except Exception as error:
        raise ChannelError(f"smtp rejected the message: {type(error).__name__}") from error
    finally:
        try:
            server.quit()
        except Exception:
            pass


def wecom_send(key, recipients, title, body):
    payload = json.dumps({"msgtype": "text", "text": {"content": f"{title}\n{body}"[:1800],
                                                      "mentioned_list": list(recipients)}}).encode()
    request = urllib.request.Request(
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + urllib.parse.quote(key),
        data=payload, headers={"Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.loads(response.read(2049))
    except (TimeoutError, ConnectionError) as error:
        raise AmbiguousDelivery(f"wecom result unknown: {type(error).__name__}") from error
    except urllib.error.HTTPError as error:
        raise ChannelError(f"wecom http {error.code}") from error
    except urllib.error.URLError as error:
        reason = getattr(error, "reason", None)
        if isinstance(reason, (TimeoutError, ConnectionResetError)):
            raise AmbiguousDelivery("wecom result unknown") from error
        raise ChannelError("wecom unreachable") from error
    if not isinstance(data, dict) or data.get("errcode") != 0:
        raise ChannelError("wecom rejected the delivery")


def webhook_send(url, title, body):
    payload = json.dumps({"title": title, "body": body[:1800]}).encode()
    request = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(_GuardedRedirect())
    try:
        with opener.open(request, timeout=20) as response:
            response.read(2049)
    except (TimeoutError, ConnectionResetError) as error:
        raise AmbiguousDelivery(f"webhook result unknown: {type(error).__name__}") from error
    except urllib.error.HTTPError as error:
        raise ChannelError(f"webhook http {error.code}") from error
    except urllib.error.URLError as error:
        reason = getattr(error, "reason", None)
        if isinstance(reason, (TimeoutError, ConnectionResetError)):
            raise AmbiguousDelivery("webhook result unknown") from error
        raise ChannelError("webhook unreachable") from error
    except ChannelError:
        raise


def _attempt_delivery(state, row):
    """Transport I/O only; classification lives here, persistence stays out."""
    channel, config = row["channel"], dict(json.loads(row["config"]))
    if channel in ("smtp", "wecom") and row["recipients"]:
        try:
            override = json.loads(row["recipients"])
        except ValueError:
            override = []
        if isinstance(override, list) and override:
            config["recipients"] = [str(item) for item in override]
    title, body = row["title"], row["body"]
    if channel == "smtp":
        password = read_secret(state, row["project"], row["environment"], "smtp",
                               row["channel_instance"])
        smtp_send(config["host"], config["port"], config["username"], password,
                  config["from"], config["recipients"], title, body)
    elif channel == "wecom":
        key = read_secret(state, row["project"], row["environment"], "wecom",
                          row["channel_instance"])
        wecom_send(key, config["recipients"], title, body)
    elif channel == "webhook":
        if not _permitted_webhook(config["url"]):
            raise ChannelError("webhook destination is no longer permitted")
        webhook_send(config["url"], title, body)
    else:
        raise ChannelError("unknown channel")


def _settle(db, sequence, state, attempts, *, detail="", now=None):
    now = now or int(time.time())
    last_error = (detail or "")[:500]
    if state == "delivered":
        db.execute(
            "UPDATE notification_outbox SET state='delivered', delivered_at=?, attempts=?,"
            " claimed_until=0, last_attempt=?, last_error=''"
            " WHERE sequence=? AND state='claimed'", (now, attempts, now, sequence))
    elif state == "unknown":
        db.execute(
            "UPDATE notification_outbox SET state='unknown', unknown_at=?, attempts=?,"
            " claimed_until=0, last_attempt=?, last_error=?"
            " WHERE sequence=? AND state='claimed'", (now, attempts, now, last_error, sequence))
    elif state == "failed":
        db.execute(
            "UPDATE notification_outbox SET state='failed', attempts=?, claimed_until=0,"
            " last_attempt=?, last_error=?"
            " WHERE sequence=? AND state='claimed'", (attempts, now, last_error, sequence))
    else:  # retry
        delay = RETRY_DELAYS[min(attempts - 1, len(RETRY_DELAYS) - 1)]
        db.execute(
            "UPDATE notification_outbox SET state='retry', attempts=?, next_attempt=?,"
            " claimed_until=0, last_attempt=?, last_error=?"
            " WHERE sequence=? AND state='claimed'", (attempts, now + delay, now, last_error, sequence))
    db.commit()


def deliver_one(db, state, row, *, now=None):
    """Claimed row: transport outside the write transaction, then CAS settle."""
    now = now or int(time.time())
    attempts = int(row["attempts"] or 0) + 1
    try:
        _attempt_delivery(state, row)
    except AmbiguousDelivery as error:
        _settle(db, row["sequence"], "unknown", attempts, detail=str(error), now=now)
        return "unknown"
    except Exception as error:
        terminal = attempts >= len(RETRY_DELAYS) + 1
        _settle(db, row["sequence"], "failed" if terminal else "retry", attempts,
                detail=str(error), now=now)
        return f"{'failed' if terminal else 'retry'}_{type(error).__name__}"
    _settle(db, row["sequence"], "delivered", attempts, now=now)
    return "delivered"


def claim_rows(db, now, limit=8, channel=None):
    """Transactional claim: exactly one sender owns a row until the lease ends."""
    candidates = db.execute(
        """SELECT o.sequence, o.attempts, m.project, m.environment, m.title, m.body,
                  o.channel, c.config, o.recipients, c.id AS channel_instance
           FROM notification_outbox o
           JOIN notification_messages m ON m.sequence = o.message
           JOIN notification_channels c ON c.project = m.project
              AND c.environment = m.environment AND c.channel = o.channel
              AND c.id = o.channel_instance
           WHERE o.state IN ('pending', 'retry') AND o.next_attempt <= ?
             AND c.enabled = 1 AND (? IS NULL OR o.channel = ?)
           ORDER BY o.sequence LIMIT ?""",
        (now, channel, channel, limit * 2),
    ).fetchall()
    claimed = []
    for row in candidates:
        cursor = db.execute(
            "UPDATE notification_outbox SET state='claimed', claimed_until=?"
            " WHERE sequence=? AND state IN ('pending','retry')", (now + CLAIM_TTL, row["sequence"]))
        if cursor.rowcount == 1:
            claimed.append(row)
        if len(claimed) >= limit:
            break
    db.commit()
    return claimed


def cancel_orphaned(db, now):
    """Rows whose channel is disabled or removed become cancelled, never
    pending forever (the state machine has no silent leaks)."""
    cursor = db.execute(
        """UPDATE notification_outbox SET state='cancelled', claimed_until=0
           WHERE state IN ('pending', 'retry') AND NOT EXISTS (
             SELECT 1 FROM notification_messages m
             JOIN notification_channels c ON c.project = m.project
                AND c.environment = m.environment AND c.channel = notification_outbox.channel
                AND c.id = notification_outbox.channel_instance
             WHERE m.sequence = notification_outbox.message AND c.enabled = 1)""")
    db.commit()
    return cursor.rowcount


def reap_expired_claims(db, now):
    """A crashed sender's claim returns to retry; never a silent loss."""
    cursor = db.execute(
        "UPDATE notification_outbox SET state='retry', claimed_until=0"
        " WHERE state='claimed' AND claimed_until <= ?", (now,))
    db.commit()
    return cursor.rowcount


def process_outbox(db, state, *, now=None, limit=8, channel=None):
    """Claim → deliver (no open write transaction) → CAS settle."""
    now = now or int(time.time())
    ensure_schema(db)
    reap_expired_claims(db, now)
    cancel_orphaned(db, now)
    results = []
    for row in claim_rows(db, now, limit=limit, channel=channel):
        results.append((row["sequence"], deliver_one(db, state, row, now=now)))
    return results


def test_send(db, principal, channel, instance_id=None):
    """Manual test delivery: exactly one fixed message, rate-limited."""
    state = os.environ.get("NOTIFY_STATE_DIR")
    if not state:
        raise ChannelError("notification state directory is not configured")
    ensure_schema(db)
    where = "project=? AND environment=? AND channel=?"
    args = [principal.project, principal.environment, channel]
    if instance_id is not None:
        where += " AND id=?"
        args.append(instance_id)
    row = db.execute(
        f"SELECT id, enabled, test_sent_at FROM notification_channels WHERE {where}"
        " ORDER BY id LIMIT 1", args).fetchone()
    if row is None:
        return {"channel": channel, "result": "not_configured", "verified": "unverified"}
    if int(time.time()) - int(row["test_sent_at"] or 0) < TEST_SEND_INTERVAL:
        raise ChannelError("test delivery is rate limited")
    config = json.loads(db.execute(
        "SELECT config FROM notification_channels WHERE id=?", (row["id"],)).fetchone()["config"])
    if channel == "smtp":
        password = read_secret(state, principal.project, principal.environment, "smtp",
                               row["id"])
        smtp_send(config["host"], config["port"], config["username"], password,
                  config["from"], [config["username"]], "基座通知测试",
                  "这是一条手动测试通知，用于验证渠道配置。")
    elif channel == "wecom":
        key = read_secret(state, principal.project, principal.environment, "wecom", row["id"])
        wecom_send(key, config["recipients"], "基座通知测试", "这是一条手动测试通知。")
    elif channel == "webhook":
        webhook_send(config["url"], "基座通知测试", "这是一条手动测试通知。")
    now = int(time.time())
    current = db.execute(
        """SELECT config_generation, secret_generation FROM notification_channels
           WHERE id=?""", (row["id"],)).fetchone()
    db.execute(
        """UPDATE notification_channels SET verified='verified', test_sent_at=?,
           verified_config_generation=?, verified_secret_generation=?
           WHERE id=?""",
        (now, current["config_generation"], current["secret_generation"], row["id"]))
    db.commit()
    return {"channel": channel, "result": "sent", "verified": "verified"}


def _effective_subscription(db, project, environment, event):
    """App rule first, then global, then the built-in default. No duplicates."""
    row = db.execute(
        """SELECT channels, recipients FROM notification_subscriptions
           WHERE project=? AND environment=? AND event=?""",
        (project, environment, event),
    ).fetchone()
    if row is None:
        row = db.execute(
            """SELECT channels, recipients FROM notification_global_subscriptions
               WHERE event=?""", (event,),
        ).fetchone()
    if row is None:
        return ["inapp"], []
    try:
        channels = json.loads(row["channels"] or "[]")
    except ValueError:
        channels = []
    try:
        recipients = json.loads(row["recipients"] or "[]")
    except ValueError:
        recipients = []
    channels = [str(item) for item in channels
                if str(item) in ("inapp", "smtp", "wecom", "webhook")]
    recipients = [str(item) for item in recipients if isinstance(item, str) and item]
    return channels or ["inapp"], recipients


def enqueue(db, message_sequence):
    """Create outbox rows for the effective subscription rule of the message."""
    ensure_schema(db)
    now = int(time.time())
    message = db.execute(
        """SELECT project, environment, event FROM notification_messages
           WHERE sequence=?""", (message_sequence,),
    ).fetchone()
    if message is None:
        return 0
    wanted, recipients = _effective_subscription(
        db, message["project"], message["environment"], message["event"])
    channels = db.execute(
        """SELECT c.id, c.channel FROM notification_messages m
           JOIN notification_channels c ON c.project = m.project
              AND c.environment = m.environment AND c.enabled = 1
           WHERE m.sequence = ? ORDER BY c.id""", (message_sequence,),
    ).fetchall()
    queued = 0
    for row in channels:
        if row["channel"] not in wanted:
            continue
        override = None
        if row["channel"] in ("smtp", "wecom") and recipients:
            override = json.dumps(recipients, ensure_ascii=True)
        db.execute(
            "INSERT OR IGNORE INTO notification_outbox"
            " (message, channel, channel_instance, idempotency, created, recipients)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (message_sequence, row["channel"], row["id"],
             f"{message_sequence}:{row['channel']}:{row['id']}", now, override),
        )
        queued += 1
    db.commit()
    return queued


def retry_delivery(db, principal, sequence):
    ensure_schema(db)
    row = db.execute(
        """SELECT o.sequence FROM notification_outbox o
           JOIN notification_messages m ON m.sequence = o.message
           WHERE o.sequence=? AND m.project=? AND m.environment=?
             AND o.state IN ('failed', 'unknown', 'retry', 'cancelled')""",
        (sequence, principal.project, principal.environment),
    ).fetchone()
    if row is None:
        raise ChannelError("delivery record not found or not retryable")
    db.execute(
        """UPDATE notification_outbox SET state='pending', next_attempt=0, claimed_until=0
           WHERE sequence=?""", (sequence,))
    db.commit()
    return {"sequence": sequence, "state": "pending"}


def list_deliveries(db, principal, *, limit=100, channel=None, state=None, event=None,
                    after=None):
    ensure_schema(db)
    limit = max(1, min(int(limit or 100), 300))
    conditions = ["m.project=?", "m.environment=?"]
    args = [principal.project, principal.environment]
    if channel is not None:
        conditions.append("o.channel=?")
        args.append(channel)
    if state is not None:
        conditions.append("o.state=?")
        args.append(state)
    if event is not None:
        conditions.append("m.event=?")
        args.append(event)
    if after is not None:
        conditions.append("m.created>=?")
        args.append(int(after))
    rows = db.execute(
        f"""SELECT o.sequence, o.message, m.event, m.title, m.task, m.candidate,
                   m.project AS project, m.environment AS environment,
                   o.created AS delivery_created, m.created AS message_created,
                   o.channel, o.state, o.attempts, o.next_attempt, o.delivered_at,
                   o.unknown_at, o.last_attempt, o.last_error, o.idempotency,
                   o.recipients AS delivery_recipients,
                   c.name AS channel_name, c.config AS channel_config
            FROM notification_outbox o
            JOIN notification_messages m ON m.sequence = o.message
            LEFT JOIN notification_channels c ON c.id = o.channel_instance
            WHERE {' AND '.join(conditions)}
            ORDER BY o.sequence DESC LIMIT ?""",
        (*args, limit),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["attempts"] = int(row["attempts"] or 0)
        item["next_attempt"] = int(row["next_attempt"] or 0)
        item["created"] = int(row["delivery_created"] or row["message_created"] or 0)
        item["last_attempt"] = int(row["last_attempt"] or 0)
        item["channel_name"] = row["channel_name"] or "已删除渠道"
        try:
            config = json.loads(row["channel_config"] or "{}")
        except ValueError:
            config = {}
        item["recipients"] = _delivery_recipients(
            row["channel"], row["delivery_recipients"], config)
        item.pop("channel_config", None)
        result.append(item)
    return result


def _delivery_recipients(channel, raw_override, config):
    if channel not in ("smtp", "wecom"):
        return _recipients_for(channel, config)
    try:
        override = json.loads(raw_override or "[]")
    except ValueError:
        override = []
    if isinstance(override, list) and override:
        return _mask_recipients([str(item) for item in override])
    return _recipients_for(channel, config)


def _recipients_for(channel, config):
    if channel == "smtp":
        return _mask_recipients(config.get("recipients"))
    if channel == "wecom":
        return _mask_recipients(config.get("recipients"))
    if channel == "webhook":
        return [_mask_url(config.get("url"))] if config.get("url") else []
    return []


def credential_reference(state, project, environment, channel, instance_id=None):
    """Reference metadata for the trusted vault (no secret material)."""
    if channel not in CHANNELS:
        raise ChannelError("unknown channel")
    path = secret_path(state, project, environment, channel, instance_id)
    try:
        info = path.stat()
        present = True
        generation_hint = info.st_mtime_ns
    except OSError:
        present, generation_hint = False, None
    slot = {"smtp": "notify_smtp", "wecom": "notify_wecom", "webhook": "notify_webhook"}[channel]
    return {"slot": slot, "configured": present, "generation_hint": generation_hint,
            "path": str(path)}


def deliveries_endpoint(db, principal, data):
    if not isinstance(data, dict):
        data = {}
    allowed = ("limit", "channel", "state", "event", "after")
    return list_deliveries(db, principal, **{key: data[key] for key in allowed if key in data})


def register_instance_endpoint(db, principal, data):
    if not isinstance(data, dict):
        raise ValueError("invalid channel instance")
    instance_id = data.get("instance_id")
    return register(db, principal, data.get("channel"), data.get("name", ""),
                    data.get("config", {}), data.get("enabled", True),
                    instance_id, create_new=instance_id is None)


def test_instance_endpoint(db, principal, data):
    if not isinstance(data, dict):
        raise ValueError("invalid test request")
    return test_send(db, principal, data.get("channel"), data.get("instance_id"))
