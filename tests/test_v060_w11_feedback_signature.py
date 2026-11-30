import copy
import time
import unittest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from app.control_authz.service import AuthzService
from app.control_authz.principal import PrincipalRegistry
from app.control_authz.proof import sign_request
from app.control_joint.w05_issue import feedback_submit_document, verify_feedback_submit_proof


class FeedbackSignatureTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self.authz = AuthzService(registry=PrincipalRegistry(isolated=True), isolated=True, policy_revision=1)
        self.scope = {"repo": "repo", "task_id": "tsk_w01", "app_id": "base"}
        self.payload = {"author_id": "fixture", "feedback_id": "fb_1", "category": "bug", "body": "实际反馈"}
        self.state = {"policy": {"revision": 1}, "principals": {"fixture": {
            "principal_id": "fixture", "kind": "agent", "repo_id": "repo", "app_id": "base",
            "producer_id": "fixture", "stream_id": "fixture:task", "scopes": ["feedback", "task:tsk_w01"],
            "key_id": "fixture-key", "public_key": self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex(),
            "test_identity": True}}, "nonces": {}, "revoked_signers": []}

    def sign(self, payload=None, scope=None, revision=0, key="idem", expired=False):
        payload = self.payload if payload is None else payload
        scope = self.scope if scope is None else scope
        doc = feedback_submit_document(principal_id="fixture", producer_id="fixture", stream_id="fixture:task",
            repo_id=scope["repo"], task_id=scope["task_id"], app_id=scope.get("app_id", "base"),
            payload=payload, idempotency_key=key, expected_revision=revision)
        now = int(time.time())
        return sign_request(self.key, signer_id="fixture", key_id="fixture-key", operation="feedback.write", body=doc,
            declared_kind="test", declared_id="fixture", declared_proof_ref="test-proof://fixture",
            issued_at=now-100, expires_at=now-1 if expired else now+100, nonce="nonce")

    def verify(self, signed, **changes):
        args = dict(repo_id="repo", signed=signed, scope=self.scope, payload=self.payload,
                    idempotency_key="idem", expected_revision=0)
        return verify_feedback_submit_proof(self.authz, self.state, **{**args, **changes})

    def test_valid_unicode_feedback(self):
        signed = self.sign()
        found = self.verify(signed)
        self.assertEqual(found["principal_id"], "fixture")
        self.assertEqual(found["authorization_digest"], signed["proof"]["payload_hash"])
        self.assertEqual(self.verify(signed), found)
        self.assertEqual(self.state["nonces"], {})

    def test_every_payload_field_bound(self):
        signed = self.sign()
        for field in self.payload:
            with self.subTest(field=field):
                self.assertIsNone(self.verify(signed, payload={**self.payload, field: "changed"}))

    def test_foreign_scope_even_with_valid_signature(self):
        for field in self.scope:
            with self.subTest(field=field):
                scope = {**self.scope, field: "foreign"}
                self.assertIsNone(self.verify(self.sign(scope=scope), scope=scope))

    def test_other_author_even_with_valid_signature(self):
        payload = {**self.payload, "author_id": "other"}
        self.assertIsNone(self.verify(self.sign(payload), payload=payload))

    def test_key_revision_bound(self):
        signed = self.sign()
        self.assertIsNone(self.verify(signed, idempotency_key="other"))
        self.assertIsNone(self.verify(signed, expected_revision=1))

    def test_revocation_role_and_expiry(self):
        signed = self.sign()
        self.assertIsNone(self.verify(self.sign(expired=True)))
        self.state["revoked_signers"].append("fixture")
        self.assertIsNone(self.verify(signed))
        self.state["revoked_signers"].clear()
        self.state["principals"]["fixture"]["kind"] = "app_service"
        self.assertIsNone(self.verify(signed))

    def test_invalid_scope_shape(self):
        signed = self.sign()
        for scope in (None, [], {**self.scope, "chain_id": "unbound"}):
            with self.subTest(scope=scope):
                self.assertIsNone(self.verify(signed, scope=scope))

    def test_signed_invalid_payload_rejected(self):
        for payload in ({**self.payload, "body": {"unexpected": 1}}, {**self.payload, "category": 1},
                        {**self.payload, "extra": "unsigned-schema"}, {**self.payload, "feedback_id": "../other"}):
            with self.subTest(payload=payload):
                # Construct signatures with the legacy canonical format independently
                # of the new validation gate, using the same underlying W02 document.
                from app.control_events.auth_bind import _document
                import json, hashlib
                doc = _document(operation="feedback.write", authorizer="fixture", repo_id="repo",
                    producer_id="fixture", stream_id="fixture:task", task_id="tsk_w01", app_id="base", object_id=payload["feedback_id"],
                    phase="feedback.submit", candidate_id="", head="", base="", merge="", tree="", idempotency_key="idem",
                    expected_revision=0, run_id="", method="POST", path="/isolated/w05/feedback")
                doc["action"] = "feedback.submit"
                doc["result"] = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
                now = int(time.time())
                signed = sign_request(self.key, signer_id="fixture", key_id="fixture-key", operation="feedback.write", body=doc,
                    declared_kind="test", declared_id="fixture", declared_proof_ref="test-proof://fixture",
                    issued_at=now-1, expires_at=now+100, nonce="nonce")
                self.assertIsNone(self.verify(signed, payload=payload))
