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

SCHEMA = """
CREATE TABLE IF NOT EXISTS notification_subscriptions (
    project TEXT NOT NULL, environment TEXT NOT NULL, event TEXT NOT NULL,
    severity TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
    quiet_start INTEGER NOT NULL DEFAULT 0, quiet_end INTEGER NOT NULL DEFAULT 0,
    digest INTEGER NOT NULL DEFAULT 0, digest_hour INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project, environment, event),
    FOREIGN KEY (project, environment) REFERENCES applications(project, environment)
);
CREATE TABLE IF NOT EXISTS notification_messages (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL, environment TEXT NOT NULL, event TEXT NOT NULL,
    severity TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
    dedupe_key TEXT NOT NULL, created INTEGER NOT NULL, read INTEGER NOT NULL DEFAULT 0,
    task TEXT, candidate INTEGER, transition TEXT,
    UNIQUE (project, environment, dedupe_key),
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
    """Half-open minute window; a start greater than end wraps midnight."""
    if not start or not end or start == end:
        return False
    if start < end:
        return start <= minutes < end
    return minutes >= start or minutes < end


def enabled(db, project, environment, event, now=None):
    row = db.execute(
        """SELECT enabled, quiet_start, quiet_end, digest FROM notification_subscriptions
           WHERE project=? AND environment=? AND event=?""",
        (project, environment, event),
    ).fetchone()
    if row is None:
        # Default policy: key immediate events are on, optional nodes are off,
        # until the project explicitly configures its subscription.
        return event in MAX_TITLES
    if not row["enabled"]:
        return False
    start, end = int(row["quiet_start"] or 0), int(row["quiet_end"] or 0)
    if 0 <= start <= 1_440 and 0 <= end <= 1_440 and in_quiet_window(start, end, quiet_now(now)):
        return False
    return True


def dedupe_key(event, identity):
    """Stable key; same root cause must merge, distinct runs must not."""
    return f"{event}:{identity}"


def record(db, project, environment, event, title, body, identity, *, now=None,
           task=None, candidate=None, transition=None):
    """Record one notification; task/candidate/transition bind the event id."""
    """Insert one notification, merging the same root cause within the window."""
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
                                        f"任务 {row['task']} 完成",
                                        f"任务 {row['task']} 已完成交付",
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
            """SELECT d.state, c.task FROM macci_delivery_slots d
               JOIN macci_candidates c ON c.sequence = d.candidate
               WHERE c.project=? AND c.environment=? ORDER BY c.sequence DESC LIMIT 4""",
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


def list_messages(db, principal, before=None, limit=50):
    limit = max(1, min(int(limit or 50), 100))
    before = int(before) if isinstance(before, int) else None
    rows = db.execute(
        """SELECT sequence, event, severity, title, body, created, read, task
           FROM notification_messages
           WHERE project=? AND environment=? AND (? IS NULL OR sequence < ?)
           ORDER BY sequence DESC LIMIT ?""",
        (principal.project, principal.environment, before, before, limit),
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
        result.append(item)
    return result


def mark_read(db, principal, sequence):
    cursor = db.execute(
        """UPDATE notification_messages SET read=1
           WHERE sequence=? AND project=? AND environment=?""",
        (sequence, principal.project, principal.environment),
    )
    if cursor.rowcount != 1:
        raise ValueError("notification not found in this project")


def set_subscription(db, principal, event, enabled=True, quiet_start=0, quiet_end=0,
                     digest=0, digest_hour=9):
    if event not in EVENTS:
        raise ValueError("unknown notification event")
    if type(digest_hour) is not int or not 0 <= digest_hour <= 23:
        raise ValueError("invalid digest hour")
    db.execute(
        """INSERT INTO notification_subscriptions
           (project, environment, event, severity, enabled, quiet_start, quiet_end, digest, digest_hour)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(project, environment, event) DO UPDATE SET
           enabled=excluded.enabled, quiet_start=excluded.quiet_start,
           quiet_end=excluded.quiet_end, digest=excluded.digest,
           digest_hour=excluded.digest_hour""",
        (principal.project, principal.environment, event, severity_of(event),
         int(bool(enabled)), int(quiet_start), int(quiet_end), int(bool(digest)),
         int(digest_hour)),
    )
    return {"event": event, "enabled": bool(enabled), "digest": bool(digest)}


def list_subscriptions(db, principal):
    rows = db.execute(
        """SELECT event, enabled, quiet_start, quiet_end, digest FROM notification_subscriptions
           WHERE project=? AND environment=? ORDER BY event""",
        (principal.project, principal.environment),
    ).fetchall()
    return [{**dict(row), "enabled": bool(row["enabled"]), "digest": bool(row["digest"])}
            for row in rows]


DIGEST_EVENT = "daily_digest"
DIGEST_WINDOW = 24 * 3600


def digest_pass(db, *, now=None):
    """Daily digest by the configured local hour: digest-flagged events are
    summarised into one message per application and local day. Idempotent."""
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
