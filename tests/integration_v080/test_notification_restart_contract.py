"""Persist provider-unknown and cancellation states across separate processes."""
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
DRIVER = """
from pathlib import Path
import sys
from deploy.agent_service import notifications as notifications
from deploy.agent_service import notify_channels as channels
from deploy.agent_service.store import Principal, Store

state = Path(sys.argv[1])
store = Store(state / "outbox.sqlite")
app = Principal("c-notify", "preview")
config = {"recipients": ["fixture-recipient"]}
if sys.argv[2] == "send":
    store.initialize("isolated-c", "c" * 43, extensions=notifications.SCHEMA + channels.SCHEMA)

    def provider(secret, recipients, title, body):
        assert secret == "synthetic-generation-1"
        assert recipients == config["recipients"]
        raise channels.AmbiguousDelivery("fixture response dropped after send")

    channels.wecom_send = provider
    with store.transaction() as db:
        db.execute("INSERT INTO projects (id, repository) VALUES ('c-notify', 'example/notify')")
        db.execute("INSERT INTO applications (project, environment) VALUES ('c-notify', 'preview')")
        channels.register(db, app, "wecom", "fixture", config)
        channels.write_secret(state, app.project, app.environment, "wecom",
                              "synthetic-generation-1", db=db)
        notifications.set_subscription(db, app, "macci_failed", enabled=True)
        first = notifications.record(db, app.project, app.environment, "macci_failed",
                                     "fixture", "fixture", "run:sent")
        channels.enqueue(db, first)
        assert [result for _, result in channels.process_outbox(db, state)] == ["unknown"]
        second = notifications.record(db, app.project, app.environment, "macci_failed",
                                      "fixture", "fixture", "run:cancel")
        channels.enqueue(db, second)
        channels.enqueue(db, second)
else:
    def provider(*args):
        raise AssertionError("unknown or cancelled notification unexpectedly sent")

    channels.wecom_send = provider
    with store.transaction() as db:
        channels.write_secret(state, app.project, app.environment, "wecom",
                              "synthetic-generation-2", db=db)
        assert channels.read_secret(state, app.project, app.environment, "wecom") == "synthetic-generation-2"
        channels.register(db, app, "wecom", "fixture", config, enabled=False)
        assert channels.process_outbox(db, state) == []
        rows = db.execute(
            "SELECT state, unknown_at FROM notification_outbox ORDER BY sequence"
        ).fetchall()
        assert [row["state"] for row in rows] == ["unknown", "cancelled"]
        assert rows[0]["unknown_at"] is not None
"""


def test_restart_does_not_resend_unknown_or_cancelled_notifications(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C.UTF-8",
           "NOTIFY_STATE_DIR": str(tmp_path)}
    for phase in ("send", "restart"):
        result = subprocess.run([sys.executable, "-B", "-c", DRIVER, str(tmp_path), phase],
                                cwd=ROOT, env=env, capture_output=True, text=True, timeout=15)
        assert result.returncode == 0, f"{phase}: {result.stdout}{result.stderr}"
