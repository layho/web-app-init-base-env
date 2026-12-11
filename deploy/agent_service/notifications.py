"""Public notification core (W11-A): real event projection, subscription,
deduplication, policy filtering and in-app storage.

Projections are read-only over the authoritative persisted sources
(executions, macci results, delivery slots, account cooldowns). Notifications
never block delivery and never re-run a task; the Web status pages remain the
source of truth. External channels (SMTP/WeCom/webhook) plug into the same
outbox in W12.

No second daemon: the projection runs inside the existing agent-service poll
tick, idempotently, bounded per tick.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9 fallback
    ZoneInfo = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS notification_subscriptions (
    project TEXT NOT NULL, environment TEXT NOT NULL, event TEXT NOT NULL,
    severity TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
    quiet_start INTEGER NOT NULL DEFAULT 0, quiet_end INTEGER NOT NULL DEFAULT 0,
    digest INTEGER NOT NULL DEFAULT 0, digest_hour INTEGER NOT NULL DEFAULT 0,
    channels TEXT NOT NULL DEFAULT '["inapp"]',
    recipients TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT 'app',
    PRIMARY KEY (project, environment, event),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS notification_messages (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL, environment TEXT NOT NULL, event TEXT NOT NULL,
    severity TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
    dedupe_key TEXT NOT NULL, created INTEGER NOT NULL, read INTEGER NOT NULL DEFAULT 0,
    task TEXT, candidate INTEGER, transition TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    cleared INTEGER NOT NULL DEFAULT 0,
    UNIQUE (project, environment, dedupe_key),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS notification_global_subscriptions (
    event TEXT PRIMARY KEY,
    severity TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    quiet_start INTEGER NOT NULL DEFAULT 0,
    quiet_end INTEGER NOT NULL DEFAULT 0,
    digest INTEGER NOT NULL DEFAULT 0,
    digest_hour INTEGER NOT NULL DEFAULT 0,
    channels TEXT NOT NULL DEFAULT '["inapp"]',
    recipients TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS notification_settings (
    project TEXT NOT NULL, environment TEXT NOT NULL,
    default_recipients TEXT NOT NULL DEFAULT '[]',
    recipient_groups TEXT NOT NULL DEFAULT '[]',
    timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    quiet_start INTEGER NOT NULL DEFAULT 0,
    quiet_end INTEGER NOT NULL DEFAULT 0,
    weekday_enabled INTEGER NOT NULL DEFAULT 1,
    weekend_enabled INTEGER NOT NULL DEFAULT 1,
    severity_normal INTEGER NOT NULL DEFAULT 1,
    severity_important INTEGER NOT NULL DEFAULT 1,
    severity_urgent INTEGER NOT NULL DEFAULT 1,
    urgent_break_quiet INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project, environment),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS notification_outbox (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    message INTEGER NOT NULL REFERENCES notification_messages(sequence),
    channel TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0, next_attempt INTEGER NOT NULL DEFAULT 0,
    claimed_until INTEGER NOT NULL DEFAULT 0, delivered_at INTEGER,
    unknown_at INTEGER, idempotency TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS notification_outbox_unique
    ON notification_outbox(message, channel);
"""

_MESSAGE_MIGRATIONS = (
    "ALTER TABLE notification_messages ADD COLUMN archived INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE notification_messages ADD COLUMN cleared INTEGER NOT NULL DEFAULT 0",
)
_SUBSCRIPTION_MIGRATIONS = (
    "ALTER TABLE notification_subscriptions ADD COLUMN channels TEXT NOT NULL DEFAULT '[\"inapp\"]'",
    "ALTER TABLE notification_subscriptions ADD COLUMN recipients TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE notification_subscriptions ADD COLUMN source TEXT NOT NULL DEFAULT 'app'",
)

EVENTS = {
    "task_claimed": {"severity": "info", "immediate": False},
    "development_complete": {"severity": "info", "immediate": False},
    "pr_ready": {"severity": "info", "immediate": False},
    "macci_passed": {"severity": "success", "immediate": True},
    "macci_failed": {"severity": "error", "immediate": True},
    "daily_digest": {"severity": "info"},
    "preview_deployed": {"severity": "success", "immediate": True},
    "awaiting_acceptance": {"severity": "warning", "immediate": True},
    "acceptance_rejected": {"severity": "error", "immediate": True},
    "main_published": {"severity": "success", "immediate": True},
    "task_completed": {"severity": "success", "immediate": True},
    "quota_exhausted": {"severity": "error", "immediate": True},
    "quota_recovered": {"severity": "info", "immediate": True},
    "agent_takeover": {"severity": "warning", "immediate": True},
    "service_anomaly": {"severity": "error", "immediate": True},
    "service_recovered": {"severity": "info", "immediate": True},
    "receipt_failed": {"severity": "error", "immediate": True},
    "stalled_no_progress": {"severity": "warning", "immediate": True},
}
MAX_TITLES = ("macci_failed", "macci_passed", "awaiting_acceptance", "main_published",
              "daily_digest",
              "task_completed", "quota_exhausted", "quota_recovered", "agent_takeover",
              "service_anomaly", "service_recovered", "receipt_failed")
MERGE_WINDOW = 900  # same root cause merges into one message within this window
BATCH_LIMIT = 64

