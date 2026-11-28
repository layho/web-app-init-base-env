"""W01 nonce transaction boundary using real W02 signatures and SQLite."""
import sqlite3
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from app.control_authz import AuthzService, PrincipalRegistry
from app.control_authz.proof import sign_request
from app.control_events.auth_bind import document_for_event
from app.control_events.engine import Engine
from app.control_events.errors import ControlError


class NonceTransactionTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('CREATE TABLE consumed_nonces (slot TEXT PRIMARY KEY, principal_id TEXT, expires_at INTEGER, payload_hash TEXT, operation TEXT)')
        self.conn.execute('CREATE TABLE business_rows (id TEXT PRIMARY KEY)')
        key = Ed25519PrivateKey.generate()
        self.eng = Engine.__new__(Engine)
        self.eng.authz = AuthzService(registry=PrincipalRegistry(isolated=True), isolated=True, policy_revision=1)
        record = dict(principal_id='w05', kind='app_service', repo_id='repo', app_id='base',
                      producer_id='w05', stream_id='w05:task', key_id='w05-key',
                      public_key=key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex(),
                      test_identity=True, scopes=['event.append','delivery.intent','task:tsk_w01'])
        self.eng.auth_state = dict(policy={'revision':1}, principals={'w05':record}, nonces={}, revoked_signers=[])
        event = dict(event_id='evt_nonce', schema_version=2, event_type='delivery.intent.recorded',
                     event_class='evidence', repo_id='repo', app_id='base', producer_id='w05', stream_id='w05:task',
                     stream_epoch=1, producer_seq=1, occurred_at='2026-11-28T00:00:00Z',
                     idempotency_key='b'*64, expected_revision=0, task_id='tsk_w01', run_id='run_1',
                     evidence_ref='w05-intent-v1:'+'a'*64, note='w05-intent-v1:'+'a'*64)
        doc = document_for_event(event, operation='event.append', authorizer='w05', path='/api/v1/control/events')
        self.signed = sign_request(key, signer_id='w05', key_id='w05-key', operation='event.append', body=doc,
                                   declared_kind='test', declared_id='w05', declared_proof_ref='test-proof://w05',
                                   issued_at=100, expires_at=200, nonce='nonce')
        self.principal = self.eng.authz.authenticate(operation='event.append', body=self.signed, route_class='isolated',
                                                        now=150, state=self.eng.auth_state, write=True)
        self.eng.authz.authorize(self.principal, 'event.append', self.eng.authz.binding_for(self.principal, 'event.append', self.signed))

    def commit(self, now, *, fail_after=False):
        with patch('app.control_events.engine.time.time', return_value=now), self.conn:
            self.eng._commit_nonce(self.conn, self.principal, self.signed['proof'], 'c'*64, 'event.append')
            self.conn.execute("INSERT INTO business_rows VALUES ('evt_nonce')")
            if fail_after:
                raise RuntimeError('rollback test')

    def counts(self):
        return tuple(self.conn.execute('SELECT count(*) FROM '+table).fetchone()[0]
                     for table in ('consumed_nonces','business_rows'))

    def test_current_proof_commits_with_business_row(self):
        self.commit(199)
        self.assertEqual(self.counts(), (1,1))

    def test_expiry_at_commit_boundary_rejects_without_mutation(self):
        with self.assertRaises(ControlError) as error:
            self.commit(200)
        self.assertEqual(error.exception.code, 'PROOF_EXPIRED')
        self.assertEqual(self.counts(), (0,0))

    def test_failure_rolls_back_both(self):
        with self.assertRaisesRegex(RuntimeError, 'rollback test'):
            self.commit(150, fail_after=True)
        self.assertEqual(self.counts(), (0,0))
        self.commit(151)
        self.assertEqual(self.counts(), (1,1))

    def test_replay_does_not_mutate(self):
        self.commit(150)
        with self.assertRaises(ControlError) as error:
            self.commit(151)
        self.assertEqual(error.exception.code, 'PROOF_REPLAY')
        self.assertEqual(self.counts(), (1,1))
