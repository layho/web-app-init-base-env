import copy
import hashlib
import json
import unittest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from app.control_authz.canonical import BODY_STRINGS, INT_FIELDS, SECRET_FIELDS, SCOPE_KEYS
from app.control_authz.proof import sign_request, checked_message, verify_signature
from app.control_authz.errors import AuthnError

class RealEd25519Test(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self.pub = self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
        doc = {k: '' for k in BODY_STRINGS + tuple(SECRET_FIELDS)}
        doc.update({k: 0 for k in INT_FIELDS})
        doc.update(schema_version=2, operation='feedback.write', authorizer='fixture', repo_id='repo', task_id='tsk_w01', app_id='base', target_app_id='base', producer_id='fixture', stream_id='fixture:task', object_id='fb_1', phase='feedback.submit', action='feedback.submit', result=hashlib.sha256(json.dumps({'body':'测试'}, ensure_ascii=False).encode()).hexdigest(), policy_revision=1, credential_scope='feedback', credential_generation=1, idempotency_key='idem', method='POST', path='/isolated/w05/feedback')
        doc['scope'] = dict(zip(SCOPE_KEYS, (doc['repo_id'],doc['task_id'],doc['app_id'],doc['credential_scope'],doc['phase'],doc['object_id'])))
        self.signed = sign_request(self.key, signer_id='fixture', key_id='fixture-key', operation='feedback.write', body=doc, declared_kind='test', declared_id='fixture', declared_proof_ref='test-proof://fixture', issued_at=100, expires_at=200, nonce='nonce')
    def verify(self, signed, pub=None):
        msg=checked_message('feedback.write', signed, signed['proof'])
        verify_signature(pub or self.pub, signed['proof']['signature'], msg)
    def test_valid(self): self.verify(self.signed)
    def test_changed_body_digest(self):
        altered=copy.deepcopy(self.signed); altered['result']='0'*64
        with self.assertRaises(AuthnError): self.verify(altered)
    def test_changed_task_and_scope(self):
        altered=copy.deepcopy(self.signed); altered['task_id']=altered['scope']['task_id']='foreign'
        with self.assertRaises(AuthnError): self.verify(altered)
    def test_changed_actor(self):
        altered=copy.deepcopy(self.signed); altered['actor']['id']='other'
        with self.assertRaises(AuthnError): self.verify(altered)
    def test_wrong_public_key(self):
        wrong=Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
        with self.assertRaises(AuthnError): self.verify(self.signed, wrong)
    def test_changed_nonce(self):
        altered=copy.deepcopy(self.signed); altered['proof']['nonce']='other'
        with self.assertRaises(AuthnError): self.verify(altered)
    def test_changed_signature(self):
        altered=copy.deepcopy(self.signed); altered['proof']['signature']='00'*64
        with self.assertRaises(AuthnError): self.verify(altered)
    def test_changed_proof_declared_fields(self):
        for field in ('declared_kind','declared_id','declared_proof_ref'):
            with self.subTest(field=field):
                altered=copy.deepcopy(self.signed); altered['proof'][field]='other'
                with self.assertRaises(AuthnError): self.verify(altered)

    def authorize_feedback(self, *, record_patch=None, state_patch=None, now=150,
                           route_class='isolated', document_patch=None, write=False):
        from app.control_authz.service import AuthzService
        from app.control_authz.principal import PrincipalRegistry
        service = AuthzService(registry=PrincipalRegistry(isolated=True), isolated=True, policy_revision=1)
        record = dict(principal_id='fixture', kind='agent', repo_id='repo', app_id='base',
                      producer_id='fixture', stream_id='fixture:task', scopes=['feedback', 'task:tsk_w01'],
                      key_id='fixture-key', public_key=self.pub, test_identity=True)
        record.update(record_patch or {})
        state = dict(policy={'revision': 1}, principals={'fixture': record}, nonces={}, revoked_signers=[])
        state.update(state_patch or {})
        signed = self.signed
        if document_patch:
            doc = {k: copy.deepcopy(v) for k, v in signed.items() if k not in ('actor', 'proof')}
            doc.update(document_patch)
            doc['scope'] = dict(zip(SCOPE_KEYS, (doc['repo_id'],doc['task_id'],doc['app_id'],doc['credential_scope'],doc['phase'],doc['object_id'])))
            signed = sign_request(self.key, signer_id='fixture', key_id='fixture-key', operation='feedback.write', body=doc, declared_kind='test', declared_id='fixture', declared_proof_ref='test-proof://fixture', issued_at=100, expires_at=200, nonce='nonce')
        principal = service.authenticate(operation='feedback.write', body=signed, route_class=route_class, now=now, state=state, write=write)
        service.authorize(principal, 'feedback.write', service.binding_for(principal, 'feedback.write', signed))
        return principal

    def test_authorized_feedback(self):
        self.assertEqual(self.authorize_feedback().principal_id, 'fixture')

    def test_valid_signature_wrong_role_or_scope(self):
        from app.control_authz.errors import AuthzError
        for patch in ({'kind':'app_service'}, {'scopes':['task:tsk_w01']}, {'scopes':['feedback']}):
            with self.subTest(patch=patch), self.assertRaises(AuthzError):
                self.authorize_feedback(record_patch=patch)

    def test_valid_signature_wrong_resource(self):
        from app.control_authz.errors import AuthzError
        for patch in ({'repo_id':'other'}, {'task_id':'foreign'}, {'app_id':'other'}, {'target_app_id':'other'}, {'producer_id':'other'}, {'stream_id':'other:task'}):
            with self.subTest(patch=patch), self.assertRaises(AuthzError):
                self.authorize_feedback(document_patch=patch)

    def test_valid_signature_expired_or_future(self):
        for now in (99, 200, 201):
            with self.subTest(now=now), self.assertRaises(AuthnError):
                self.authorize_feedback(now=now)

    def test_valid_signature_revoked_or_rotated(self):
        with self.assertRaises(AuthnError):
            self.authorize_feedback(state_patch={'revoked_signers':['fixture']})
        with self.assertRaises(AuthnError):
            self.authorize_feedback(record_patch={'key_id':'rotated'})

    def test_valid_signature_production_denied(self):
        with self.assertRaises(AuthnError):
            self.authorize_feedback(route_class='production')

    def test_corrupt_registry_identity_and_scopes_denied(self):
        for patch in ({'test_identity':'false'}, {'test_identity':1}, {'scopes':{'feedback':False,'task:tsk_w01':False}}, {'scopes':1}):
            with self.subTest(patch=patch), self.assertRaises(AuthnError):
                self.authorize_feedback(record_patch=patch)

    def test_corrupt_policy_and_revocations_denied(self):
        for patch in ({'policy':None}, {'policy':{'revision':True}}, {'revoked_signers':None}, {'revoked_signers':{}}, {'nonces':None}):
            with self.subTest(patch=patch), self.assertRaises(AuthnError):
                self.authorize_feedback(state_patch=patch)
