"""Real W04 scheduler to W02 durable lease integration, no effect doubles."""
import secrets

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app.control_authz.proof import sign_request
from app.control_identity.service import ControlIdentityService
from app.control_joint.w04_lease_port import IsolatedLeasePort, PendingEventPort
from app.control_scheduler.errors import SchedulerError
from app.control_scheduler.scheduler import Scheduler

REPO = "layho/web-app-init-base-env"
TASK = "tsk_w04"
APP = "base"
PRINCIPAL = "w04-scheduler"
VERSION = "0.6.0"


def setup(tmp_path, *, repo_id=REPO, events=None):
    identity = ControlIdentityService(tmp_path / "identity", isolated=True, clock=lambda: 1700000000)
    private = Ed25519PrivateKey.generate()
    identity.register_principal(principal_id=PRINCIPAL, kind="agent", key_id="scheduler-key",
        public_key_hex=private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex(),
        test_identity=True, repo_id=repo_id, app_id=APP, producer_id=PRINCIPAL,
        stream_id=PRINCIPAL + ":task", task_ids=[TASK], scopes=["run"])
    def signer(operation, body):
        return sign_request(private, signer_id=PRINCIPAL, key_id="scheduler-key",
            operation=operation, body=body, declared_kind="test", declared_id=PRINCIPAL,
            declared_proof_ref="test-proof://w04/lease", issued_at=1699999995,
            expires_at=1700000300, nonce=secrets.token_hex(16))
    port = IsolatedLeasePort(identity, repo_id=repo_id, app_id=APP, task_ids={TASK}, signer=signer)
    (tmp_path / "scheduler").mkdir(mode=0o700)
    scheduler = Scheduler(tmp_path / "scheduler", port, events or PendingEventPort(),
                          repo_id=repo_id, clock=lambda: 1700000000,
                          event_authority="app_service" if events is not None else "agent")
    scheduler.open_version(VERSION, baseline="a"*40)
    scheduler.open_task(task_id=TASK, version=VERSION, app_id=APP, worktree="wt/w04")
    return identity, port, scheduler


def test_real_task_lease_and_replay_boundary(tmp_path):
    identity, port, scheduler = setup(tmp_path)
    claimed = scheduler.claim_next(version=VERSION, phase="claim", caller={"task_id": TASK})
    assert claimed["claimed"] is True
    assert claimed["state"] == "LEASED"
    assert claimed["production_wired"] is False
    run_id = claimed["run_id"]
    assert identity.store.read()["runs"][run_id]["state"] == "LEASED"
    duplicate = scheduler.claim_next(version=VERSION, phase="claim", caller={"task_id": TASK})
    assert duplicate["claimed"] is False
    caller = {"lease_token": claimed["lease_token"], "lease_generation": claimed["lease_generation"],
              "expected_revision": claimed["revision"]}
    with pytest.raises(SchedulerError):
        scheduler.start(round_id=claimed["round_id"], caller={**caller, "lease_token": "wrong-token"})
    assert identity.store.read()["runs"][run_id]["state"] == "LEASED"
    started = scheduler.start(round_id=claimed["round_id"], caller=caller)
    assert started["state"] == "RUNNING"
    done = scheduler.complete(round_id=claimed["round_id"],
                              caller={**caller, "expected_revision": started["revision"]},
                              result="SUCCEEDED", evidence_ref="evid-local-claim")
    assert done["state"] == "SUCCEEDED"
    assert identity.store.read()["runs"][run_id]["state"] == "SUCCEEDED"
    assert done["macci_proof"] is False
    assert done["production_enabled"] is False
    # The disconnected W01 port must keep the event intent pending.
    with scheduler._write() as db:
        rows = db.execute("SELECT status FROM event_intents").fetchall()
        assert rows and all(row["status"] == "PENDING" for row in rows)


def test_real_candidate_binding_and_unconnected_phases(tmp_path):
    identity, port, scheduler = setup(tmp_path)
    chain = scheduler.register_chain(chain_id="chain-w04", task_id=TASK, pr_line="pr-w04",
        files=["app/core.py"], worktree="wt/w04", head="a"*40, base="b"*40,
        merge="c"*40, tree="d"*40)
    record = identity.store.read()["candidates"][chain["candidate_id"]]
    assert record["head"] == "a"*40 and record["tree"] == "d"*40
    with pytest.raises(SchedulerError):
        port.register_candidate(repo="other/repo", task=TASK, head="a"*40, base="b"*40,
                                merge="c"*40, tree="d"*40)
    for phase in ("test", "preview_merge", "deploy", "accept", "publish"):
        with pytest.raises(SchedulerError):
            port.sign("run.claim", {"operation": "run.claim", "phase": phase, "repo_id": REPO,
                      "app_id": APP, "task_id": TASK, "authorizer": PRINCIPAL,
                      "producer_id": PRINCIPAL, "stream_id": PRINCIPAL + ":task"})
    with pytest.raises(SchedulerError):
        port.verified_record("test", candidate_id=chain["candidate_id"])
    with pytest.raises(SchedulerError):
        port.trusted_fence("run_other", fenced=True, effect_known=True)
    assert identity.store.read()["runs"] == {}


