import hashlib
import os
import uuid

import pytest

from deploy.agent_service import hostops_lifecycle
from deploy.agent_service.store import ServiceError


@pytest.mark.skipif(not hasattr(os, "O_SEARCH") or os.geteuid() == 0, reason="requires non-root search-only directory access")
def test_delegation_reader_uses_search_without_listing_config(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    policy = config / "hostops-lifecycle.json"
    policy.write_text("[]")
    policy.chmod(0o600)
    monkeypatch.setattr(hostops_lifecycle, "POLICY", policy)
    fstat = os.fstat

    def root_owned(fd):
        values = list(fstat(fd))
        values[4] = 0
        return os.stat_result(values)

    monkeypatch.setattr(os, "fstat", root_owned)
    config.chmod(0o100)
    try:
        with pytest.raises(PermissionError):
            os.open(config, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        assert hostops_lifecycle._read_grants() == []
        with pytest.raises(PermissionError):
            os.listdir(config)
    finally:
        config.chmod(0o700)


def test_scope_comes_from_separate_host_delegation():
    token = "d" * 43
    grant = {"fingerprint": hashlib.sha256(token.encode()).hexdigest(), "repository": "owner/sample",
             "environment": "preview", "generation": 9, "revision": 8, "expires_at": 12,
             "permissions": {"service.install": ["web"]}}
    payload = {"request_id": str(uuid.uuid4()), "correlation_id": str(uuid.uuid4()),
               "operation": "service.install", "resource_id": "web",
               "target": {"repository": "owner/sample", "environment": "preview", "generation": 9}}
    request = hostops_lifecycle.build_request(token, payload, load_grants=lambda: [grant], now=11)
    assert request == {**{key: value for key, value in payload.items() if key != "target"},
                       "schema": 2, "app_id": hashlib.sha256(b"owner/sample").hexdigest(),
                       "environment": "preview", "generation": 9, "policy_revision": 8}
    for credential, body, time, code in (
        ("z" * 43, payload, 11, "hostops_delegation_required"),
        (token, {**payload, "app_id": "f" * 64}, 11, "hostops_request_invalid"),
        (token, {**payload, "resource_id": "db"}, 11, "hostops_action_out_of_scope"),
        (token, {**payload, "target": {**payload["target"], "environment": "main"}}, 11, "hostops_target_mismatch"),
        (token, {**payload, "target": {**payload["target"], "repository": "owner/other"}}, 11, "hostops_target_mismatch"),
        (token, {**payload, "target": {**payload["target"], "generation": 8}}, 11, "hostops_target_mismatch"),
        (token, {key: value for key, value in payload.items() if key != "target"}, 11, "hostops_target_required"),
        (token, payload, 12, "hostops_delegation_expired"),
    ):
        with pytest.raises(ServiceError, match=code):
            hostops_lifecycle.build_request(credential, body, load_grants=lambda: [grant], now=time)


def test_renewable_delegation_does_not_weaken_expiration_or_generation_binding():
    token = "d" * 43
    target = {"repository": "owner/sample", "environment": "preview", "generation": 2}
    grant = {**target, "fingerprint": hashlib.sha256(token.encode()).hexdigest(),
             "revision": 8, "expires_at": 12, "renew_until": 24,
             "permissions": {"service.install": ["web"]}}
    payload = {"request_id": str(uuid.uuid4()), "correlation_id": str(uuid.uuid4()),
               "operation": "service.install", "resource_id": "web", "target": target}
    with pytest.raises(ServiceError, match="hostops_delegation_expired"):
        hostops_lifecycle.build_request(token, payload, load_grants=lambda: [grant], now=12)
    renewed = {**grant, "expires_at": 24}
    result = hostops_lifecycle.build_request(token, payload, load_grants=lambda: [renewed], now=12)
    assert result["generation"] == 2
    with pytest.raises(ServiceError, match="hostops_target_mismatch"):
        hostops_lifecycle.build_request(token, {**payload, "target": {**target, "generation": 3}},
                                       load_grants=lambda: [renewed], now=12)
    with pytest.raises(ServiceError, match="hostops_delegation_unavailable"):
        hostops_lifecycle.build_request(token, payload,
                                       load_grants=lambda: [{**renewed, "expires_at": 25}], now=12)


def test_forward_requires_business_registry_and_never_sends_delegation():
    import time

    token = "a" * 43
    grant = {"fingerprint": hashlib.sha256(token.encode()).hexdigest(), "repository": "owner/sample",
             "environment": "main", "generation": 2, "revision": 3, "expires_at": int(time.time()) + 60,
             "permissions": {"service.status": ["web"]}}
    payload = {"request_id": str(uuid.uuid4()), "correlation_id": str(uuid.uuid4()),
               "operation": "service.status", "resource_id": "web"}
    calls = []
    kwargs = {"load_grants": lambda: [grant], "transport": lambda request: calls.append(request)}
    with pytest.raises(ServiceError, match="hostops_business_generation_unverified"):
        hostops_lifecycle.forward(token, payload, check_business=lambda _repository, _request: False, **kwargs)
    assert not calls
    hostops_lifecycle.forward(token, payload, check_business=lambda repo, request: repo == "owner/sample" and request["generation"] == 2, **kwargs)
    assert len(calls) == 1 and token not in str(calls[0])
    assert calls[0]["environment"] == "main"


def test_forward_serializes_delegation_revocation_and_dispatch():
    from contextlib import contextmanager
    import time

    token = "a" * 43
    target = {"repository": "owner/sample", "environment": "main", "generation": 2}
    grant = {**target, "fingerprint": hashlib.sha256(token.encode()).hexdigest(),
             "revision": 3, "expires_at": int(time.time()) + 60,
             "permissions": {"service.stop": ["web"]}}
    payload = {"request_id": str(uuid.uuid4()), "correlation_id": str(uuid.uuid4()),
               "operation": "service.stop", "resource_id": "web", "target": target}
    events = []

    @contextmanager
    def fence():
        events.append("locked")
        try:
            yield
        finally:
            events.append("unlocked")

    def load_grants():
        assert events[-1] == "locked"
        return [] if revoked else [grant]

    def transport(request):
        assert events[-1] == "locked"
        events.append("dispatch")
        return request

    revoked = True
    options = {"check_business": lambda *_: True, "load_grants": load_grants,
               "transport": transport, "fence": fence}
    with pytest.raises(ServiceError, match="hostops_delegation_required"):
        hostops_lifecycle.forward(token, payload, **options)
    assert events == ["locked", "unlocked"]
    revoked = False
    hostops_lifecycle.forward(token, payload, **options)
    assert events == ["locked", "unlocked", "locked", "dispatch", "unlocked"]



def test_bridge_business_check_requires_latest_generation_and_disambiguates_forge():
    import sqlite3
    from deploy.agent_service import application_lifecycle

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(application_lifecycle.SCHEMA)
    def row(app_id, generation, provider, instance, state):
        db.execute("""INSERT INTO application_lifecycle
                      (app_id, environment, registration_generation, provider, forge_instance,
                       repository, project, registration_request_id, state, updated_at)
                      VALUES (?, 'preview', ?, ?, ?, 'owner/sample', 'sample', ?, ?, 'now')""",
                   (app_id, generation, provider, instance, str(uuid.uuid4()), state))
    assert hostops_lifecycle.match_registered_application(
        db, "owner/sample", {"environment": "preview", "generation": 1, "operation": "service.install"})
    assert not hostops_lifecycle.match_registered_application(
        db, "owner/sample", {"environment": "preview", "generation": 2, "operation": "service.install"})
    assert not hostops_lifecycle.match_registered_application(
        db, "owner/sample", {"environment": "preview", "generation": 1, "operation": "resource.cleanup"})
    assert hostops_lifecycle.match_registered_application(
        db, "owner/sample", {"environment": "main", "generation": 2, "operation": "service.install",
                             "resource_id": "db"})
    assert not hostops_lifecycle.match_registered_application(
        db, "owner/sample", {"environment": "main", "generation": 2, "operation": "service.uninstall",
                             "resource_id": "agent-poll"})
    row("a", 2, "gitea", "http://gitea", "active")
    request = {"environment": "preview", "generation": 2, "operation": "service.status"}
    assert hostops_lifecycle.match_registered_application(db, "owner/sample", request)
    assert not hostops_lifecycle.match_registered_application(db, "other/sample", request)
    db.execute("UPDATE application_lifecycle SET state='removed'")
    assert not hostops_lifecycle.match_registered_application(db, "owner/sample", request)
    assert hostops_lifecycle.match_registered_application(
        db, "owner/sample", {**request, "operation": "resource.cleanup"})
    assert not hostops_lifecycle.match_registered_application(
        db, "owner/sample", {**request, "operation": "resource.cleanup", "generation": 3})
    assert hostops_lifecycle.match_registered_application(
        db, "owner/sample", {**request, "operation": "service.install", "generation": 3})
    assert not hostops_lifecycle.match_registered_application(
        db, "owner/sample", {**request, "operation": "service.install", "generation": 4})
    row("b", 3, "github", "https://github", "active")
    assert not hostops_lifecycle.match_registered_application(db, "owner/sample", {**request, "generation": 3})


def test_route_checks_business_and_dispatches_outside_the_agent_transaction(monkeypatch):
    from contextlib import contextmanager
    from deploy.agent_service import server

    events = []
    class Store:
        @contextmanager
        def transaction(self):
            events.append("db_open")
            yield "database"
            events.append("db_closed")

    def check(db, repo, scope):
        events.append((db, repo, scope["generation"]))
        return True

    def forward(token, body, *, check_business):
        assert token == "separate-delegation"
        assert body == {"operation": "service.status"}
        assert check_business("owner/sample", {"generation": 3})
        assert events[-1] == "db_closed"
        events.append("local_ipc")
        return {"accepted": True}

    monkeypatch.setattr(hostops_lifecycle, "match_registered_application", check)
    monkeypatch.setattr(hostops_lifecycle, "forward", forward)
    result = server.dispatch(Store(), "POST", hostops_lifecycle.ROUTE,
                             "separate-delegation", {"operation": "service.status"})
    assert result == {"accepted": True}
    assert events == ["db_open", ("database", "owner/sample", 3), "db_closed", "local_ipc"]


def test_scoped_registration_reuses_business_transaction_and_rolls_back_wrong_generation(tmp_path, monkeypatch):
    from contextlib import nullcontext
    import time
    from deploy.agent_service import execution
    from deploy.agent_service.store import Store

    url = "http://127.0.0.1:3000/api/v1"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", url)
    store = Store(tmp_path / "agent.sqlite3")
    store.initialize("fixture-host", "c" * 43, extensions=execution.SCHEMA)
    token = "d" * 43
    request_id = str(uuid.uuid4())
    grant = {"fingerprint": hashlib.sha256(token.encode()).hexdigest(), "repository": "owner/scoped",
             "environment": "preview", "generation": 2, "revision": 8, "expires_at": int(time.time()) + 90,
             "permissions": {"agent.register": ["registration"]},
             "registration": {"request_id": request_id, "provider": "gitea", "forge_instance": url}}
    payload = {"request_id": request_id, "correlation_id": str(uuid.uuid4()),
               "operation": "agent.register", "resource_id": "registration"}

    def register(body=payload):
        target = {key: grant[key] for key in ("repository", "environment", "generation")}
        target.update(provider="gitea", forge_instance=url)
        scoped = {**body, "target": target}
        return hostops_lifecycle.register_application(
            store, token, scoped, load_grants=lambda: [grant], fence=nullcontext,
            transport=lambda _request: {"accepted": not revoked})

    revoked = True
    with pytest.raises(ServiceError, match="hostops_registration_not_approved"):
        register()
    revoked = False
    with pytest.raises(ServiceError, match="hostops_registration_not_approved"):
        register({**payload, "request_id": str(uuid.uuid4())})
    with pytest.raises(ServiceError, match="hostops_business_generation_unverified"):
        register()
    with store.transaction() as db:
        assert db.execute("select count(*) from application_lifecycle").fetchone()[0] == 0
    grant["generation"] = 1
    assert register({**payload, "plan": True})["accepted"]
    with store.transaction() as db:
        assert db.execute("select count(*) from application_lifecycle").fetchone()[0] == 0
    grant["permissions"]["agent.status"] = ["registration"]
    status = {**payload, "operation": "agent.status"}
    with pytest.raises(ServiceError, match="registration_not_found"):
        register(status)
    assert register()["registration"]["registration_generation"] == 1
    assert register()["registration"]["registration_generation"] == 1
    assert register(status)["registration"]["registration_request_id"] == request_id
    credential_id = str(uuid.uuid4())
    source_id = str(uuid.uuid4())
    grant["registration"].update(credential_request_id=credential_id, source_operation_id=source_id)
    grant["permissions"].update({"agent.credential": ["registration"], "agent.source": ["registration"]})
    credential = {**payload, "operation": "agent.credential", "request_id": credential_id,
                  "application_token": "k" * 43}
    issued = register(credential)
    assert issued["registration"]["configured"]
    assert credential["application_token"] not in str(issued)
    with pytest.raises(ServiceError, match="idempotency_payload_mismatch"):
        register({**credential, "application_token": "j" * 43})
    source = {**payload, "operation": "agent.source", "request_id": source_id}
    assert register(source)["registration"]["source"] == "preview-demand"
    assert register(source)["registration"]["source"] == "preview-demand"
    for verb, state in (("quiesce", "quiescing"), ("restore", "active")):
        operation_id = str(uuid.uuid4())
        operation = "agent." + verb
        grant["registration"][verb + "_id"] = operation_id
        grant["permissions"][operation] = ["registration"]
        request = {**payload, "operation": operation, "request_id": operation_id}
        assert register(request)["registration"]["state"] == state
        assert register(request)["registration"]["state"] == state
    for verb, state in (("quiesce", "quiescing"), ("drain", "drained"), ("unregister", "removed")):
        operation_id = str(uuid.uuid4())
        operation = "agent." + verb
        grant["registration"][verb + "_id"] = operation_id
        grant["permissions"][operation] = ["registration"]
        assert register({**payload, "operation": operation, "request_id": operation_id})["registration"]["state"] == state
    with store.transaction() as db:
        assert db.execute("select count(*) from application_lifecycle").fetchone()[0] == 1
    assert register(status)["registration"]["state"] == "removed"


def test_preparing_automation_excludes_shared_agent_credentials_and_cross_app_tokens(tmp_path, monkeypatch):
    from contextlib import nullcontext
    import time
    from deploy.agent_service import application_lifecycle, server
    from deploy.agent_service.store import Store

    store = Store(tmp_path / "agent.sqlite3")
    controller, delegated, application = ("c" * 43, "d" * 43, "a" * 43)
    store.initialize("fixture-host", controller)
    forge = "http://127.0.0.1:3000/api/v1"
    repository = "owner/sample"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", forge)
    identity = {"repository": repository, "forge_instance": forge, "provider": "gitea", "environment": "preview",
                "app_id": hashlib.sha256(f"app-init-lifecycle-v1\ngitea\n{forge}\n{repository}".encode()).hexdigest()}
    with store.transaction() as db:
        store.lifecycle_register(db, identity, "sample", str(uuid.uuid4()))
        store.lifecycle_credential(db, identity, 1, "sample", str(uuid.uuid4()), application)
        store.enroll(db, store.authenticate(db, application), repository, "preview")
    target = {"repository": repository, "environment": "preview", "generation": 1}
    grant = {**target, "fingerprint": hashlib.sha256(delegated.encode()).hexdigest(),
             "revision": 1, "expires_at": int(time.time()) + 60,
             "permissions": {"automation.prepare": ["automation-inventory"]}}
    transmitted = []
    original = hostops_lifecycle.forward
    def forward(token, body, *, check_business):
        return original(token, body, check_business=check_business, load_grants=lambda: [grant],
                        transport=lambda request: transmitted.append(request), fence=nullcontext)
    monkeypatch.setattr(hostops_lifecycle, "forward", forward)
    payload = {"request_id": str(uuid.uuid4()), "correlation_id": str(uuid.uuid4()),
               "operation": "automation.prepare", "resource_id": "automation-inventory", "target": target}
    with pytest.raises(ServiceError, match="hostops_business_generation_unverified"):
        server.dispatch(store, "POST", hostops_lifecycle.ROUTE, delegated,
                        {**payload, "credentials": {"application": application, "forge": controller}})
    with pytest.raises(ServiceError, match="hostops_business_generation_unverified"):
        server.dispatch(store, "POST", hostops_lifecycle.ROUTE, delegated,
                        {**payload, "credentials": {"application": controller, "forge": "f" * 40}})
    assert not transmitted
    server.dispatch(store, "POST", hostops_lifecycle.ROUTE, delegated,
                    {**payload, "credentials": {"application": application, "forge": "f" * 40}})
    assert transmitted[0]["credentials"] == {"application": application, "forge": "f" * 40}
    assert controller not in str(transmitted) and delegated not in str(transmitted)