SEVERITY_LEVEL = {"info": "normal", "success": "normal", "warning": "important",
                  "error": "urgent"}
DEFAULT_TIMEZONE = "Asia/Shanghai"

def utc_now():
    return int(time.time())


def severity_of(event):
    return EVENTS[event]["severity"]


def quiet_now(now=None):
    """Local minutes-of-day for quiet windows (0..1439).

    Windows are configured in minutes of the operator's local day and are
    evaluated in local time, so cross-midnight windows (22:00-07:00) work
    regardless of the UTC epoch used for storage.
    """
    stamp = now if now is not None else utc_now()
    local = time.localtime(stamp)
    return local.tm_hour * 60 + local.tm_min


def in_quiet_window(start, end, minutes):
    """Half-open minute window. Equal endpoints mean no window.

    Minute 0 is midnight, not an unset value. A window that ends at midnight
    is stored as end=0 and must still wrap.
    """
    if start == end:
        return False
    if start < end:
        return start <= minutes < end
    return minutes >= start or minutes < end


def ensure_schema(db):
    """Idempotent additions for databases created before V0.8.2 notification centre."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(notification_messages)").fetchall()}
    if "archived" not in columns:
        db.execute(_MESSAGE_MIGRATIONS[0])
    if "cleared" not in columns:
        db.execute(_MESSAGE_MIGRATIONS[1])
    columns = {row[1] for row in db.execute("PRAGMA table_info(notification_subscriptions)").fetchall()}
    if "channels" not in columns:
        db.execute(_SUBSCRIPTION_MIGRATIONS[0])
    if "recipients" not in columns:
        db.execute(_SUBSCRIPTION_MIGRATIONS[1])
    if "source" not in columns:
        db.execute(_SUBSCRIPTION_MIGRATIONS[2])
    db.execute("""
        CREATE TABLE IF NOT EXISTS notification_global_subscriptions (
            event TEXT PRIMARY KEY, severity TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            quiet_start INTEGER NOT NULL DEFAULT 0, quiet_end INTEGER NOT NULL DEFAULT 0,
            digest INTEGER NOT NULL DEFAULT 0, digest_hour INTEGER NOT NULL DEFAULT 0,
            channels TEXT NOT NULL DEFAULT '["inapp"]',
            recipients TEXT NOT NULL DEFAULT '[]'
        )""")
    db.execute("""
        CREATE TABLE IF NOT EXISTS notification_settings (
            project TEXT NOT NULL, environment TEXT NOT NULL,
            default_recipients TEXT NOT NULL DEFAULT '[]',
            recipient_groups TEXT NOT NULL DEFAULT '[]',
            timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
            quiet_start INTEGER NOT NULL DEFAULT 0, quiet_end INTEGER NOT NULL DEFAULT 0,
            weekday_enabled INTEGER NOT NULL DEFAULT 1,
            weekend_enabled INTEGER NOT NULL DEFAULT 1,
            severity_normal INTEGER NOT NULL DEFAULT 1,
            severity_important INTEGER NOT NULL DEFAULT 1,
            severity_urgent INTEGER NOT NULL DEFAULT 1,
            urgent_break_quiet INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (project, environment),
            FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
        )""")


def _json_list(value, fallback=None):
    fallback = [] if fallback is None else fallback
    try:
        decoded = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return fallback
    return decoded if isinstance(decoded, list) else fallback


def _settings_row(db, project, environment):
    return db.execute(
        """SELECT default_recipients, recipient_groups, timezone, quiet_start, quiet_end,
                  weekday_enabled, weekend_enabled, severity_normal, severity_important,
                  severity_urgent, urgent_break_quiet
           FROM notification_settings WHERE project=? AND environment=?""",
        (project, environment),
    ).fetchone()


def settings_for(db, project, environment):
    ensure_schema(db)
    row = _settings_row(db, project, environment)
    if row is None:
        return {"default_recipients": [], "recipient_groups": [], "timezone": DEFAULT_TIMEZONE,
                "quiet_start": 0, "quiet_end": 0, "weekday_enabled": True,
                "weekend_enabled": True, "severity_normal": True, "severity_important": True,
                "severity_urgent": True, "urgent_break_quiet": False}
    return {"default_recipients": _json_list(row["default_recipients"]),
            "recipient_groups": _json_list(row["recipient_groups"]),
            "timezone": row["timezone"] or DEFAULT_TIMEZONE,
            "quiet_start": int(row["quiet_start"] or 0),
            "quiet_end": int(row["quiet_end"] or 0),
            "weekday_enabled": bool(row["weekday_enabled"]),
            "weekend_enabled": bool(row["weekend_enabled"]),
            "severity_normal": bool(row["severity_normal"]),
            "severity_important": bool(row["severity_important"]),
            "severity_urgent": bool(row["severity_urgent"]),
            "urgent_break_quiet": bool(row["urgent_break_quiet"])}


def save_settings(db, project, environment, *, default_recipients=None, recipient_groups=None,
                  timezone=None, quiet_start=None, quiet_end=None, weekday_enabled=None,
                  weekend_enabled=None, severity_normal=None, severity_important=None,
                  severity_urgent=None, urgent_break_quiet=None):
    ensure_schema(db)
    current = settings_for(db, project, environment)
    defaults = (
        _json_list(default_recipients, current["default_recipients"]),
        _json_list(recipient_groups, current["recipient_groups"]),
        timezone if isinstance(timezone, str) and timezone.strip() else current["timezone"],
        current["quiet_start"] if quiet_start is None else int(quiet_start),
        current["quiet_end"] if quiet_end is None else int(quiet_end),
        current["weekday_enabled"] if weekday_enabled is None else bool(weekday_enabled),
        current["weekend_enabled"] if weekend_enabled is None else bool(weekend_enabled),
        current["severity_normal"] if severity_normal is None else bool(severity_normal),
        current["severity_important"] if severity_important is None else bool(severity_important),
        current["severity_urgent"] if severity_urgent is None else bool(severity_urgent),
        current["urgent_break_quiet"] if urgent_break_quiet is None else bool(urgent_break_quiet),
    )
    db.execute(
        """INSERT INTO notification_settings
           (project, environment, default_recipients, recipient_groups, timezone, quiet_start,
            quiet_end, weekday_enabled, weekend_enabled, severity_normal, severity_important,
            severity_urgent, urgent_break_quiet)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(project, environment) DO UPDATE SET
           default_recipients=excluded.default_recipients,
           recipient_groups=excluded.recipient_groups,
           timezone=excluded.timezone, quiet_start=excluded.quiet_start,
           quiet_end=excluded.quiet_end, weekday_enabled=excluded.weekday_enabled,
           weekend_enabled=excluded.weekend_enabled,
           severity_normal=excluded.severity_normal,
           severity_important=excluded.severity_important,
           severity_urgent=excluded.severity_urgent,
           urgent_break_quiet=excluded.urgent_break_quiet""",
        (project, environment, json.dumps(defaults[0], ensure_ascii=True),
         json.dumps(defaults[1], ensure_ascii=True), defaults[2], defaults[3], defaults[4],
         int(defaults[5]), int(defaults[6]), int(defaults[7]), int(defaults[8]),
         int(defaults[9]), int(defaults[10])),
    )
    return settings_for(db, project, environment)


def _minutes_in_zone(stamp, zone_name):
    try:
        if zone_name and ZoneInfo is not None:
            zone = ZoneInfo(zone_name)
            dt = datetime.fromtimestamp(stamp, zone)
            return dt.hour * 60 + dt.minute, dt.weekday(), dt
    except Exception:
        pass
    local = time.localtime(stamp)
    return local.tm_hour * 60 + local.tm_min, local.tm_wday, None


def _subscription_row(db, project, environment, event):
    row = db.execute(
        """SELECT enabled, quiet_start, quiet_end, digest, channels, recipients
           FROM notification_subscriptions
           WHERE project=? AND environment=? AND event=?""",
        (project, environment, event),
    ).fetchone()
    if row is not None:
        return {**dict(row), "source": "app"}
    row = db.execute(
        """SELECT enabled, quiet_start, quiet_end, digest, channels, recipients
           FROM notification_global_subscriptions WHERE event=?""",
        (event,),
    ).fetchone()
    if row is not None:
        return {**dict(row), "source": "global"}
    return None


def enabled(db, project, environment, event, now=None):
    ensure_schema(db)
    row = _subscription_row(db, project, environment, event)
    if row is None:
        # Default policy: key immediate events are on, optional nodes are off,
        # until the project explicitly configures its subscription.
        row = {"enabled": event in MAX_TITLES, "quiet_start": 0, "quiet_end": 0,
               "channels": ["inapp"], "recipients": [], "source": "default"}
    if not row["enabled"]:
        return False
    settings = settings_for(db, project, environment)
    if _settings_row(db, project, environment) is None:
        # No explicit project settings: quiet hours keep the legacy host-local
        # semantics. The UI still offers Asia/Shanghai as the editable default.
        settings = {**settings, "timezone": None}
    severity = severity_of(event)
    level = SEVERITY_LEVEL.get(severity, "normal")
    if level == "normal" and not settings["severity_normal"]:
        return False
    if level == "important" and not settings["severity_important"]:
        return False
    if level == "urgent" and not settings["severity_urgent"]:
        return False
    now = now if now is not None else utc_now()
    minutes, weekday, _dt = _minutes_in_zone(now, settings["timezone"])
    weekend = weekday >= 5
    if (weekend and not settings["weekend_enabled"]) or (not weekend and not settings["weekday_enabled"]):
        return False
    start = int(row["quiet_start"] or 0)
    end = int(row["quiet_end"] or 0)
    if not start and not end:
        start, end = int(settings["quiet_start"] or 0), int(settings["quiet_end"] or 0)
    urgent_override = level == "urgent" and settings["urgent_break_quiet"]
    if (0 <= start <= 1_440 and 0 <= end <= 1_440 and in_quiet_window(start, end, minutes)
            and not urgent_override):
        return False
    return True


def dedupe_key(event, identity):
    """Stable key; same root cause must merge, distinct runs must not."""
    return f"{event}:{identity}"


def record(db, project, environment, event, title, body, identity, *, now=None,
           task=None, candidate=None, transition=None):
    """Record one notification, merging the same root cause within the window."""
    if event not in EVENTS:
        raise ValueError("unknown notification event")
    if not enabled(db, project, environment, event, now=now):
        return None
    now = now or utc_now()
    key = dedupe_key(event, identity)
    existing = db.execute(
        """SELECT sequence, created FROM notification_messages
           WHERE project=? AND environment=? AND dedupe_key=?""",
        (project, environment, key),
    ).fetchone()
    if existing:
        if event in MAX_TITLES and existing["created"] >= now - MERGE_WINDOW:
            db.execute("UPDATE notification_messages SET created=? WHERE sequence=?",
                       (now, existing["sequence"]))
        # A merge never creates a new message; idempotent projection accounts
        # only for newly inserted rows.
        return None
    if candidate is not None and (type(candidate) is not int or candidate <= 0):
        raise ValueError("invalid notification candidate")
    cursor = db.execute(
        """INSERT INTO notification_messages
           (project, environment, event, severity, title, body, dedupe_key, created,
            task, candidate, transition)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (project, environment, event, severity_of(event), title[:200], body[:2000], key, now,
         (str(task)[:120] if task else None), candidate,
         (str(transition)[:40] if transition else None)),
    )
    try:
        try:
            from .notify_channels import enqueue
        except ImportError:  # top-level import in isolated tests
            from notify_channels import enqueue
        enqueue(db, cursor.lastrowid)
    except Exception:
        pass  # channel enrollment is best-effort; the in-app store is unaffected
    return cursor.lastrowid


