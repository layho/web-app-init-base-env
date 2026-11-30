"""W04 isolated outbox -> signed W01 intent evidence, never a run fact.

Only local low-risk claim intents are connected. All other events remain
pending until their protocol and independent authority are connected.
"""
from copy import deepcopy
import hashlib
import json
from datetime import datetime, timezone

from app.control_events.engine import Engine
from app.control_events.auth_bind import event_business_digest
from app.control_events.schema import split_request
from app.control_events.trusted_read import query_exact_event
from app.control_scheduler.errors import SchedulerError

_PRODUCER = "w04-scheduler"
_STREAM = _PRODUCER + ":task"


class SchedulerIntentPort:
    def __init__(self, engine, *, app_id, task_ids, signer):
        if (not isinstance(engine, Engine) or not engine.isolated
                or engine.production_protocol_enabled or not callable(signer)
                or not isinstance(app_id, str) or not app_id
                or not isinstance(task_ids, (set, frozenset)) or not task_ids
                or any(not isinstance(task, str) or not task for task in task_ids)):
            raise ValueError("isolated W01 engine and scoped signer required")
        self._engine = engine
        self._app = app_id
        self._tasks = frozenset(task_ids)
        self._signer = signer

    def deliver_intent(self, payload):
        """Return the server source only after verifying exact signed evidence."""
        if (not self._engine.isolated or self._engine.production_protocol_enabled
                or not isinstance(payload, dict)
                or payload.get("event_type") != "run.claimed"
                or payload.get("event_class") != "task"
                or payload.get("stage") not in {"claim", "feedback_sync", "develop"}
                or payload.get("state") != "LEASED"
                or payload.get("repo_id") != self._engine.repo_id
                or payload.get("app_id") != self._app
                or payload.get("task_id") not in self._tasks
                or payload.get("producer_id") != _PRODUCER
                or payload.get("stream_id") != _STREAM
                or type(payload.get("producer_seq")) is not int
                or payload["producer_seq"] < 1
                or type(payload.get("stream_epoch")) is not int or payload["stream_epoch"] != 1):
            return None
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                          allow_nan=False).encode()).hexdigest()
        note = "w04-intent-v1:" + digest
        body = {
            "schema_version": 2, "event_type": "scheduler.intent.recorded",
            "event_class": "evidence", "event_id": payload["event_id"],
            "repo_id": payload["repo_id"], "app_id": payload["app_id"],
            "task_id": payload["task_id"], "producer_id": _PRODUCER, "stream_id": _STREAM,
            "stream_epoch": 1, "producer_seq": payload["producer_seq"],
            "occurred_at": datetime.fromtimestamp(int(payload["occurred_at"]), timezone.utc).isoformat(),
            "idempotency_key": digest, "expected_revision": 0,
            "run_id": payload["run_id"], "evidence_ref": note, "note": note,
            "scope": {"repo": payload["repo_id"], "task_id": payload["task_id"]},
            "authorizer": _PRODUCER,
        }
        expected = event_business_digest(split_request({**body, "actor": {"id": _PRODUCER}}))
        signed = self._signer(deepcopy(body))
        if (not isinstance(signed, dict)
                or {k: v for k, v in signed.items() if k not in {"actor", "proof"}} != body
                or event_business_digest(split_request(signed)) != expected):
            return None
        result = self._engine.append(signed)
        if result.get("http") != 200:
            return None
        stored = query_exact_event(self._engine.root, event_id=body["event_id"],
                                   repo_id=body["repo_id"], app_id=body["app_id"],
                                   task_id=body["task_id"])
        if not isinstance(stored, dict):
            return None
        receipt = stored.get("read_receipt", {})
        if (receipt.get("authority") != "W01" or receipt.get("evidence") != "verified"
                or receipt.get("server_source") != "app_service"
                or stored.get("event_type") != body["event_type"]
                or event_business_digest(stored) != expected):
            return None
        return "app_service"

    def sign(self, *args, **kwargs):
        raise SchedulerError("EVIDENCE_MISSING", "general W01 scheduler event transport is not connected")

    append = sign
    query = sign
