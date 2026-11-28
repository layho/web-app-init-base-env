import copy
import hashlib
import json
import sqlite3
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from app.control_authz.canonical import idempotency_digest
from app.control_authz.proof import sign_request, checked_message
from app.control_events.auth_bind import document_for_event
from app.control_events.trusted_read import _verdict


class RealReceiptTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self.payload = dict(event_id='evt_real', schema_version=2, event_type='delivery.intent.recorded',
                            event_class='evidence', repo_id='repo', app_id='base', producer_id='w05',
                            stream_id='w05:task', stream_epoch=1, producer_seq=1, occurred_at='2026-11-28T00:00:00Z',
                            idempotency_key='b'*64, expected_revision=0, task_id='tsk_w01', run_id='run_1',
                            note='w05-intent-v1:'+'a'*64, evidence_ref='w05-intent-v1:'+'a'*64,
                            trusted_source='app_service')
        self.record = dict(principal_id='w05', kind='app_service', repo_id='repo', app_id='base',
                           producer_id='w05', stream_id='w05:task', key_id='w05-key',
                           public_key=self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex(),
                           test_identity=True, scopes=['event.append','delivery.intent','task:tsk_w01'])
        self.digest = hashlib.sha256(json.dumps(self.payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('CREATE TABLE consumed_nonces (slot TEXT PRIMARY KEY, principal_id TEXT, payload_hash TEXT, operation TEXT)')
        slot = idempotency_digest(principal_id='w05', kind='nonce', repo_id='repo', app_id='base',
                                  producer_id='w05', stream_id='w05:task', task_id='', credential_scope='', phase='',
                                  object_id='', operation='nonce', idempotency_key='nonce', target_app_id='')
        self.conn.execute('INSERT INTO consumed_nonces VALUES (?,?,?,?)', (slot,'w05',self.digest,'event.append'))
        self.row = self.sign()

    def sign(self, kind='test', ref='test-proof://w05'):
        doc = document_for_event(self.payload, operation='event.append', authorizer='w05', path='/api/v1/control/events')
        signed = sign_request(self.key, signer_id='w05', key_id='w05-key', operation='event.append', body=doc,
                              declared_kind=kind, declared_id='w05', declared_proof_ref=ref,
                              issued_at=100, expires_at=200, nonce='nonce')
        message = checked_message('event.append', signed, signed['proof'])
        return {'authority_json': json.dumps({'signature': signed['proof']['signature'], 'message_hex': message.hex()})}

    def verify(self, *, row=None, payload=None, record=None):
        return _verdict(self.conn, self.row if row is None else row,
                        self.payload if payload is None else payload,
                        {'w05': self.record if record is None else record}, self.digest)

    def test_real_receipt(self):
        self.assertEqual(self.verify(), ('app_service', True))

    def test_tampered_payload(self):
        self.assertIsNone(self.verify(payload={**self.payload,'note':'w05-intent-v1:'+'c'*64}))

    def test_nonce_missing_or_wrong(self):
        self.conn.execute("UPDATE consumed_nonces SET payload_hash='wrong'")
        self.assertIsNone(self.verify())
        self.conn.execute('DELETE FROM consumed_nonces')
        self.assertIsNone(self.verify())

    def test_registry_corruption(self):
        for patch in ({'test_identity':False}, {'test_identity':'true'}, {'principal_id':'other'},
                      {'scopes':['delivery.intent','task:tsk_w01']},
                      {'scopes':{'event.append':False,'delivery.intent':False,'task:tsk_w01':False}},
                      {'scopes':1}, {'kind':[]}):
            with self.subTest(patch=patch):
                self.assertIsNone(self.verify(record={**self.record, **patch}))

    def test_signed_nonisolated_actor(self):
        for kind, ref in (('agent','test-proof://w05'), ('test','real-proof://w05')):
            with self.subTest(kind=kind, ref=ref):
                self.assertIsNone(self.verify(row=self.sign(kind, ref)))

    def test_wrong_signature(self):
        authority = json.loads(self.row['authority_json'])
        authority['signature'] = '00'*64
        self.assertIsNone(self.verify(row={'authority_json':json.dumps(authority)}))