def projection(db, project, environment, *, now=None):
    """Project one bounded batch of fresh notifications from real sources.

    Returns the number of messages recorded; failures of the projection never
    raise to the caller (notifications must not break delivery).
    """
    now = now or utc_now()
    recorded = 0
    try:
        executions = db.execute(
            """SELECT e.id, e.task, e.state, e.reason, e.agent FROM executions e
               WHERE e.project=? AND e.environment=? ORDER BY e.id DESC LIMIT 8""",
            (project, environment),
        ).fetchall()
        for row in executions:
            state = row["state"]
            if state == "leased" and row["agent"]:
                recorded += bool(record(db, project, environment, "task_claimed",
                                        f"任务 {row['task']} 已领取",
                                        f"Agent {row['agent']} 开始执行任务 {row['task']}",
                                        f"task:{row['task']}:{row['agent']}", now=now,
                                        task=row["task"], transition="claimed")) or 0
            elif state == "completed":
                recorded += bool(record(db, project, environment, "task_completed",
                                        f"任务 {row['task']} 本轮执行结束",
                                        f"任务 {row['task']} 本轮执行已结束，交付仍取决于提交、PR 和精确候选回执",
                                        f"task:{row['task']}:completed", now=now,
                                        task=row["task"], transition="completed")) or 0
            elif state == "failed" and row["reason"] == "stop_loss_same_root_cause":
                recorded += bool(record(db, project, environment, "service_anomaly",
                                        f"任务 {row['task']} 触发同根因止损",
                                        "连续同根因失败已停止机械重试，需根因诊断",
                                        f"task:{row['task']}:stop-loss", now=now,
                                        task=row["task"], transition="stop-loss")) or 0
        results = db.execute(
            """SELECT r.document, c.task FROM macci_results r
               JOIN macci_candidates c ON c.sequence = r.candidate
               WHERE c.project=? AND c.environment=? AND c.current=1
               ORDER BY r.sequence DESC LIMIT 4""",
            (project, environment),
        ).fetchall()
        for row in results:
            try:
                document = json.loads(row["document"])
            except (ValueError, TypeError):
                continue
            state = document.get("state")
            run_id = str(document.get("run_id", ""))[:32]
            task = row["task"]
            if state == "success":
                recorded += bool(record(db, project, environment, "macci_passed",
                                        f"任务 {task} 正式测试通过",
                                        "MacCI 精确候选测试通过，等待自动合并与部署",
                                        f"run:{run_id}:passed", now=now,
                                        task=task, transition="passed")) or 0
            elif state in {"failure", "error"}:
                failures = document.get("failures") or []
                signature = ",".join(sorted(f"{f.get('file','')}::{f.get('test','')}"
                                            for f in failures if isinstance(f, dict)))[:120]
                recorded += bool(record(db, project, environment, "macci_failed",
                                        f"任务 {task} 正式测试失败",
                                        f"MacCI 失败，将由责任 Agent 修复（{signature or '未解析'}）",
                                        f"run:{run_id}:{signature}", now=now,
                                        task=task, transition="failed")) or 0
        slots = db.execute(
            """SELECT p.state AS state, c.task AS task
               FROM macci_delivery_slots d
               JOIN delivery_projection p
                 ON p.project = d.project AND p.environment = d.environment
               JOIN macci_candidates c ON c.sequence = d.candidate
                 AND c.project = d.project AND c.environment = d.environment
               WHERE d.project=? AND d.environment=?
               ORDER BY c.sequence DESC LIMIT 4""",
            (project, environment),
        ).fetchall()
        for row in slots:
            state, task = row["state"], row["task"]
            if state == "preview":
                recorded += bool(record(db, project, environment, "preview_deployed",
                                        f"任务 {task} 已部署 Preview",
                                        "Preview 候选已部署，等待验收",
                                        f"slot:{task}:preview", now=now)) or 0
            elif state == "awaiting_acceptance":
                recorded += bool(record(db, project, environment, "awaiting_acceptance",
                                        f"任务 {task} 等待用户验收",
                                        "Preview 候选部署完成，请前往更新记录验收",
                                        f"slot:{task}:acceptance", now=now)) or 0
            elif state == "complete":
                recorded += bool(record(db, project, environment, "main_published",
                                        f"任务 {task} 已发布 Main",
                                        "验收通过，Main 正式发布完成",
                                        f"slot:{task}:published", now=now)) or 0
        cooldowns = db.execute(
            """SELECT DISTINCT e.project AS project, e.environment AS environment,
                   a.account AS account, c.until_epoch AS until_epoch
               FROM executor_account_cooldowns c
               JOIN agents a ON a.account = c.account
               JOIN executions e ON e.agent = a.id
               WHERE c.until_epoch > ? ORDER BY c.until_epoch DESC LIMIT 8""",
            (now,),
        ).fetchall()
        for row in cooldowns:
            recorded += bool(record(db, row["project"], row["environment"], "quota_exhausted",
                                    "模型额度耗尽",
                                    f"账户 {row['account'][:40]} 进入冷却至 "
                                    + datetime.fromtimestamp(row["until_epoch"], timezone.utc).isoformat(),
                                    f"quota:{row['account']}:{row['until_epoch']}", now=now)) or 0
    except Exception:
        # Notifications are best-effort by contract; never break the poll tick.
        return recorded
    return recorded


