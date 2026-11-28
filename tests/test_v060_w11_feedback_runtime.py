"""Exercise the real isolated HTTP path with independently signed identities."""
import copy
import os
import time

import pytest
from fastapi.testclient import TestClient

from app.control_authz.proof import sign_request
from app.control_events.auth_state import load_state, save_state
from app.control_events.engine import Engine
from app.control_joint.feedback_runtime import create_isolated_feedback_app
from app.control_joint.w05_issue import feedback_submit_document
from tests.w01_isolated_principals import ensure_principals, sign_event


def runtime(tmp_path):
    root = (tmp_path / "control").resolve()
    eng = Engine.open(root, "feedback-runtime-test")
    os.chmod(root, 0o700)
    keys = ensure_principals(eng)
    state = load_state(eng.auth_path)
    state["principals"]["fixture"]["scopes"].append("feedback")
    save_state(eng.auth_path, state)
    eng.reload_auth_state()
    app = create_isolated_feedback_app(root, engine=eng,
                                       event_signer=lambda body: sign_event(eng, body, signer="w05"))
    return root, eng, keys, app


def signed_request(eng, keys, *, author="fixture", task="tsk_w01", feedback_id="fb_http",
                   key="http-idem", nonce="http-nonce"):
    payload = {"author_id": author, "feedback_id": feedback_id, "category": "bug", "body": "签名反馈"}
    doc = feedback_submit_document(principal_id=author, producer_id=author, stream_id=author + ":task",
                                   repo_id=eng.repo_id, task_id=task, app_id="base", payload=payload,
                                   idempotency_key=key, expected_revision=0)
    now = int(time.time())
    signed = sign_request(keys[author], signer_id=author, key_id=author + "-key",
                          operation="feedback.write", body=doc, declared_kind="test",
                          declared_id=author, declared_proof_ref="test-proof://http/" + author,
                          issued_at=now-5, expires_at=now+300, nonce=nonce)
    return {"signed": signed, "payload": payload}


def test_signed_feedback_http_success_replay_and_unknown_commit(tmp_path):
    root, eng, keys, app = runtime(tmp_path)
    body = signed_request(eng, keys)
    with TestClient(app) as client:
        first = client.post("/isolated/w05/feedback", json=body)
        assert first.status_code == 200, first.json()
        result = first.json()
        assert result["receipt_status"] == "verified_isolated"
        assert result["production_effective"] is False
        assert result["replayed"] is False
        assert "signature" not in first.text and "签名反馈" not in first.text
        event_id = result["event_id"]
        replay = client.post("/isolated/w05/feedback", json=body)
        assert replay.status_code == 200, replay.json()
        assert replay.json()["replayed"] is True
        assert replay.json()["event_id"] == event_id
        assert eng.store.count("events") == 1
        witness = root / "delivery" / "business-commit" / (event_id + ".json")
        witness.unlink()
        unknown = client.post("/isolated/w05/feedback", json=body)
        assert unknown.status_code == 409
        assert unknown.json()["code"] == "SIDE_EFFECT_UNKNOWN"
        assert unknown.json()["retry_allowed"] is False
        assert eng.store.count("events") == 1


def test_signed_feedback_http_rejects_wrong_actor_scope_and_transport(tmp_path):
    root, eng, keys, app = runtime(tmp_path)
    body = signed_request(eng, keys)
    tampered = copy.deepcopy(body)
    tampered["payload"]["body"] = "tampered"
    with TestClient(app) as client:
        for denied in (tampered, signed_request(eng, keys, task="tsk_other"),
                       signed_request(eng, keys, author="w05"),
                       signed_request(eng, keys, author="fixture_b")):
            reply = client.post("/isolated/w05/feedback", json=denied)
            assert reply.status_code == 403, reply.json()
        assert client.post("/isolated/w05/feedback", json={**body, "root": "/tmp/foreign"}).status_code == 422
        assert client.post("/isolated/w05/feedback", content=b"{" ).status_code == 422
        assert client.post("/isolated/w05/feedback", content=b"x"*65537).status_code == 413
        assert client.post("/api/v1/feedback", json=body).status_code == 404
        assert eng.store.count("events") == 0
        assert not (root / "delivery" / "feedback").exists()


def test_isolated_feedback_runtime_rejects_foreign_engine_and_root(tmp_path):
    root, eng, _keys, _app = runtime(tmp_path)
    other = (tmp_path / "other").resolve()
    other.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="bound to the control root"):
        create_isolated_feedback_app(other, engine=eng, event_signer=lambda body: body)
    root.chmod(0o755)
    with pytest.raises(ValueError, match="private temporary control root"):
        create_isolated_feedback_app(root, engine=eng, event_signer=lambda body: body)