def test_real_scheduler_outbox_signed_w01_receipt_and_recovery(tmp_path):
    import json
    import time
    from app.control_events.engine import Engine
    from app.control_events.auth_state import save_state
    from app.control_events.auth_bind import document_for_event
    from app.control_events.trusted_read import query_exact_event
    from app.control_joint.w04_event_port import SchedulerIntentPort

    eng = Engine.open(tmp_path / "events", "scheduler-event-test")
    event_key = Ed25519PrivateKey.generate()
    principal = {"principal_id": PRINCIPAL, "kind": "app_service", "repo_id": eng.repo_id,
                 "app_id": APP, "producer_id": PRINCIPAL, "stream_id": PRINCIPAL + ":task",
                 "key_id": "event-key", "public_key": event_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex(),
                 "test_identity": True, "scopes": ["event.append", "scheduler.intent", "task:" + TASK]}
    save_state(eng.auth_path, {"policy": {"revision": 1}, "principals": {PRINCIPAL: principal},
                              "nonces": {}, "revoked_signers": []})
    eng.reload_auth_state()

    def signer(body):
        doc = document_for_event(body, operation="event.append", authorizer=PRINCIPAL,
                                 path="/api/v1/control/events")
        now = int(time.time())
        envelope = sign_request(event_key, signer_id=PRINCIPAL, key_id="event-key",
            operation="event.append", body=doc, declared_kind="test", declared_id=PRINCIPAL,
            declared_proof_ref="test-proof://w04/event", issued_at=now-5, expires_at=now+300,
            nonce=secrets.token_hex(16))
        return {**body, "actor": envelope["actor"], "proof": envelope["proof"]}

    events = SchedulerIntentPort(eng, app_id=APP, task_ids={TASK}, signer=signer)
    identity, port, scheduler = setup(tmp_path, repo_id=eng.repo_id, events=events)
    scheduler.register_chain(chain_id="chain-w04", task_id=TASK, pr_line="pr-w04",
                             files=["app/core.py"], worktree="wt/w04")
    scheduler.bind_candidate("chain-w04", head="a"*40, base="b"*40, merge="c"*40, tree="d"*40)
    claimed = scheduler.claim_next(version=VERSION, phase="claim", caller={"task_id": TASK})
    assert claimed["claimed"] is True
    with scheduler._write() as db:
        pending_candidate = db.execute("SELECT * FROM event_intents WHERE stream_id=?",
                                       (PRINCIPAL + ":candidate",)).fetchone()
        assert pending_candidate["status"] == "PENDING"
        row = db.execute("SELECT * FROM event_intents WHERE stream_id=?", (PRINCIPAL + ":task",)).fetchone()
        payload = json.loads(row["payload_json"])
        assert row["status"] == "DELIVERED"
        db.execute("UPDATE event_intents SET status='PENDING' WHERE event_id=?", (row["event_id"],))
    verified = query_exact_event(eng.root, event_id=payload["event_id"], repo_id=eng.repo_id,
                                 app_id=APP, task_id=TASK)
    assert verified["read_receipt"]["evidence"] == "verified"
    assert verified["event_type"] == "scheduler.intent.recorded"
    assert eng.fact("task:" + claimed["run_id"]) is None
    assert eng.store.count("events") == 1
    assert events.deliver_intent({**payload, "task_id": "foreign"}) is None
    assert events.deliver_intent({**payload, "stage": "publish"}) is None
    restarted = Scheduler(tmp_path / "scheduler", port, events, repo_id=eng.repo_id,
                          event_authority="app_service", clock=lambda: 1700000000)
    assert restarted._flush_events() == {"delivered": [payload["event_id"]], "rejected": [],
                                         "pending": [pending_candidate["event_id"]]}
    assert eng.store.count("events") == 1


def test_w04_inspects_only_registered_signed_test_report_without_granting_test_phase(tmp_path):
    from tests.test_v060_w01_events import engine, report

    eng = engine(tmp_path)
    identity, port, scheduler = setup(tmp_path, repo_id=eng.repo_id)
    binding = dict(head="a"*40, base="b"*40, merge="c"*40, tree="d"*40)
    registered = port.register_candidate(repo=eng.repo_id, task=TASK, **binding)
    # The W01 fixture MacCI is scoped to tsk_w01, not this W04 task.
    run_id = "be"*16
    signed = report(eng, run_id, outcome="success", phase="passed", candidate_id=registered)
    verdict = port.inspect_test_report(eng, signed, task_id=TASK, run_id=run_id, **binding)
    assert verdict["report_verified"] is False
    assert verdict["macci_proof"] is False
    with pytest.raises(SchedulerError) as stale:
        port.inspect_test_report(eng, signed, task_id=TASK, run_id=run_id,
                                 **{**binding, "tree": "e"*40})
    assert stale.value.code == "CANDIDATE_STALE"
    with pytest.raises(SchedulerError):
        port.verified_record("test", candidate_id=registered)