def sync(db, *, now=None):
    """One bounded projection pass over every registered application."""
    ensure_schema(db)
    rows = db.execute("SELECT project, environment FROM applications ORDER BY project").fetchall()
    total = 0
    for row in rows[:BATCH_LIMIT]:
        try:
            total += projection(db, row["project"], row["environment"], now=now)
        except Exception:
            continue
    return total


def _task_titles(db, project, environment, tasks):
    """Read the human source title for task hashes without mutating notifications."""
    wanted = sorted({task for task in tasks if isinstance(task, str) and task})
    if not wanted:
        return {}
    rows = db.execute(
        """SELECT task, document FROM events
           WHERE project=? AND environment=? AND task IN ({})
           ORDER BY sequence DESC""".format(",".join("?" for _ in wanted)),
        (project, environment, *wanted),
    ).fetchall()
    titles = {}
    for row in rows:
        if row["task"] in titles:
            continue
        try:
            document = json.loads(row["document"])
            payload = document.get("payload") if isinstance(document, dict) else None
            title = payload.get("title") if isinstance(payload, dict) else None
        except (ValueError, TypeError, AttributeError):
            continue
        if (isinstance(title, str) and 1 <= len(title.strip()) <= 200
                and not any(ord(char) < 32 or ord(char) == 127 for char in title.strip())
                and not title.strip().startswith("[APP-FEEDBACK ")):
            titles[row["task"]] = title.strip()
    return titles


def list_messages(db, principal, before=None, limit=50, *, after=None,
                  created_after=None, event=None, severity=None, read=None,
                  archived=None):
    ensure_schema(db)
    limit = max(1, min(int(limit or 50), 200))
    before = int(before) if isinstance(before, int) else None
    after = int(after) if isinstance(after, int) else None
    conditions = ["project=?", "environment=?", "cleared=0"]
    args = [principal.project, principal.environment]
    if before is not None:
        conditions.append("sequence < ?")
        args.append(before)
    if after is not None:
        conditions.append("sequence > ?")
        args.append(after)
    if created_after is not None:
        conditions.append("created >= ?")
        args.append(int(created_after))
    if event is not None:
        conditions.append("event = ?")
        args.append(event)
    if severity is not None:
        conditions.append("severity = ?")
        args.append(severity)
    if read is not None:
        conditions.append("read = ?")
        args.append(1 if read else 0)
    if archived is not None:
        conditions.append("archived = ?")
        args.append(1 if archived else 0)
    rows = db.execute(
        """SELECT sequence, event, severity, title, body, created, read, task, archived, cleared
           FROM notification_messages
           WHERE {} ORDER BY sequence DESC LIMIT ?""".format(" AND ".join(conditions)),
        (*args, limit),
    ).fetchall()
    titles = _task_titles(db, principal.project, principal.environment,
                          [row["task"] for row in rows])
    result = []
    for row in rows:
        item = dict(row)
        title = titles.get(row["task"])
        if title:
            hashed = row["task"]
            item["title"] = item["title"].replace(hashed, title)
            item["body"] = item["body"].replace(hashed, title)
            item["task_title"] = title
        else:
            item["task_title"] = None
        item["read"] = bool(row["read"])
        item["archived"] = bool(row["archived"])
        item["cleared"] = bool(row["cleared"])
        result.append(item)
    return result


def _ensure_delivery_schema(db):
    try:
        from .notify_channels import ensure_schema as ensure_delivery_schema
    except ImportError:  # top-level import in isolated tests
        from notify_channels import ensure_schema as ensure_delivery_schema
    ensure_delivery_schema(db)


def _day_bounds(now):
    local = time.localtime(now)
    start = now - (local.tm_hour * 3600 + local.tm_min * 60 + local.tm_sec)
    return start, start + 24 * 3600


def unread_count(db, principal):
    ensure_schema(db)
    return db.execute(
        """SELECT COUNT(*) AS total FROM notification_messages
           WHERE project=? AND environment=? AND read=0 AND cleared=0""",
        (principal.project, principal.environment),
    ).fetchone()["total"]


def today_stats(db, principal, now=None):
    ensure_schema(db)
    _ensure_delivery_schema(db)
    now = now if now is not None else utc_now()
    start, end = _day_bounds(now)
    total = db.execute(
        """SELECT COUNT(*) AS total FROM notification_messages
           WHERE project=? AND environment=? AND created>=? AND created<? AND cleared=0""",
        (principal.project, principal.environment, start, end),
    ).fetchone()["total"]
    unread = unread_count(db, principal)
    delivered = db.execute(
        """SELECT COUNT(*) AS total FROM notification_outbox o
           JOIN notification_messages m ON m.sequence = o.message
           WHERE m.project=? AND m.environment=? AND o.delivered_at>=? AND o.delivered_at<?""",
        (principal.project, principal.environment, start, end),
    ).fetchone()["total"]
    abnormal = db.execute(
        """SELECT COUNT(*) AS total FROM notification_outbox o
           JOIN notification_messages m ON m.sequence = o.message
           WHERE m.project=? AND m.environment=? AND o.state IN ('failed','unknown')
             AND ((o.last_attempt>=? AND o.last_attempt<?) OR o.last_attempt=0)""",
        (principal.project, principal.environment, start, end),
    ).fetchone()["total"]
    return {"today": total, "delivered": delivered, "abnormal": abnormal, "unread": unread}


def message_detail(db, principal, sequence):
    ensure_schema(db)
    row = db.execute(
        """SELECT sequence, event, severity, title, body, created, read, archived, cleared,
                  task, candidate, transition
           FROM notification_messages
           WHERE sequence=? AND project=? AND environment=?""",
        (sequence, principal.project, principal.environment),
    ).fetchone()
    if row is None:
        raise ValueError("notification not found in this project")
    titles = _task_titles(db, principal.project, principal.environment, [row["task"]])
    item = dict(row)
    item["read"] = bool(row["read"])
    item["archived"] = bool(row["archived"])
    item["cleared"] = bool(row["cleared"])
    item["task_title"] = titles.get(row["task"])
    item["deliveries"] = _delivery_rows(db, sequence)
    item["link"] = _message_link(row)
    return item


def _delivery_rows(db, sequence):
    _ensure_delivery_schema(db)
    rows = db.execute(
        """SELECT sequence, channel, state, attempts, next_attempt, delivered_at,
                  unknown_at, last_attempt, last_error, idempotency
           FROM notification_outbox WHERE message=? ORDER BY sequence""",
        (sequence,),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["attempts"] = int(row["attempts"] or 0)
        item["last_attempt"] = int(row["last_attempt"] or 0)
        item["next_attempt"] = int(row["next_attempt"] or 0)
        item["state"] = row["state"]
        result.append(item)
    return result


def _message_link(row):
    task = row["task"] or ""
    event = row["event"]
    if event in ("macci_passed", "macci_failed", "pr_ready", "development_complete"):
        return {"kind": "task", "label": "查看任务", "path": "#tasks"}
    if event in ("preview_deployed", "awaiting_acceptance", "acceptance_rejected", "main_published"):
        return {"kind": "release", "label": "查看更新记录", "path": "#releases"}
    if event == "receipt_failed":
        return {"kind": "log", "label": "查看系统日志", "path": "#logs"}
    if task:
        return {"kind": "task", "label": "查看任务", "path": "#tasks"}
    return None


def mark_read(db, principal, sequence):
    ensure_schema(db)
    cursor = db.execute(
        """UPDATE notification_messages SET read=1
           WHERE sequence=? AND project=? AND environment=?""",
        (sequence, principal.project, principal.environment),
    )
    if cursor.rowcount != 1:
        raise ValueError("notification not found in this project")
    return {"sequence": sequence, "read": True}


def mark_all_read(db, principal):
    ensure_schema(db)
    cursor = db.execute(
        """UPDATE notification_messages SET read=1
           WHERE project=? AND environment=? AND read=0 AND cleared=0""",
        (principal.project, principal.environment),
    )
    return {"updated": cursor.rowcount}


def archive_messages(db, principal, sequences=None, all=False):
    ensure_schema(db)
    if all:
        cursor = db.execute(
            """UPDATE notification_messages SET archived=1
               WHERE project=? AND environment=? AND cleared=0""",
            (principal.project, principal.environment),
        )
        return {"updated": cursor.rowcount}
    sequences = [int(item) for item in (sequences or [])]
    if not sequences:
        raise ValueError("no notification sequences provided")
    placeholders = ",".join("?" for _ in sequences)
    cursor = db.execute(
        f"""UPDATE notification_messages SET archived=1
            WHERE project=? AND environment=? AND sequence IN ({placeholders})""",
        (principal.project, principal.environment, *sequences),
    )
    if cursor.rowcount != len(sequences):
        raise ValueError("notification not found in this project")
    return {"updated": cursor.rowcount}


def clear_messages(db, principal, sequences=None, all=False):
    """Hide in-app messages. Outbox/audit rows are preserved by contract."""
    ensure_schema(db)
    if all:
        cursor = db.execute(
            """UPDATE notification_messages SET cleared=1
               WHERE project=? AND environment=? AND cleared=0""",
            (principal.project, principal.environment),
        )
        return {"updated": cursor.rowcount}
    sequences = [int(item) for item in (sequences or [])]
    if not sequences:
        raise ValueError("no notification sequences provided")
    placeholders = ",".join("?" for _ in sequences)
    cursor = db.execute(
        f"""UPDATE notification_messages SET cleared=1
            WHERE project=? AND environment=? AND sequence IN ({placeholders})""",
        (principal.project, principal.environment, *sequences),
    )
    if cursor.rowcount != len(sequences):
        raise ValueError("notification not found in this project")
    return {"updated": cursor.rowcount}


def archive_endpoint(db, principal, data):
    if not isinstance(data, dict):
        data = {}
    return archive_messages(db, principal, sequences=data.get("sequences"),
                            all=bool(data.get("all")))


def clear_endpoint(db, principal, data):
    if not isinstance(data, dict):
        data = {}
    return clear_messages(db, principal, sequences=data.get("sequences"),
                          all=bool(data.get("all")))


def _channels_arg(channels):
    if channels is None:
        # Backward compatibility: a subscription created without an explicit
        # channel list keeps receiving on every enabled configured channel.
        return ["inapp", "smtp", "wecom", "webhook"]
    if isinstance(channels, str):
        channels = _json_list(channels, ["inapp"])
    return [str(item) for item in channels if str(item) in ("inapp", "smtp", "wecom", "webhook")] or ["inapp"]


def set_subscription(db, principal, event, enabled=True, quiet_start=0, quiet_end=0,
                     digest=0, digest_hour=9, channels=None, recipients=None):
    ensure_schema(db)
    if event not in EVENTS:
        raise ValueError("unknown notification event")
    if type(digest_hour) is not int or not 0 <= digest_hour <= 23:
        raise ValueError("invalid digest hour")
    recipients = _json_list(recipients, [])
    if not all(isinstance(item, str) and item for item in recipients):
        raise ValueError("invalid recipients")
    channels = _channels_arg(channels)
    db.execute(
        """INSERT INTO notification_subscriptions
           (project, environment, event, severity, enabled, quiet_start, quiet_end, digest,
            digest_hour, channels, recipients, source)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'app')
           ON CONFLICT(project, environment, event) DO UPDATE SET
           enabled=excluded.enabled, quiet_start=excluded.quiet_start,
           quiet_end=excluded.quiet_end, digest=excluded.digest,
           digest_hour=excluded.digest_hour, channels=excluded.channels,
           recipients=excluded.recipients, source='app'""",
        (principal.project, principal.environment, event, severity_of(event),
         int(bool(enabled)), int(quiet_start), int(quiet_end), int(bool(digest)),
         int(digest_hour), json.dumps(channels, ensure_ascii=True),
         json.dumps(recipients, ensure_ascii=True)),
    )
    return {"event": event, "enabled": bool(enabled), "digest": bool(digest),
            "channels": channels, "recipients": recipients}


def delete_subscription(db, principal, event):
    ensure_schema(db)
    cursor = db.execute(
        """DELETE FROM notification_subscriptions
           WHERE project=? AND environment=? AND event=?""",
        (principal.project, principal.environment, event),
    )
    if cursor.rowcount != 1:
        raise ValueError("app subscription not found")
    return {"deleted": event}


def reset_subscriptions(db, principal):
    ensure_schema(db)
    cursor = db.execute(
        """DELETE FROM notification_subscriptions WHERE project=? AND environment=?""",
        (principal.project, principal.environment),
    )
    return {"deleted": cursor.rowcount}


def set_global_subscription(db, event, enabled=True, quiet_start=0, quiet_end=0,
                            digest=0, digest_hour=9, channels=None, recipients=None):
    ensure_schema(db)
    if event not in EVENTS:
        raise ValueError("unknown notification event")
    if type(digest_hour) is not int or not 0 <= digest_hour <= 23:
        raise ValueError("invalid digest hour")
    channels = _channels_arg(channels)
    recipients = _json_list(recipients, [])
    db.execute(
        """INSERT INTO notification_global_subscriptions
           (event, severity, enabled, quiet_start, quiet_end, digest, digest_hour, channels, recipients)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(event) DO UPDATE SET
           enabled=excluded.enabled, quiet_start=excluded.quiet_start,
           quiet_end=excluded.quiet_end, digest=excluded.digest,
           digest_hour=excluded.digest_hour, channels=excluded.channels,
           recipients=excluded.recipients""",
        (event, severity_of(event), int(bool(enabled)), int(quiet_start), int(quiet_end),
         int(bool(digest)), int(digest_hour), json.dumps(channels, ensure_ascii=True),
         json.dumps(recipients, ensure_ascii=True)),
    )
    return {"event": event, "enabled": bool(enabled), "digest": bool(digest),
            "channels": channels, "recipients": recipients}


def list_global_subscriptions(db):
    ensure_schema(db)
    rows = db.execute(
        """SELECT event, enabled, quiet_start, quiet_end, digest, digest_hour, channels, recipients
           FROM notification_global_subscriptions ORDER BY event""").fetchall()
    return [_subscription_item(dict(row), "global") for row in rows]


def _subscription_item(row, source):
    return {"event": row["event"], "enabled": bool(row["enabled"]),
            "quiet_start": int(row["quiet_start"] or 0), "quiet_end": int(row["quiet_end"] or 0),
            "digest": bool(row["digest"]), "digest_hour": int(row["digest_hour"] or 0),
            "channels": _json_list(row.get("channels"), ["inapp"]),
            "recipients": _json_list(row.get("recipients"), []),
            "severity": severity_of(row["event"]), "source": source}


def list_subscriptions(db, principal):
    ensure_schema(db)
    app_rows = db.execute(
        """SELECT event, enabled, quiet_start, quiet_end, digest, digest_hour, channels, recipients
           FROM notification_subscriptions
           WHERE project=? AND environment=? ORDER BY event""",
        (principal.project, principal.environment),
    ).fetchall()
    by_event = {row["event"]: _subscription_item(dict(row), "app") for row in app_rows}
    global_rows = db.execute(
        """SELECT event, enabled, quiet_start, quiet_end, digest, digest_hour, channels, recipients
           FROM notification_global_subscriptions ORDER BY event""").fetchall()
    globals_by_event = {row["event"]: _subscription_item(dict(row), "global") for row in global_rows}
    result = []
    for event in EVENTS:
        if event in by_event:
            result.append(by_event[event])
        elif event in globals_by_event:
            result.append(globals_by_event[event])
        else:
            result.append({"event": event, "enabled": event in MAX_TITLES,
                           "quiet_start": 0, "quiet_end": 0, "digest": False,
                           "digest_hour": 9, "channels": ["inapp"], "recipients": [],
                           "severity": severity_of(event), "source": "default"})
    return result

DIGEST_EVENT = "daily_digest"
DIGEST_WINDOW = 24 * 3600


def digest_pass(db, *, now=None):
    """Daily digest by the configured local hour: digest-flagged events are
    summarised into one message per application and local day. Idempotent."""
    ensure_schema(db)
    now = now if now is not None else utc_now()
    local = time.localtime(now)
    hour = local.tm_hour
    day_start = int(now - (local.tm_hour * 3600 + local.tm_min * 60 + local.tm_sec))
    applications = db.execute(
        """SELECT DISTINCT project, environment FROM notification_subscriptions
           WHERE digest=1 AND enabled=1 ORDER BY project""").fetchall()
    recorded = 0
    for row in applications:
        project, environment = row["project"], row["environment"]
        hour_row = db.execute(
            """SELECT digest_hour FROM notification_subscriptions
               WHERE project=? AND environment=? AND digest=1 AND enabled=1
               ORDER BY digest_hour LIMIT 1""", (project, environment)).fetchone()
        if hour_row is None or int(hour_row["digest_hour"]) != hour:
            continue
        events = [item["event"] for item in db.execute(
            """SELECT event FROM notification_subscriptions
               WHERE project=? AND environment=? AND digest=1 AND enabled=1""",
            (project, environment)).fetchall()]
        placeholders = ",".join("?" for _ in events)
        pending = db.execute(
            f"""SELECT COUNT(*) AS total FROM notification_messages
                WHERE project=? AND environment=? AND created>=? AND event IN ({placeholders})""",
            (project, environment, day_start - DIGEST_WINDOW, *events)).fetchone()["total"]
        if not pending:
            continue
        key = f"digest:{time.strftime('%Y-%m-%d', local)}"
        if db.execute(
                """SELECT 1 FROM notification_messages
                   WHERE project=? AND environment=? AND dedupe_key=?""",
                (project, environment, key)).fetchone():
            continue
        titles = db.execute(
            f"""SELECT title FROM notification_messages
                WHERE project=? AND environment=? AND created>=? AND event IN ({placeholders})
                ORDER BY sequence DESC LIMIT 5""",
            (project, environment, day_start - DIGEST_WINDOW, *events)).fetchall()
        body = f"过去 24 小时共 {pending} 条事件。最近： " + "；".join(item["title"] for item in titles)
        recorded += bool(record(db, project, environment, DIGEST_EVENT,
                                "每日通知摘要", body, key, now=now,
                                transition="digest")) or 0
    return recorded


def query_messages(db, principal, data):
    """POST /v1/notifications/query filter projection."""
    if not isinstance(data, dict):
        data = {}
    allowed = ("before", "after", "created_after", "limit", "event", "severity",
               "read", "archived")
    return list_messages(db, principal, **{key: data[key] for key in allowed if key in data})


def stats_endpoint(db, principal, data=None):
    return today_stats(db, principal)


def settings_endpoint(db, principal):
    return settings_for(db, principal.project, principal.environment)


def put_settings(db, principal, data):
    if not isinstance(data, dict):
        raise ValueError("invalid settings")
    allowed = ("default_recipients", "recipient_groups", "timezone", "quiet_start",
               "quiet_end", "weekday_enabled", "weekend_enabled", "severity_normal",
               "severity_important", "severity_urgent", "urgent_break_quiet")
    return save_settings(db, principal.project, principal.environment,
                         **{key: data[key] for key in allowed if key in data})


def put_subscription_rule(db, principal, data):
    if not isinstance(data, dict):
        raise ValueError("invalid subscription rule")
    allowed = ("event", "enabled", "quiet_start", "quiet_end", "digest", "digest_hour",
               "channels", "recipients")
    payload = {key: data[key] for key in allowed if key in data}
    if "event" not in payload:
        raise ValueError("subscription event is required")
    return set_subscription(db, principal, **payload)
