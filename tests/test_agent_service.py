from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

import pytest

from deploy.agent_service.client import RequestError, ServiceUnavailable, request as ipc
from deploy.agent_service.enrollment import discover

ROOT = Path(__file__).resolve().parents[1]


def _lifecycle_identity(repository, environment="preview"):
    provider = os.getenv("APP_FORGE_PROVIDER", "github").strip().lower()
    base = os.getenv("APP_FORGE_BASE_URL", "https://api.github.com")
    from deploy.agent_service.application_lifecycle import canonical_api_base
    instance = canonical_api_base(base)
    repo = repository.lower()
    app_id = hashlib.sha256(
        f"app-init-lifecycle-v1\n{provider}\n{instance}\n{repo}".encode("utf-8")
    ).hexdigest()
    return {"app_id": app_id, "provider": provider, "forge_instance": instance,
            "repository": repo, "environment": environment}


@pytest.fixture
def service(request):
    # macOS limits Unix-domain paths to 103 bytes.
    with TemporaryDirectory(dir="/private/tmp" if sys.platform == "darwin" else "/tmp") as temp:
        root = Path(temp)
        socket = root / "agent.sock"
        state = root / "state"
        state.mkdir(mode=0o700)
        controller = secrets.token_urlsafe(32)
        credential = root / "controller"
        credential.touch(mode=0o600)
        credential.write_text(controller)
        command = [sys.executable, "-m", "deploy.agent_service.server", "--state", str(state),
                   "--socket", str(socket), "--host", "test-host"]
        if getattr(request, "param", False):
            guards = root / "guards"
            guards.mkdir(mode=0o750)
            command += ["--execution-guards", str(guards)]
        processes = []

        def start(bootstrap=False):
            args = command + (["--controller-token-file", str(credential)] if bootstrap else [])
            proc = subprocess.Popen(args, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            processes.append(proc)
            for _ in range(150):
                if proc.poll() is not None:
                    pytest.fail(proc.stderr.read().decode())
                try:
                    if ipc(socket, "/v1/health") == {"protocol": 1}:
                        return proc
                except ServiceUnavailable:
                    time.sleep(0.02)
            pytest.fail("local service did not start")

        def call(route, *, token=controller, body=None, **data):
            return ipc(socket, "/v1/" + route, token=token, data=body if body is not None else data or None)

        def provision(project, env, repo):
            binding = dict(project=project, environment=env)
            call("register", **binding, repository=repo)
            token = call("credential", **binding, enabled=True)["token"]
            with pytest.raises(RequestError, match="must enroll"):
                call("identity", token=token)
            call("enroll", token=token, repository=repo, environment=env)
            return token

        process = start(bootstrap=True)
        try:
            yield call, provision, process, start, socket, command
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=5)
                proc.stderr.close()


def test_project_scopes_and_credential_revocation(service):
    call, provision, _, _, _, _ = service
    a = provision("a", "preview", "example/a")
    main = provision("a", "main", "example/a")
    b = provision("b", "preview", "example/b")
    call("source", project="a", source="issues", kind="github", location="example/a",
         scope="agent-ready", environment="preview")
    call("source", project="b", source="issues", kind="github", location="example/b",
         scope="agent-ready", environment="preview")
    fields = dict(source="issues", event_id="event-1", external_id="22", payload={"title": "Task"})
    first = call("events", token=a, **fields)
    second = call("events", token=b, **fields)
    assert first["task"] != second["task"]
    with pytest.raises(RequestError, match="event missing"):
        call("events/ack", token=b, sequence=first["sequence"])
    with pytest.raises(RequestError, match="source is not authorized"):
        call("events", token=main, **fields)
    with pytest.raises(RequestError, match="out of scope"):
        call("resources", token=a)
    assert call("identity", token=a) == {
        "host": "test-host", "project": "a", "environment": "preview", "repository": "example/a",
    }
    call("credential", project="a", environment="preview", enabled=False)
    with pytest.raises(RequestError) as error:
        call("identity", token=a)
    assert error.value.status == 401


def test_source_and_project_identity_do_not_change(service):
    call, provision, _, _, _, _ = service
    provision("a", "preview", "example/repo")
    provision("b", "preview", "example/repo")
    source = dict(source="issues", kind="github", location="Example/Repo",
                  scope="agent-ready", environment="preview")
    call("source", project="a", **source)
    call("source", project="a", **source)
    with pytest.raises(RequestError, match="source ownership"):
        call("source", project="b", **source)
    with pytest.raises(RequestError, match="repository differs"):
        call("register", project="a", environment="main", repository="example/other")


def test_generation_bound_application_lifecycle_fences_restores_and_tombstones(service):
    call, _, _, _, socket, _ = service
    repository = "example/lifecycle"
    project = "lifecycle"
    identity = _lifecycle_identity(repository)
    registration_request_id = str(uuid4())
    registration = call("application/lifecycle/register", identity=identity, project=project,
                        registration_request_id=registration_request_id)
    generation = registration["registration_generation"]
    assert generation == 1
    assert registration["identity"] == identity
    assert registration["registration_request_id"] == registration_request_id
    assert registration["state"] == "active"
    assert registration["fence"] == {"source_ingestion": False, "executor_claims": False}
    recovered_registration = call("application/lifecycle/status", identity=identity,
                                  registration_request_id=registration_request_id)
    assert recovered_registration["registration_generation"] == generation
    assert recovered_registration["registration_request_id"] == registration_request_id
    assert call("application/lifecycle/register", identity=identity, project=project,
                registration_request_id=registration_request_id) == {**registration, "code": "already_applied"}

    app_token = secrets.token_urlsafe(32)
    credential_request_id = str(uuid4())
    credential_body = {"identity": identity, "registration_generation": generation,
                       "project": project, "credential_request_id": credential_request_id,
                       "token": app_token}
    credential = call("application/lifecycle/credential", body=credential_body)
    assert credential["configured"] is True
    assert "token" not in credential
    assert call("application/lifecycle/credential", body=credential_body) == {
                    **credential, "code": "already_applied"}
    enrollment = call("enroll", token=app_token, repository=repository, environment="preview")
    assert enrollment["identity"] == identity
    assert enrollment["registration_generation"] == generation

    source_id = str(uuid4())
    source_args = {"identity": identity, "registration_generation": generation,
                   "operation_id": source_id, "source": "issues", "kind": "gitea",
                   "location": repository, "scope": "preview-demand"}
    source = call("application/lifecycle/source", **source_args)
    assert source["identity"] == identity and source["operation_id"] == source_id
    assert call("application/lifecycle/source", **source_args) == source
    with pytest.raises(RequestError, match="idempotency_payload_mismatch"):
        call("application/lifecycle/source", **{**source_args, "scope": "other"})
    with pytest.raises(RequestError, match="generation_bound_lifecycle_required"):
        call("source", project=project, source="legacy", kind="gitea", location=repository,
             scope="preview-demand", environment="preview")
    with pytest.raises(RequestError, match="generation_bound_lifecycle_required"):
        call("source/control", project=project, source="issues", environment="preview", action="enable")
    with pytest.raises(RequestError, match="generation_bound_lifecycle_required"):
        call("source/link", project=project, source="issues", external_id="1", task="task")
    with pytest.raises(RequestError, match="generation_bound_lifecycle_required"):
        call("application/control", project=project, environment="preview", action="disable")
    with pytest.raises(RequestError, match="generation_bound_lifecycle_required"):
        call("execution/automatic", project=project, environment="preview", enabled=True)
    with pytest.raises(RequestError, match="generation_bound_lifecycle_required"):
        call("execution/grant", agent="missing", project=project, environment="preview", enabled=True)
    with pytest.raises(RequestError, match="generation_bound_lifecycle_required"):
        call("execution/handoff", project=project, environment="preview", expected=None, owner="project")
    with pytest.raises(RequestError, match="generation_bound_lifecycle_required"):
        call("macci/credential", project=project, environment="preview", enabled=True)
    with pytest.raises(RequestError, match="generation_bound_lifecycle_required"):
        call("macci/candidate", project=project, environment="preview", repository=repository,
             task="task", pr=1, head="a" * 40, base="b" * 40, merge="c" * 40, tree="d" * 40)
    import sqlite3
    with sqlite3.connect(socket.parent / "state" / "state.sqlite3") as db:
        db.execute("INSERT INTO executor_autodevelop VALUES (?, ?)", (project, "preview"))

    event = call("events", token=app_token, source="issues", event_id="issue-1",
                 external_id="1", payload={"title": "Lifecycle task"})
    execution = call("execution/request", token=app_token, sequence=event["sequence"])
    quiesce_id = str(uuid4())
    quiesce = {"identity": identity, "registration_generation": generation, "operation_id": quiesce_id}
    quiesced = call("application/lifecycle/quiesce", **quiesce)
    assert quiesced["state"] == "quiescing"
    assert quiesced["fence"] == {"source_ingestion": True, "executor_claims": True}
    assert quiesced["agent"]["pending_executions"] == 0
    assert quiesced["agent"]["cancelled_executions"] == 1
    assert call("application/lifecycle/status", identity=identity,
                registration_generation=generation)["operation_id"] == quiesce_id
    assert call("application/lifecycle/quiesce", **quiesce)["code"] == "already_applied"
    with pytest.raises(RequestError, match="lifecycle_fenced"):
        call("events", token=app_token, source="issues", event_id="issue-2",
             external_id="2", payload={})
    with pytest.raises(RequestError, match="generation_bound_lifecycle_required"):
        call("application/control", project=project, environment="preview", action="enable")
    drain = {"identity": identity, "registration_generation": generation, "operation_id": str(uuid4())}
    drained = call("application/lifecycle/drain", **drain)
    assert drained["state"] == "drained"
    assert drained["code"] == "ok"
    assert call("application/lifecycle/drain", **drain)["code"] == "already_applied"

    restore = {"identity": identity, "registration_generation": generation, "operation_id": str(uuid4())}
    restored = call("application/lifecycle/restore", **restore)
    assert restored["state"] == "active"
    assert restored["code"] == "ok"
    assert call("application/lifecycle/restore", **restore)["code"] == "already_applied"
    assert call("execution/request", token=app_token, sequence=event["sequence"])["execution"] == execution["execution"]
    assert call("application/lifecycle/status", identity=identity,
                registration_generation=generation)["agent"]["pending_executions"] == 1

    uninstall_quiesce = {"identity": identity, "registration_generation": generation,
                         "operation_id": str(uuid4())}
    call("application/lifecycle/quiesce", **uninstall_quiesce)
    uninstall_drain = {"identity": identity, "registration_generation": generation,
                       "operation_id": str(uuid4())}
    assert call("application/lifecycle/drain", **uninstall_drain)["state"] == "drained"
    uninstall_id = str(uuid4())
    uninstall = {"identity": identity, "registration_generation": generation, "operation_id": uninstall_id}
    removed = call("application/lifecycle/unregister", **uninstall)
    assert removed["state"] == "removed"
    assert removed["authorization"]["application_credential"] == "revoked"
    tombstone = call("application/lifecycle/status", identity=identity,
                     registration_request_id=registration_request_id)
    assert tombstone["identity"] == identity
    assert tombstone["registration_generation"] == generation
    assert tombstone["operation_id"] == uninstall_id
    assert tombstone["fence"] == {"source_ingestion": True, "executor_claims": True}
    assert call("application/lifecycle/unregister", **uninstall)["code"] == "already_applied"
    with pytest.raises(RequestError) as invalidated:
        call("identity", token=app_token)
    assert invalidated.value.status == 401
    with pytest.raises(RequestError, match="terminal_generation"):
        call("application/lifecycle/restore", identity=identity,
             registration_generation=generation, operation_id=str(uuid4()))

    next_request_id = str(uuid4())
    reinstalled = call("application/lifecycle/register", identity=identity, project=project,
                       registration_request_id=next_request_id)
    assert reinstalled["registration_generation"] == generation + 1
    # The old generation is retained as a tombstone for status/recovery queries;
    # mutations are rejected because that generation is terminal.
    with pytest.raises(RequestError, match="lifecycle_fenced"):
        call("application/lifecycle/source", **{**source_args, "operation_id": str(uuid4())})
    with pytest.raises(RequestError, match="generation_bound_lifecycle_required"):
        call("credential", project=project, environment="preview", enabled=True)


def test_generation_bound_lifecycle_rejects_identity_generation_and_operation_replay(service):
    call, *_ = service
    identity = _lifecycle_identity("example/lifecycle-identity")
    registration_request_id = str(uuid4())
    registered = call("application/lifecycle/register", identity=identity, project="identity",
                      registration_request_id=registration_request_id)
    generation = registered["registration_generation"]
    other = {**identity, "repository": "example/other"}
    with pytest.raises(RequestError, match="identity_mismatch"):
        call("application/lifecycle/status", identity=other, registration_generation=generation)
    with pytest.raises(RequestError, match="stale_generation"):
        call("application/lifecycle/status", identity=identity, registration_generation=generation + 1)
    with pytest.raises(RequestError, match="registration_not_found"):
        call("application/lifecycle/status", identity=identity,
             registration_request_id=str(uuid4()))
    with pytest.raises(RequestError, match="invalid request fields"):
        call("application/lifecycle/status", identity=identity, registration_generation=generation,
             registration_request_id=registration_request_id)
    op_id = str(uuid4())
    call("application/lifecycle/quiesce", identity=identity,
         registration_generation=generation, operation_id=op_id)
    with pytest.raises(RequestError, match="idempotency_payload_mismatch"):
        call("application/lifecycle/drain", identity=identity,
             registration_generation=generation, operation_id=op_id)
    with pytest.raises(RequestError, match="idempotency_payload_mismatch"):
        call("application/lifecycle/register", identity=identity, project="other-project",
             registration_request_id=registration_request_id)
    protected = _lifecycle_identity("layho/web-app-init-base-env")
    with pytest.raises(RequestError, match="protected_application"):
        call("application/lifecycle/register", identity=protected, project="base",
             registration_request_id=str(uuid4()))


@pytest.mark.parametrize("service", [True], indirect=True)
def test_generation_bound_lifecycle_waits_for_active_executor_lease(service):
    call, _, _, _, socket, _ = service
    repository, project = "example/lifecycle-lease", "lifecycle-lease"
    identity = _lifecycle_identity(repository)
    registration = call("application/lifecycle/register", identity=identity, project=project,
                        registration_request_id=str(uuid4()))
    generation = registration["registration_generation"]
    app_token = secrets.token_urlsafe(32)
    call("application/lifecycle/credential", body={
        "identity": identity, "registration_generation": generation, "project": project,
        "credential_request_id": str(uuid4()), "token": app_token,
    })
    call("enroll", token=app_token, repository=repository, environment="preview")
    call("application/lifecycle/source", identity=identity, registration_generation=generation,
         operation_id=str(uuid4()), source="issues", kind="gitea", location=repository,
         scope="agent-ready")
    call("resources", account="lifecycle-account", concurrency=1)
    call("resources", agent="lifecycle-agent", vendor="codex", account="lifecycle-account",
         model=None, effort=None, enabled=True)
    executor = call("execution/credential", agent="lifecycle-agent", enabled=True)["token"]
    import sqlite3
    with sqlite3.connect(socket.parent / "state" / "state.sqlite3") as db:
        db.execute("INSERT INTO executor_autodevelop VALUES (?, ?)", (project, "preview"))
        db.execute("INSERT INTO executor_grants VALUES (?, ?, ?)",
                   ("lifecycle-agent", project, "preview"))
    event = call("events", token=app_token, source="issues", event_id="lease-event",
                 external_id="1", payload={"title": "leased work"})
    call("execution/request", token=app_token, sequence=event["sequence"])
    assignment = ipc(socket, "/v1/execution/claim", token=executor, data={})["assignment"]
    assert assignment is not None

    lifecycle = {"identity": identity, "registration_generation": generation,
                 "operation_id": str(uuid4())}
    quiesced = call("application/lifecycle/quiesce", **lifecycle)
    assert quiesced["state"] == "draining"
    assert quiesced["agent"]["leased_executions"] == 1
    assert ipc(socket, "/v1/execution/claim", token=executor, data={})["assignment"] is None
    drain = {"identity": identity, "registration_generation": generation, "operation_id": str(uuid4())}
    assert call("application/lifecycle/drain", **drain)["code"] == "busy"
    with sqlite3.connect(socket.parent / "state" / "state.sqlite3") as db:
        db.execute("UPDATE executions SET expires=0 WHERE id=?", (assignment["id"],))
    assert ipc(socket, "/v1/execution/claim", token=executor, data={})["assignment"] is None
    drained = call("application/lifecycle/drain", **drain)
    assert drained["state"] == "drained"
    assert drained["agent"]["leased_executions"] == 0
    assert drained["agent"]["cancelled_executions"] == 1


def test_generation_bound_lifecycle_cleanup_survives_forge_configuration_switch(service, monkeypatch):
    call, _, process, start, _, _ = service
    identity = _lifecycle_identity("example/lifecycle-forge-switch")
    project = "forge-switch"
    registration_request_id = str(uuid4())
    registered = call("application/lifecycle/register", identity=identity, project=project,
                      registration_request_id=registration_request_id)
    generation = registered["registration_generation"]
    other_provider = "gitea" if identity["provider"] == "github" else "github"
    other_base = "http://127.0.0.1:3000" if other_provider == "gitea" else "https://api.github.com"
    monkeypatch.setenv("APP_FORGE_PROVIDER", other_provider)
    monkeypatch.setenv("APP_FORGE_BASE_URL", other_base)
    process.kill()
    process.wait(timeout=5)
    start()

    assert call("application/lifecycle/register", identity=identity, project=project,
                registration_request_id=registration_request_id)["code"] == "already_applied"
    assert call("application/lifecycle/status", identity=identity,
                registration_generation=generation)["state"] == "active"
    operation = {"identity": identity, "registration_generation": generation}
    quiesce = {**operation, "operation_id": str(uuid4())}
    assert call("application/lifecycle/quiesce", **quiesce)["state"] == "quiescing"
    drain = {**operation, "operation_id": str(uuid4())}
    assert call("application/lifecycle/drain", **drain)["state"] == "drained"
    unregister = {**operation, "operation_id": str(uuid4())}
    assert call("application/lifecycle/unregister", **unregister)["state"] == "removed"


def test_lifecycle_uninstall_before_credential_issuance_reports_no_credential(service):
    call, *_ = service
    identity = _lifecycle_identity("example/lifecycle-no-credential")
    registration_request_id = str(uuid4())
    registration = call("application/lifecycle/register", identity=identity, project="no-credential",
                        registration_request_id=registration_request_id)
    generation = registration["registration_generation"]
    assert registration["authorization"]["application_credential"] == "not_issued"

    quiesce = {"identity": identity, "registration_generation": generation, "operation_id": str(uuid4())}
    assert call("application/lifecycle/quiesce", **quiesce)["state"] == "quiescing"
    drain = {"identity": identity, "registration_generation": generation, "operation_id": str(uuid4())}
    assert call("application/lifecycle/drain", **drain)["state"] == "drained"
    unregister = {"identity": identity, "registration_generation": generation,
                  "operation_id": str(uuid4())}
    removed = call("application/lifecycle/unregister", **unregister)
    assert removed["state"] == "removed"
    assert removed["authorization"]["application_credential"] == "not_issued"
    assert call("application/lifecycle/status", identity=identity,
                registration_request_id=registration_request_id)["authorization"][
                    "application_credential"] == "not_issued"


def test_concurrent_ingest_restart_and_idempotent_acknowledgment(service):
    call, provision, process, start, _, _ = service
    token = provision("a", "standalone", "example/repo")
    call("source", project="a", source="feedback", kind="feedback", location="https://example.com/feedback",
         scope="agent-ready", environment="standalone")
    event = dict(source="feedback", event_id="event-1", external_id="22", payload={"title": "Task"})
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: call("events", token=token, **event), range(8)))
    assert all(result == results[0] for result in results)
    process.kill()
    process.wait(timeout=5)
    start()
    assert call("events", token=token)["events"] == [{**results[0], **event}]
    changed = {**event, "payload": {"title": "different"}}
    with pytest.raises(RequestError, match="identity already used"):
        call("events", token=token, **changed)
    assert call("events", token=token, **{**changed, "event_id": "event-2"})["task"] == results[0]["task"]
    for _ in range(2):
        call("events/ack", token=token, sequence=results[0]["sequence"])
    assert len(call("events", token=token)["events"]) == 1


def test_single_daemon_resources_and_optional_app_init_discovery(service):
    call, provision, _, _, socket, command = service
    with subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as duplicate:
        _, stderr = duplicate.communicate(timeout=5)
        assert duplicate.returncode != 0, stderr
    assert call("resources") == {"concurrency": 1, "accounts": [], "agents": []}
    call("resources", account="account1", concurrency=2)
    for agent in ("first", "second"):
        call("resources", agent=agent, vendor="codex", account="account1", model=None, effort=None, enabled=True)
    assert len(call("resources")["agents"]) == 2
    token = provision("a", "standalone", "example/a")
    meta = {"repository": "example/a"}
    grant = socket.parent / "app"
    assert discover(meta, grant, socket) == ("not_configured", None)
    grant.write_text(token)
    os.chmod(grant, 0o600)
    assert discover(meta, grant, socket)[0] == "registered"
    assert discover({"repository": "example/b"}, grant, socket) == ("registration_mismatch", None)
    assert discover(meta, grant, socket.parent / "missing") == ("unavailable", None)


def test_github_polling_leaves_cursor_at_last_success_and_filters_ineligible_rows(service):
    from datetime import datetime, timezone

    from deploy.agent_service.github import poll

    call, provision, _, _, socket, _ = service
    app = provision("a", "preview", "example/a")
    call("source", project="a", source="issues", kind="github", location="example/a",
         scope="agent-ready", environment="preview")
    row = {"number": 42, "state": "open", "title": "new feature", "body": "requirements",
           "updated_at": "2025-12-01T00:00:00Z", "labels": [{"name": "agent-ready"}]}

    def incomplete(repo, query, _token):
        assert repo == "example/a"
        if query["page"] == 2:
            raise OSError("interrupted")
        return [row], True

    with pytest.raises(OSError, match="interrupted"):
        poll(socket, app, fetch=incomplete)
    assert call("sources", token=app)["sources"][0]["since"] is None
    assert len(call("events", token=app)["events"]) == 1

    def complete(repo, query, _token):
        assert query["labels"] == "agent-ready"
        return [row, {**row, "number": 13, "pull_request": {}},
                {**row, "number": 14, "state": "closed"},
                {**row, "number": 15, "labels": []}], False

    now = datetime(2025, 12, 1, 0, 0, 10, tzinfo=timezone.utc)
    assert poll(socket, app, fetch=complete, clock=lambda: now) == {"issues": 1}
    assert call("sources", token=app)["sources"][0]["since"] == "2025-12-01T00:00:10Z"
    # Updating comments changes GitHub's timestamp without creating a new request.
    row["updated_at"] = "2025-12-01T00:00:11Z"
    poll(socket, app, fetch=complete, clock=lambda: now)
    events = call("events", token=app)["events"]
    assert len(events) == 1 and events[0]["external_id"] == "42"


def test_gitea_preview_demand_repeat_enqueues_once_and_claims_once(service, monkeypatch):
    import sqlite3
    from datetime import datetime, timezone

    from deploy.agent_service.github import poll

    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    call, provision, _, _, socket, _ = service
    repo = "layho/xz-ti-hunter"
    app = provision("hunter", "preview", repo)
    call("source", project="hunter", source="preview-demand", kind="gitea", location=repo,
         scope="preview-demand", environment="preview")
    call("execution/automatic", project="hunter", environment="preview", enabled=True)
    call("resources", account="hunter-acct", concurrency=1)
    call("resources", agent="hunter-exec", vendor="codex", account="hunter-acct",
         model=None, effort=None, enabled=True)
    executor = call("execution/credential", agent="hunter-exec", enabled=True)["token"]
    call("execution/grant", project="hunter", environment="preview", agent="hunter-exec", enabled=True)
    issue = {"number": 44, "state": "open", "title": "闭环", "body": "requirements",
             "updated_at": "2026-12-28T06:39:00Z", "labels": [{"name": "preview-demand"}],
             "pull_request": None, "user": {"login": "layho"}}
    queries = []

    def same_page(location, query, _token):
        assert location == repo
        assert query["labels"] == "preview-demand" and query["state"] == "open"
        queries.append(dict(query))
        return [dict(issue)], False

    first = datetime(2026, 12, 28, 6, 55, 6, tzinfo=timezone.utc)
    second = datetime(2026, 12, 28, 6, 55, 16, tzinfo=timezone.utc)
    assert poll(socket, app, fetch=same_page, clock=lambda: first) == {"preview-demand": 1}
    assert poll(socket, app, fetch=same_page, clock=lambda: second) == {"preview-demand": 1}
    assert queries[0].get("since") is None
    assert queries[1]["since"] == "2026-12-28T06:53:06Z"
    events = call("events", token=app)["events"]
    assert len(events) == 1 and events[0]["external_id"] == "44"
    assert events[0]["source"] == "preview-demand"
    assert "login" not in events[0]["payload"]
    with sqlite3.connect(socket.parent / "state" / "state.sqlite3") as db:
        tasks = db.execute(
            "SELECT COUNT(*) FROM source_tasks WHERE external_id='44'").fetchone()[0]
        jobs = db.execute(
            "SELECT trigger FROM executions WHERE project='hunter'").fetchall()
    assert tasks == 1
    assert jobs == [("development",)]
    claimed = ipc(socket, "/v1/execution/claim", token=executor, data={})["assignment"]
    assert claimed["task"] == events[0]["task"]
    again = ipc(socket, "/v1/execution/claim", token=executor, data={})
    assert again["assignment"] is None
    leased = [row for row in call("execution/activity", token=app)["executions"]
              if row["state"] == "leased"]
    assert len(leased) == 1 and leased[0]["id"] == claimed["id"]


def test_claimed_hunter_task_opens_one_pull_and_a_lost_reply_does_not_open_another(
        service, tmp_path, monkeypatch):
    """Claim creates the task branch and one Preview pull. A dropped reply leaves that pull."""
    import json
    import shutil
    import sqlite3
    import socket
    import threading
    from datetime import datetime, timezone
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit

    from deploy.agent_service.codex import Turn
    from deploy.agent_service.executor import run_once
    from deploy.agent_service.github import poll
    from deploy.agent_service.project import Forge, Project, git, task_branch

    call, provision, _, _, service_socket, _ = service
    repo = "layho/xz-ti-hunter"
    prefix = f"/api/v1/repos/{repo}"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.delenv("APP_RUNTIME_MODE_OVERRIDE", raising=False)
    monkeypatch.delenv("APP_FORGE_TOKEN_FILE", raising=False)
    app = provision("hunter", "preview", repo)
    call("source", project="hunter", source="preview-demand", kind="gitea", location=repo,
         scope="preview-demand", environment="preview")
    call("execution/automatic", project="hunter", environment="preview", enabled=True)
    call("resources", account="hunter-acct", concurrency=1)
    call("resources", agent="hunter-exec", vendor="codex", account="hunter-acct",
         model=None, effort=None, enabled=True)
    executor = call("execution/credential", agent="hunter-exec", enabled=True)["token"]
    call("execution/grant", project="hunter", environment="preview", agent="hunter-exec", enabled=True)
    database = service_socket.parent / "state" / "state.sqlite3"
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["/usr/bin/git", "-C", str(seed), "init", "-q", "-b", "preview"], check=True)
    (seed / "README.md").write_text("preview baseline\n")
    subprocess.run(["/usr/bin/git", "-C", str(seed), "add", "README.md"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(seed), "-c", "user.name=Test",
                    "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                    "commit", "-qm", "preview"], check=True)
    bare = tmp_path / "preview.git"
    subprocess.run(["/usr/bin/git", "clone", "--bare", "-q", str(seed), str(bare)], check=True)
    preview_sha = subprocess.check_output(
        ["/usr/bin/git", "--git-dir", str(bare), "rev-parse", "refs/heads/preview"], text=True).strip()
    helper_root = Path("/tmp") / ("p049-" + secrets.token_hex(4))
    helper = helper_root / "apps" / "hunter-git-credential"
    helper.parent.mkdir(parents=True, mode=0o700)
    helper.write_text("#!/bin/sh\n# hunter-forge.token\nexit 0\n")
    helper.chmod(0o700)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def _json(self, code, payload):
            raw = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            return json.loads(raw.decode()) if raw else {}

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == prefix + "/branches/preview":
                self._json(200, {"commit": {"sha": self.server.preview_sha}})
                return
            if path == prefix + "/pulls":
                self._json(200, self.server.pulls)
                return
            self._json(404, {"message": "missing"})

        def do_POST(self):
            path = urlsplit(self.path).path
            body = self._body()
            if path != prefix + "/pulls":
                self._json(404, {"message": "missing"})
                return
            tip = subprocess.check_output(
                ["/usr/bin/git", "--git-dir", self.server.bare, "rev-parse",
                 "refs/heads/" + body["head"]], text=True).strip()
            pull = {
                "number": len(self.server.pulls) + 1,
                "state": "open", "draft": True, "title": body.get("title"),
                "merge_commit_sha": None,
                "base": {"ref": body.get("base"), "sha": self.server.preview_sha,
                         "repo": {"full_name": repo}},
                "head": {"ref": body.get("head"), "sha": tip, "repo": {"full_name": repo}},
            }
            self.server.pulls.append(pull)
            self.server.posts.append({
                "path": path, "body": body,
                "authorization": self.headers.get("Authorization"),
            })
            if len(self.server.posts) == 1:
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
            self._json(201, pull)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.preview_sha = preview_sha
    server.bare = str(bare)
    server.pulls = []
    server.posts = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        monkeypatch.setenv("APP_FORGE_BASE_URL", f"http://127.0.0.1:{port}/api/v1")
        monkeypatch.setenv("APP_FORGE_TOKEN", "fixture-hunter-token")
        monkeypatch.setenv("BASE_PROJECT_GIT_CREDENTIAL_HELPER", str(helper))
        issue = {"number": 44, "state": "open", "title": "闭环", "body": "requirements",
                 "updated_at": "2026-12-28T06:39:00Z", "labels": [{"name": "preview-demand"}],
                 "pull_request": None, "user": {"login": "layho"}}

        def same_page(location, query, _token):
            assert location == repo
            assert query["labels"] == "preview-demand" and query["state"] == "open"
            return [dict(issue)], False

        opened = datetime(2026, 12, 28, 6, 55, 6, tzinfo=timezone.utc)
        assert poll(service_socket, app, fetch=same_page, clock=lambda: opened) == {"preview-demand": 1}
        events = call("events", token=app)["events"]
        assert len(events) == 1 and events[0]["external_id"] == "44"
        assert events[0]["payload"]["url"] == f"http://127.0.0.1:{port}/{repo}/issues/44"
        task = events[0]["task"]
        with sqlite3.connect(database) as db:
            pending = db.execute(
                "SELECT id, project, environment, task, state, trigger FROM executions").fetchall()
        assert len(pending) == 1
        execution_id, project_name, environment, pending_task, state, trigger = pending[0]
        assert (project_name, environment, pending_task, state, trigger) == (
            "hunter", "preview", task, "pending", "development")
        forge = Forge(repo)
        forge.remote = str(bare)
        workspaces = tmp_path / "workspaces"
        bridge = Project(service_socket, app, repo, workspaces, forge=forge)
        checkout = bridge.prepare(task)
        branch = task_branch(task)
        assert checkout == bridge.root / task
        assert git(checkout, "branch", "--show-current") == branch
        assert git(checkout, "rev-parse", "refs/agent/baseline") == preview_sha
        assert subprocess.check_output(
            ["/usr/bin/git", "-C", str(checkout), "remote"], text=True).strip() == ""
        home = tmp_path / "agent-home"
        codex_home = tmp_path / "codex-home"
        home.mkdir()
        codex_home.mkdir()
        session = "33333333-3333-3333-3333-333333333333"

        def worker_turn(_binary, worktree, _home, _codex_home, prompt, **options):
            assert worktree == checkout
            assert "requirements" in prompt
            options["on_session"](session)
            (worktree / "feature.txt").write_text("added\n")
            return Turn(session, "changed", {})

        result = run_once(
            service_socket, executor, workspace_root=workspaces, binary=home, home=home,
            codex_home=codex_home, run_turn=worker_turn,
            check_command=[sys.executable, "-c",
                           "from pathlib import Path; assert Path('feature.txt').read_text() == 'added\\n'"])
        assert result == {"execution": execution_id, "outcome": "completed"}
        assert ipc(service_socket, "/v1/execution/claim", token=executor, data={})["assignment"] is None
        head = git(checkout, "rev-parse", "HEAD")
        assert head != preview_sha
        assert call("identity", token=app) == {
            "host": "test-host", "project": "hunter", "environment": "preview", "repository": repo,
        }
        job = call("execution/checked", token=app)["jobs"][0]
        assert job["id"] == execution_id and job["task"] == task and job["checked_head"] == head
        monkeypatch.setattr("deploy.agent_service.project.verify_ready", lambda *_args, **_kwargs: None)
        forge.ready = lambda pr, _branch, _head: pr
        forge.candidate = lambda _pr: {"base": preview_sha}
        try:
            published = bridge.publish(job)
        except OSError:
            published = bridge.publish(job)
        assert published is None
        again = bridge.publish(job)
        assert again is None
        assert len(server.posts) == 1 and len(server.pulls) == 1
        posted = server.posts[0]
        assert posted["path"] == prefix + "/pulls"
        assert posted["authorization"] == "token fixture-hunter-token"
        assert posted["body"]["head"] == branch and posted["body"]["base"] == "preview"
        assert posted["body"]["title"].startswith("WIP:")
        opened_pull = server.pulls[0]
        assert opened_pull["state"] == "open" and opened_pull["draft"] is True
        assert opened_pull["head"]["ref"] == branch and opened_pull["head"]["sha"] == head
        assert opened_pull["base"]["ref"] == "preview"
        assert opened_pull["head"]["repo"]["full_name"] == repo
        assert opened_pull["base"]["repo"]["full_name"] == repo
        assert subprocess.check_output(
            ["/usr/bin/git", "--git-dir", str(bare), "rev-parse", "refs/heads/" + branch],
            text=True).strip() == head
        assert subprocess.check_output(
            ["/usr/bin/git", "--git-dir", str(bare), "for-each-ref", "--format=%(refname)",
             "refs/heads/agent"], text=True).split() == ["refs/heads/" + branch]
        with sqlite3.connect(database) as db:
            bound = db.execute(
                """SELECT e.id, e.project, e.environment, e.task, e.state, p.repository
                   FROM executions e JOIN projects p ON p.id = e.project WHERE e.id = ?""",
                (execution_id,)).fetchone()
            assert db.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 1
        assert bound == (execution_id, "hunter", "preview", task, "completed", repo)
        assert call("execution/checked", token=app)["jobs"] == [job]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        shutil.rmtree(helper_root, ignore_errors=True)


def test_explicit_feedback_mirror_mapping_stays_in_project(service):
    call, provision, _, _, _, _ = service
    token = provision("app", "preview", "example/a")
    provision("other", "preview", "example/b")
    for app, version in (("app", "a"), ("other", "b")):
        call("source", project=app, source="issues", kind="github", location=f"example/{version}",
             scope="agent-ready", environment="preview")
    call("source", project="app", source="feedback", kind="feedback", location="https://example.com/feedback",
         scope="agent-ready", environment="preview")
    opened = call("events", token=token, source="feedback", external_id="f33", event_id="open", payload={})
    with pytest.raises(RequestError, match="missing from this project"):
        call("source/link", project="other", source="issues", external_id="33", task=opened["task"])
    call("source/link", project="app", source="issues", external_id="33", task=opened["task"])
    mirror = call("events", token=token, source="issues", external_id="33", event_id="mirror-created", payload={})
    assert mirror["task"] == opened["task"]


def test_periodic_poll_retry_is_independent_and_resumes_after_failure(tmp_path, monkeypatch):
    monkeypatch.delenv("APP_FORGE_PROVIDER", raising=False)
    monkeypatch.delenv("APP_GITEA_POLL_SECONDS", raising=False)
    monkeypatch.delenv("APP_ISSUE_POLL_SECONDS", raising=False)
    from deploy.agent_service.polling import reconcile

    tokens = (tmp_path / "token1", tmp_path / "token2")
    for token in tokens:
        token.touch(mode=0o600)
        token.write_text(token.name)
    calls = []

    class Stop:
        ticks = 0

        def is_set(self):
            return self.ticks > 120

        def wait(self, _seconds):
            self.ticks += 1

    stop = Stop()

    def poll_once(_socket, token, _github):
        calls.append((stop.ticks, token))
        if token == "token1" and stop.ticks == 0:
            raise RuntimeError("upstream failed")

    reconcile(tmp_path / "unused.sock", [(token, None) for token in tokens], stop,
              clock=lambda: stop.ticks, poll_once=poll_once)
    assert calls == [(0, "token1"), (0, "token2"), (60, "token1"), (60, "token2"),
                     (120, "token1"), (120, "token2")]


def test_gitea_poll_waits_ten_seconds_and_failures_still_start_at_sixty(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.delenv("APP_GITEA_POLL_SECONDS", raising=False)
    from deploy.agent_service.polling import normal_interval, reconcile, schedule

    assert normal_interval("gitea") == 10
    monkeypatch.setenv("APP_GITEA_POLL_SECONDS", "15")
    assert normal_interval("gitea") == 15
    monkeypatch.setenv("APP_GITEA_POLL_SECONDS", "1")
    assert normal_interval("gitea") == 10
    monkeypatch.delenv("APP_GITEA_POLL_SECONDS", raising=False)
    described = schedule("gitea", "2026-12-10T00:00:00Z")
    assert described["interval_seconds"] == 10
    assert described["last_polled_at"] == "2026-12-10T00:00:00Z"
    assert "60" in described["next_trigger"] and "900" in described["next_trigger"]

    tokens = (tmp_path / "token1", tmp_path / "token2")
    for token in tokens:
        token.touch(mode=0o600)
        token.write_text(token.name)
    calls = []

    class Stop:
        ticks = 0

        def is_set(self):
            return self.ticks > 60

        def wait(self, _seconds):
            self.ticks += 1

    stop = Stop()

    def poll_once(_socket, token, _github):
        calls.append((stop.ticks, token))
        if token == "token1" and stop.ticks == 0:
            raise RuntimeError("upstream failed")

    reconcile(tmp_path / "unused.sock", [(token, None) for token in tokens], stop,
              clock=lambda: stop.ticks, poll_once=poll_once)
    assert calls[0] == (0, "token1") and calls[1] == (0, "token2")
    assert calls[2] == (10, "token2")
    assert (60, "token1") in calls
    assert (10, "token1") not in calls


def test_gitea_watch_stays_in_process_and_backs_off(monkeypatch):
    monkeypatch.delenv("APP_GITEA_POLL_SECONDS", raising=False)
    from deploy.agent_service.github import watch

    calls = []
    delays = []

    def poll_once(*_args):
        calls.append(len(calls))
        if len(calls) == 1:
            raise RuntimeError("down")
        return {"issues": 0}

    watch(Path("/unused"), "app", None, poll_once=poll_once, sleep=delays.append,
          stop=lambda: len(delays) >= 2)
    assert delays == [60, 10]


def test_mac_ci_results_require_runner_scope_and_keep_superseded_evidence(service):
    call, provision, process, start, _, _ = service
    app = provision("a", "preview", "example/a")
    other = provision("b", "preview", "example/b")
    call("source", project="a", source="issues", kind="github", location="example/a",
         scope="agent-ready", environment="preview")
    task = call("events", token=app, source="issues", external_id="1", event_id="opened", payload={})["task"]
    runner = call("macci/credential", project="a", environment="preview", enabled=True)["token"]
    other_runner = call("macci/credential", project="b", environment="preview", enabled=True)["token"]
    candidate = dict(repository="example/a", project="a", environment="preview", task=task,
                     pr=12, head="1" * 40, base="2" * 40, merge="3" * 40, tree="4" * 40)
    assert call("macci/candidate", **candidate) == call("macci/candidate", **candidate)
    exact = {k: candidate[k] for k in ("repository", "pr", "head", "base", "merge", "tree")}
    assert call("macci/resolve", token=runner, **exact) == candidate
    report = dict(candidate, run_id="a" * 32, state="failure", phase="pytest-failed",
                  started_at=1, finished_at=2, failures=[])
    with pytest.raises(RequestError, match="out of scope"):
        call("macci/results", token=app, **report)
    with pytest.raises(RequestError, match="out of scope"):
        call("macci/results", token=other_runner, **report)
    with pytest.raises(RequestError, match="does not match"):
        call("macci/results", token=runner, **{**report, "tree": "f" * 40})
    first = call("macci/results", token=runner, **report)
    process.kill()
    process.wait(timeout=5)
    start()
    assert call("macci/results", token=runner, **report) == first
    assert call("macci/results", token=app)["results"] == [{**first, "current": True, **report}]
    assert call("macci/results", token=other)["results"] == []
    latest = dict(candidate, head="5" * 40, merge="6" * 40, tree="7" * 40)
    call("macci/candidate", **latest)
    with pytest.raises(RequestError, match="not queued"):
        call("macci/resolve", token=runner, **exact)
    assert call("macci/results", token=app)["results"][0]["current"] is False
    with pytest.raises(RequestError, match="different result"):
        call("macci/results", token=runner, **dict(report, state="success", phase="passed"))
    terminal = dict(report, **latest)
    terminal.update(run_id="b" * 32, state="success", phase="passed")
    second = call("macci/results", token=runner, **terminal)
    with pytest.raises(RequestError, match="missing"):
        call("macci/results/ack", token=other, sequence=second["sequence"])
    call("macci/results/ack", token=app, sequence=first["sequence"])
    assert call("macci/results", token=app)["results"] == [{**second, "current": True, **terminal}]


def test_installed_runner_contract_delivers_without_retesting_on_mirror_failure(service, tmp_path, monkeypatch):
    from deploy.macci import runner

    call, provision, process, start, socket, _ = service
    repo = "layho/web-app-init-base-env"
    app = provision("base", "preview", repo)
    call("source", project="base", source="issues", kind="github", location=repo,
         scope="agent-ready", environment="preview")
    task = call("events", token=app, source="issues", external_id="1", event_id="opened", payload={})["task"]
    token = call("macci/credential", project="base", environment="preview", enabled=True)["token"]
    binding = dict(repository=repo, project="base", environment="preview", task=task, pr=12,
                   head="1" * 40, base="2" * 40, merge="3" * 40, tree="4" * 40)
    call("macci/candidate", **binding)
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    secret_path = tmp_path / "runner-token"
    secret_path.touch(mode=0o600)
    secret_path.write_text(token)
    routes = tmp_path / "agent-service.json"
    routes.touch(mode=0o600)
    import json
    routes.write_text(json.dumps({repo: {"socket": str(socket), "token_file": str(secret_path)}}))

    worker = runner.ManagedReceipts()
    candidate = binding["head"], binding["base"], binding["merge"]
    upstream_broken = True

    def upstream(_token, path, _data=None):
        if path.endswith("/git/commits/" + candidate[2]):
            if upstream_broken:
                raise OSError("network interrupted")
            return {"parents": [{"sha": candidate[1]}, {"sha": candidate[0]}],
                    "tree": {"sha": binding["tree"]}}
        if path.endswith("/branches/preview"):
            return {"commit": {"sha": candidate[1]}}
        if path.endswith("/pulls/12"):
            return {"head": {"sha": candidate[0], "repo": {"full_name": repo}},
                    "base": {"sha": candidate[1], "ref": "preview"}, "merge_commit_sha": candidate[2],
                    "state": "open", "draft": False, "author_association": "OWNER", "number": 12}
        if "/statuses" in path:
            raise OSError("GitHub mirror unavailable")
        pytest.fail(path)

    monkeypatch.setattr(runner, "api", upstream)
    upstream_broken = False
    assert worker.resolve(repo, 12, candidate, "github-token") == binding
    receipt = {**binding, "run_id": "a" * 32, "state": "success", "phase": "passed",
               "started_at": 1, "finished_at": 2, "failures": []}
    worker.persist(receipt)
    upstream_broken = True
    assert not worker.flush("github-token")
    assert call("macci/results", token=app)["results"] == []
    process.kill()
    process.wait(timeout=5)
    start()
    upstream_broken = False
    worker = runner.ManagedReceipts()
    assert worker.resolve(repo, 12, candidate, "github-token") is None
    assert not worker.flush("github-token")
    first = call("macci/results", token=app)["results"]
    assert len(first) == 1 and first[0]["run_id"] == receipt["run_id"]

    mirrored = []
    monkeypatch.setattr(runner.ManagedReceipts, "mirror", lambda _self, _token, row: mirrored.append(row))

    def unexpected_direct(*_args):
        pytest.fail("acknowledged direct receipt must not be resent")

    monkeypatch.setattr(runner.ManagedReceipts, "request", unexpected_direct)
    assert worker.flush("github-token")
    assert mirrored == [receipt]
    assert call("macci/results", token=app)["results"] == first


def test_managed_fetch_retries_only_acknowledged_exact_transport_failures(tmp_path, monkeypatch):
    from deploy.macci import runner

    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "api", lambda *_: {"tree": {"sha": "4" * 40}})
    repo = "example/a"
    candidate = tuple(char * 40 for char in "123")
    identity = dict(repository=repo, pr=1, head=candidate[0], base=candidate[1],
                    merge=candidate[2], tree="4" * 40, project="a", environment="preview", task="7")
    monkeypatch.setattr(runner.ManagedReceipts, "request", lambda *_: identity)
    worker = runner.ManagedReceipts()
    for index in range(3):
        assert worker.resolve(repo, 1, candidate, "token") == identity
        report = {**identity, "run_id": str(index) * 32, "phase": "fetch-failed"}
        worker.persist(report)
        assert worker.resolve(repo, 1, candidate, "token") is None
        with worker.database() as db:
            import json
            db.execute("UPDATE terminal SET verified=?, direct=1 WHERE run_id=?",
                       (json.dumps(report), report["run_id"]))
        assert worker.resolve(repo, 1, candidate, "token") is None
        with worker.database() as db:
            db.execute("UPDATE terminal SET github=1 WHERE run_id=?", (report["run_id"],))
        worker = runner.ManagedReceipts()
    assert worker.resolve(repo, 1, candidate, "token") is None
    with worker.database() as db:
        assert db.execute("SELECT COUNT(*) FROM fetch_attempts").fetchone()[0] == 2
        assert db.execute("SELECT run_id FROM terminal").fetchone()[0] == "2" * 32


def test_isolated_fetch_uses_scoped_child_credentials_without_argv_or_traces(tmp_path, monkeypatch):
    import base64
    import io
    from deploy.macci import runner

    monkeypatch.setattr(runner, "ISOLATED", True)
    calls = []
    monkeypatch.setattr(runner, "run", lambda command, _log, **kw: calls.append((command, kw["env"])))
    token = "scoped-test-credential"
    runner.fetch_merge_ref(tmp_path, "example/a", 1, io.StringIO(), {
        "GIT_CURL_VERBOSE": "1", "GIT_TRACE_CURL": "1", "GIT_CONFIG_PARAMETERS": "inherited",
        "HTTPS_PROXY": "http://localhost:7897",
    }, token=token)
    [(args, env)] = calls
    assert args[-2:] == ["https://github.com/example/a.git", "refs/pull/1/merge"]
    assert token not in " ".join(args)
    assert env["GIT_CONFIG_VALUE_1"] == "Authorization: Basic " + base64.b64encode(
        ("x-access-token:" + token).encode()).decode()
    assert env["GIT_CONFIG_VALUE_2"] == "false"
    assert set(env).isdisjoint({"GIT_CURL_VERBOSE", "GIT_TRACE_CURL", "GIT_CONFIG_PARAMETERS"})
    assert env["HTTPS_PROXY"] == "http://localhost:7897"


def test_execution_routes_current_macci_failure_to_original_session(service, tmp_path):
    from deploy.agent_service.codex import Turn
    from deploy.agent_service.executor import run_once
    from deploy.agent_service.project import git, task_branch

    call, provision, _, _, socket, _ = service
    app = provision("a", "preview", "example/a")
    other = provision("b", "preview", "example/b")
    call("resources", account="account1", concurrency=1)
    for agent in ("codex1", "codex2"):
        call("resources", agent=agent, vendor="codex", account="account1", model=None, effort=None, enabled=True)
    worker = call("execution/credential", agent="codex1", enabled=True)["token"]
    second = call("execution/credential", agent="codex2", enabled=True)["token"]
    for project, agent in (("a", "codex1"), ("a", "codex2"), ("b", "codex2")):
        call("execution/grant", project=project, environment="preview", agent=agent, enabled=True)
    call("source", project="a", source="issues", kind="github", location="example/a",
         scope="ready", environment="preview")
    call("execution/automatic", project="a", environment="preview", enabled=True)
    origin = call("events", token=app, source="issues", external_id="4", event_id="opened",
                  payload={"title": "Add feature"})
    with pytest.raises(RequestError, match="outside this application"):
        call("execution/request", token=other, sequence=origin["sequence"])
    task_dir = tmp_path / "a" / "preview" / origin["task"]
    task_dir.mkdir(parents=True)
    git(task_dir, "init", "-b", task_branch(origin["task"]))
    subprocess.run(["/usr/bin/git", "-C", str(task_dir), "-c", "user.name=Test",
                    "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                    "commit", "--allow-empty", "-m", "seed"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(task_dir), "update-ref", "refs/agent/baseline", "HEAD"], check=True)
    session = "11111111-1111-1111-1111-111111111111"
    observed = []

    def worker_turn(_binary, worktree, _home, _codex_home, prompt, **options):
        assert worktree == task_dir
        assert "Add feature" in prompt
        assert ipc(socket, "/v1/execution/claim", token=second, data={})["assignment"] is None
        options["on_session"](session)
        (worktree / "feature.txt").write_text("added\n")
        observed.append((prompt, options["session"]))
        return Turn(session, "changed", {})

    kwargs = dict(workspace_root=tmp_path, binary=tmp_path, home=tmp_path,
                  codex_home=tmp_path, run_turn=worker_turn,
                  check_command=[sys.executable, "-c",
                                 "from pathlib import Path; assert Path('feature.txt').read_text() == 'added\\n'"])
    result = run_once(socket, worker, **kwargs)
    assert result["outcome"] == "completed"
    job = call("execution/request", token=app, sequence=origin["sequence"])
    assert result["execution"] == job["execution"]

    candidate = dict(repository="example/a", project="a", environment="preview", task=origin["task"],
                     pr=4, head="a" * 40, base="b" * 40, merge="c" * 40, tree="d" * 40)
    call("macci/candidate", **candidate)
    runner = call("macci/credential", project="a", environment="preview", enabled=True)["token"]
    failure = dict(candidate, run_id="e" * 32, state="failure", phase="pytest-failed",
                   started_at=1, finished_at=2, failures=[{"test": "test_triggered"}])
    call("macci/results", token=runner, **failure)
    call("macci/results", token=runner, **failure)
    assert ipc(socket, "/v1/execution/claim", token=second, data={})["reason"] == "empty"
    repair = run_once(socket, worker, **kwargs)
    assert repair["execution"] != job["execution"]
    assert repair["outcome"] == "completed"
    assert [item[1] for item in observed] == [None, session]
    assert "test_triggered" in observed[1][0]
    newer = {**candidate, "head": "f" * 40, "merge": "1" * 40}
    call("macci/candidate", **newer)
    call("macci/results", token=runner, **{**failure, "run_id": "2" * 32})
    assert ipc(socket, "/v1/execution/claim", token=worker, data={})["reason"] == "empty"


@pytest.mark.parametrize("managed", [False, True])
def test_checked_worker_scopes_mac_ci_handoff_to_actual_committed_head(service, tmp_path, managed):
    import subprocess

    from deploy.agent_service.codex import Turn
    from deploy.agent_service.executor import run_once
    from deploy.agent_service.project import git, task_branch

    call, provision, _, _, socket, _ = service
    if managed:
        identity = _lifecycle_identity("example/checked")
        registered = call("application/lifecycle/register", project="checked", identity=identity,
                          registration_request_id=str(uuid4()))
        scope = dict(identity=identity, registration_generation=registered["registration_generation"])
        app = secrets.token_urlsafe(32)
        call("application/lifecycle/credential", body={**scope, "project": "checked", "token": app,
             "credential_request_id": str(uuid4())})
        call("enroll", token=app, repository="example/checked", environment="preview")
    else:
        app = provision("checked", "preview", "example/checked")
    other = provision("other", "preview", "example/other")
    call("resources", account="shared", concurrency=1)
    call("resources", agent="codex", vendor="codex", account="shared", model=None, effort=None, enabled=True)
    worker = call("execution/credential", agent="codex", enabled=True)["token"]
    if managed:
        call("application/lifecycle/grant", **scope, agent="codex", enabled=True)
        call("application/lifecycle/source", body={**scope, "operation_id": str(uuid4()), "source": "issues",
             "kind": "github", "location": "example/checked", "scope": "ready"})
    else:
        call("execution/grant", project="checked", environment="preview", agent="codex", enabled=True)
        call("source", project="checked", source="issues", kind="github", location="example/checked",
             scope="ready", environment="preview")
    source = call("events", token=app, source="issues", external_id="7", event_id="opened",
                  payload={"title": "[V0.8.1] 可识别的任务名称"})
    call("execution/request", token=app, sequence=source["sequence"])
    branch = task_branch(source["task"])
    checkout = tmp_path / "checked" / "preview" / source["task"]
    checkout.mkdir(parents=True)
    git(checkout, "init", "-b", branch)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "-c", "user.name=Test",
                    "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                    "commit", "--allow-empty", "-m", "seed"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "update-ref", "refs/agent/baseline", "HEAD"], check=True)
    session = "11111111-1111-1111-1111-111111111111"

    def make_change(_binary, worktree, *_args, **options):
        (worktree / "feature.txt").write_text("tested")
        options["on_session"](session)
        return Turn(session, "changed", {})

    outcome = run_once(
        socket, worker, workspace_root=tmp_path, home=tmp_path, binary=tmp_path, codex_home=tmp_path,
        run_turn=make_change, check_command=[sys.executable, "-c",
            "from pathlib import Path; assert Path('feature.txt').read_text() == 'tested'"],
    )
    head = git(checkout, "rev-parse", "HEAD")
    assert call("execution/checked", token=app)["jobs"] == [
        {"id": outcome["execution"], "task": source["task"], "checked_head": head,
         "title": "[V0.8.1] 可识别的任务名称"}
    ]
    exact = dict(pr=7, head=head, base="b" * 40, merge="c" * 40, tree="d" * 40)
    with pytest.raises(RequestError, match="scoped local check"):
        call("execution/delivered", token=other, id=outcome["execution"], candidate=exact)
    with pytest.raises(RequestError, match="scoped local check"):
        call("execution/delivered", token=app, id=outcome["execution"], candidate={**exact, "head": "f" * 40})
    accepted = call("execution/delivered", token=app, id=outcome["execution"], candidate=exact)
    assert call("execution/delivered", token=app, id=outcome["execution"], candidate=exact) == accepted
    assert call("execution/checked", token=app)["jobs"] == []


def test_actions_exact_candidate_failure_reassigns_the_checked_head(service, tmp_path):
    import subprocess

    from deploy.agent_service.codex import Turn
    from deploy.agent_service.executor import run_once
    from deploy.agent_service.project import git, task_branch

    call, provision, _, _, socket, _ = service
    app = provision("repair", "preview", "example/repair")
    call("resources", account="shared", concurrency=1)
    call("resources", agent="codex", vendor="codex", account="shared", model=None, effort=None, enabled=True)
    worker = call("execution/credential", agent="codex", enabled=True)["token"]
    call("execution/grant", project="repair", environment="preview", agent="codex", enabled=True)
    call("source", project="repair", source="issues", kind="github", location="example/repair",
         scope="ready", environment="preview")
    source = call("events", token=app, source="issues", external_id="9", event_id="opened",
                  payload={"title": "Repair the failing candidate"})
    call("execution/request", token=app, sequence=source["sequence"])
    checkout = tmp_path / "repair" / "preview" / source["task"]
    checkout.mkdir(parents=True)
    git(checkout, "init", "-b", task_branch(source["task"]))
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "-c", "user.name=Test",
                    "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                    "commit", "--allow-empty", "-m", "seed"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "update-ref", "refs/agent/baseline", "HEAD"], check=True)
    session = "22222222-2222-2222-2222-222222222222"

    def make_change(_binary, worktree, *_args, **options):
        (worktree / "feature.txt").write_text("repair")
        options["on_session"](session)
        return Turn(session, "changed", {})

    outcome = run_once(
        socket, worker, workspace_root=tmp_path, home=tmp_path, binary=tmp_path, codex_home=tmp_path,
        run_turn=make_change, check_command=[sys.executable, "-c",
            "from pathlib import Path; assert Path('feature.txt').read_text() == 'repair'"],
    )
    head = git(checkout, "rev-parse", "HEAD")
    fields = dict(id=outcome["execution"], run_id="348", pr=9, head=head, base="b" * 40,
                  merge="c" * 40, tree="d" * 40, phase="pytest-failed",
                  failures=[{"file": "tests/test_demo.py", "test": "test_one"}])
    with pytest.raises(RequestError, match="unrepairable actions phase"):
        call("execution/repair", token=app, **{**fields, "phase": "lint-failed"})
    created = call("execution/repair", token=app, **fields)
    assert created["state"] == "pending"
    assert call("execution/repair", token=app, **fields) == created
    assert call("execution/checked", token=app)["jobs"] == []
    assignment = ipc(socket, "/v1/execution/claim", token=worker, data={})["assignment"]
    assert assignment["id"] == created["execution"]
    assert assignment["task"] == source["task"]


def test_development_owner_handoff_is_persistent_and_requires_drain(service):
    call, provision, process, start, socket, _ = service
    binding = dict(project="scope", environment="preview")
    app = provision("scope", "preview", "example/repo")
    call("source", **binding, source="issues", kind="github", location="example/repo", scope="ready")
    call("execution/automatic", **binding, enabled=True)
    assert call("execution/handoff", **binding, expected=None, owner="source") == {"owner": "source"}
    item = call("events", token=app, source="issues", external_id="1", event_id="first", payload={})
    with pytest.raises(RequestError, match="does not own"):
        call("execution/request", token=app, sequence=item["sequence"])
    with pytest.raises(RequestError, match="drain"):
        call("execution/handoff", **binding, expected="source", owner="project")
    call("resources", account="shared", concurrency=1)
    call("resources", agent="codex", vendor="codex", account="shared", model=None, effort=None, enabled=True)
    worker = call("execution/credential", agent="codex", enabled=True)["token"]
    call("execution/grant", **binding, agent="codex", enabled=True)
    job = ipc(socket, "/v1/execution/claim", token=worker, data={})["assignment"]
    fence = {key: job[key] for key in ("id", "generation", "lease")}
    call("execution/finish", token=worker, **fence, outcome="completed")
    assert call("execution/handoff", **binding, expected="source", owner="project") == {"owner": "project"}
    process.terminate()
    process.wait(timeout=5)
    start()
    item = call("events", token=app, source="issues", external_id="2", event_id="second", payload={})
    assert ipc(socket, "/v1/execution/claim", token=worker, data={})["assignment"] is None
    call("execution/request", token=app, sequence=item["sequence"])
    assert ipc(socket, "/v1/execution/claim", token=worker, data={})["assignment"]["task"] == item["task"]


def test_w04_per_project_slot_blocks_competing_candidates_and_allows_replay(service):
    call, provision, _, _, socket, _ = service
    app = provision("queue", "preview", "example/queue")
    other = provision("other", "preview", "example/queue")
    binding = dict(project="queue", environment="preview")
    call("source", **binding, source="issues", kind="github", location="example/queue", scope="ready")
    call("resources", account="shared", concurrency=1)
    call("resources", agent="codex", vendor="codex", account="shared", model=None, effort=None, enabled=True)
    worker = call("execution/credential", agent="codex", enabled=True)["token"]
    call("execution/grant", **binding, agent="codex", enabled=True)
    checked = []
    for number in (1, 2):
        event = call("events", token=app, source="issues", external_id=str(number),
                     event_id=f"event-{number}", payload={})
        call("execution/request", token=app, sequence=event["sequence"])
        job = ipc(socket, "/v1/execution/claim", token=worker, data={})["assignment"]
        fence = {key: job[key] for key in ("id", "generation", "lease")}
        candidate = dict(pr=number, head=str(number) * 40, base="b" * 40,
                         merge=("c" if number == 1 else "d") * 40, tree="e" * 40)
        call("execution/checked", token=worker, head=candidate["head"], **fence)
        checked.append((job, candidate))
    first, second = checked
    initial = call("execution/delivered", token=app, id=first[0]["id"], candidate=first[1])
    assert call("execution/checked", token=app)["jobs"] == []
    with pytest.raises(RequestError, match="owns the project delivery slot"):
        call("execution/delivered", token=app, id=second[0]["id"], candidate=second[1])
    assert call("macci/published", token=app, merge=first[1]["merge"]) == {"released": False}
    runner = call("macci/credential", **binding, enabled=True)["token"]
    call("macci/results", token=runner, **binding, **first[1], repository="example/queue",
         task=first[0]["task"], run_id="a" * 32, state="success", phase="passed",
         started_at=1, finished_at=2, failures=[])
    assert call("macci/published", token=other, merge=first[1]["merge"]) == {"released": False}
    assert call("macci/published", token=app, merge=first[1]["merge"]) == {"released": True}
    assert call("execution/delivered", token=app, id=first[0]["id"], candidate=first[1]) == initial
    assert call("execution/checked", token=app)["jobs"][0]["id"] == second[0]["id"]
    assert "candidate" in call("execution/delivered", token=app, id=second[0]["id"], candidate=second[1])


def test_success_receipt_releases_slot_for_the_next_check(service):
    call, provision, _, _, socket, _ = service
    app = provision("queue", "preview", "example/queue")
    other = provision("other", "preview", "example/queue")
    binding = dict(project="queue", environment="preview")
    call("source", **binding, source="issues", kind="github", location="example/queue", scope="ready")
    call("resources", account="shared", concurrency=1)
    call("resources", agent="codex", vendor="codex", account="shared", model=None, effort=None, enabled=True)
    worker = call("execution/credential", agent="codex", enabled=True)["token"]
    call("execution/grant", **binding, agent="codex", enabled=True)
    checked = []
    for number in (1, 2):
        event = call("events", token=app, source="issues", external_id=str(number),
                     event_id=f"event-{number}", payload={})
        call("execution/request", token=app, sequence=event["sequence"])
        job = ipc(socket, "/v1/execution/claim", token=worker, data={})["assignment"]
        fence = {key: job[key] for key in ("id", "generation", "lease")}
        candidate = dict(pr=number, head=str(number) * 40, base="b" * 40,
                         merge=("c" if number == 1 else "d") * 40, tree="e" * 40)
        call("execution/checked", token=worker, head=candidate["head"], **fence)
        checked.append((job, candidate))
    first, second = checked
    call("execution/delivered", token=app, id=first[0]["id"], candidate=first[1])
    waiting = call("execution/checked", token=app)
    assert waiting["jobs"] == []
    assert waiting["slot"]["merge"] == first[1]["merge"]
    with pytest.raises(RequestError, match="does not match a current candidate"):
        call("execution/actions-receipt", token=app, **{**first[1], "tree": "f" * 40, "run_id": "322"})
    with pytest.raises(RequestError, match="does not match a current candidate"):
        call("execution/actions-receipt", token=other, **{**first[1], "run_id": "322"})
    recorded = call("execution/actions-receipt", token=app, **{**first[1], "run_id": "322"})
    assert call("execution/actions-receipt", token=app, **{**first[1], "run_id": "322"}) == recorded
    released = call("execution/checked", token=app)
    assert "slot" not in released
    assert released["jobs"][0]["id"] == second[0]["id"]
    assert call("macci/published", token=app, merge=first[1]["merge"]) == {"released": False}


def test_superseded_slot_candidate_releases_the_queue(service):
    call, provision, _, _, socket, _ = service
    app = provision("queue", "preview", "example/queue")
    binding = dict(project="queue", environment="preview")
    call("source", **binding, source="issues", kind="github", location="example/queue", scope="ready")
    call("resources", account="shared", concurrency=1)
    call("resources", agent="codex", vendor="codex", account="shared", model=None, effort=None, enabled=True)
    worker = call("execution/credential", agent="codex", enabled=True)["token"]
    call("execution/grant", **binding, agent="codex", enabled=True)
    checked = []
    for number in (1, 2):
        event = call("events", token=app, source="issues", external_id=str(number),
                     event_id=f"event-{number}", payload={})
        call("execution/request", token=app, sequence=event["sequence"])
        job = ipc(socket, "/v1/execution/claim", token=worker, data={})["assignment"]
        fence = {key: job[key] for key in ("id", "generation", "lease")}
        candidate = dict(pr=number, head=str(number) * 40, base="b" * 40,
                         merge=("c" if number == 1 else "d") * 40, tree="e" * 40)
        call("execution/checked", token=worker, head=candidate["head"], **fence)
        checked.append((job, candidate))
    first, second = checked
    call("execution/delivered", token=app, id=first[0]["id"], candidate=first[1])
    assert call("execution/checked", token=app)["jobs"] == []
    call("macci/candidate", repository="example/queue", **binding, task=first[0]["task"],
         pr=9, head="f" * 40, base="b" * 40, merge="a" * 40, tree="d" * 40)
    released = call("execution/checked", token=app)
    assert "slot" not in released
    assert released["jobs"][0]["id"] == second[0]["id"]


def test_w04_worker_shares_capacity_fairly_across_project_backlogs(service):
    call, provision, _, _, socket, _ = service
    call("resources", account="shared", concurrency=1)
    call("resources", agent="codex", vendor="codex", account="shared", model=None, effort=None, enabled=True)
    worker = call("execution/credential", agent="codex", enabled=True)["token"]
    for name, count in (("first", 2), ("second", 1)):
        repo = f"example/{name}"
        app = provision(name, "preview", repo)
        binding = dict(project=name, environment="preview")
        call("execution/grant", **binding, agent="codex", enabled=True)
        call("source", **binding, source="issues", kind="github", location=repo, scope="ready")
        for index in range(count):
            event = call("events", token=app, source="issues", event_id=f"event-{index}",
                         external_id=str(index), payload={})
            call("execution/request", token=app, sequence=event["sequence"])
    claimed = []
    for _ in range(3):
        job = ipc(socket, "/v1/execution/claim", token=worker, data={})["assignment"]
        claimed.append(job["project"])
        fence = {key: job[key] for key in ("id", "generation", "lease")}
        call("execution/finish", token=worker, **fence, outcome="completed")
    assert claimed == ["first", "second", "first"]


def provision_recovery(service):
    call, provision, _, _, socket, _ = service
    binding = {"project": "recovery", "environment": "preview"}
    app = provision("recovery", "preview", "example/recovery")
    call("source", **binding, source="issues", kind="github", location="example/recovery", scope="ready")
    call("resources", concurrency=3)
    tokens = {}
    for account in ("shared", "backup"):
        call("resources", account=account, concurrency=2)
    for name, account in (("first", "shared"), ("sibling", "shared"), ("backup", "backup")):
        call("resources", agent=name, vendor="codex", account=account, model=None, effort=None, enabled=True)
        tokens[name] = call("execution/credential", agent=name, enabled=True)["token"]
        call("execution/grant", **binding, agent=name, enabled=True)
    event = call("events", token=app, source="issues", external_id="1", event_id="open", payload={})
    call("execution/request", token=app, sequence=event["sequence"])
    original = ipc(socket, "/v1/execution/claim", token=tokens["first"], data={})["assignment"]
    return call, tokens, original


def test_quota_backoff_applies_to_whole_account_and_other_account_claims(service):
    call, tokens, original = provision_recovery(service)
    socket = service[4]
    fence = {key: original[key] for key in ("id", "generation", "lease")}
    call("execution/heartbeat", token=tokens["first"], **fence, session="11111111-1111-1111-1111-111111111111")
    assert call("execution/defer", token=tokens["first"], **fence, reason="provider_quota") == {"state": "pending"}
    sibling = ipc(socket, "/v1/execution/claim", token=tokens["sibling"], data={})
    assert sibling == {"assignment": None, "reason": "account_cooldown"}
    replacement = ipc(socket, "/v1/execution/claim", token=tokens["backup"], data={})["assignment"]
    assert replacement["id"] == original["id"]
    assert replacement["recovered_from"] == "provider_quota"
    assert replacement["generation"] == original["generation"] + 1
    assert replacement["session"] is None
    with pytest.raises(RequestError, match="expired"):
        call("execution/finish", token=tokens["first"], **fence, outcome="completed")


@pytest.mark.parametrize("service", [True], indirect=True)
def test_expired_worker_is_reclaimed_only_after_inherited_guard_released(service):
    import sqlite3

    from deploy.agent_service.execution import hold_guard

    call, tokens, original = provision_recovery(service)
    socket = service[4]
    guard = original["guard"]
    path = socket.parent / "guards" / guard["path"]
    with hold_guard(path, guard["inode"]) as descriptor:
        # This child inherits the workspace guard, as the provider CLI does.
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 pass_fds=(descriptor,))
    try:
        with sqlite3.connect(socket.parent / "state/state.sqlite3") as db:
            db.execute("UPDATE executions SET expires=1 WHERE id=?", (original["id"],))
        assert ipc(socket, "/v1/execution/claim", token=tokens["backup"], data={})["assignment"] is None
    finally:
        child.terminate()
        child.wait(timeout=3)
    replacement = ipc(socket, "/v1/execution/claim", token=tokens["first"], data={})["assignment"]
    assert replacement["guard"] == guard
    assert replacement["recovered_from"] == "executor_interrupted"
    assert replacement["generation"] == original["generation"] + 1
    fence = {key: original[key] for key in ("id", "generation", "lease")}
    with pytest.raises(RequestError, match="expired"):
        call("execution/finish", token=tokens["first"], **fence, outcome="completed")


def test_web_pool_actions_and_exact_acceptance_use_scoped_service_tokens(service, monkeypatch):
    from fastapi.testclient import TestClient

    from app import auth
    from app.main import app as web

    call, provision, _, _, socket, _ = service
    web_token = provision("web", "preview", "example/web")
    other_token = provision("other", "preview", "example/other")
    root = socket.parent
    scoped = root / "web-token"
    scoped.touch(mode=0o600)
    scoped.write_text(web_token)
    monkeypatch.setenv("BASE_AGENT_SOCKET", str(socket))
    monkeypatch.setenv("BASE_AGENT_APP_TOKEN_FILE", str(scoped))
    monkeypatch.delenv("BASE_AGENT_CONTROLLER_TOKEN_FILE", raising=False)
    web_route = "/api/hostops/v1/agent-pool"
    client = TestClient(web)
    assert client.get(web_route + "/project").status_code == 401
    assert client.get(web_route + "/capabilities").status_code == 401
    monkeypatch.setattr(auth, "authorize_session", lambda *_: "admin")
    capability = web_route + "/capabilities"
    def assert_capabilities_initializing():
        value = client.get(capability).json()
        assert value == {"host_management": False, "application_agent": False,
                         "host_diagnostics": False, "available": False, "stale": True,
                         "snapshot_state": "initializing"}
    assert_capabilities_initializing()
    for path in ("hosts", "policy", "modules", "local-services", "local-services/macci/logs", "tasks", "audit", "integration-audit"):
        assert client.get("/api/hostops/v1/" + path).status_code == 403
    assert client.post("/api/hostops/v1/local-services/macci/action", json={"action": "run"}).status_code == 403
    assert client.get(web_route).status_code == 503
    assert client.get(web_route + "/project").json()["project"] == "web"
    monkeypatch.setenv("BASE_AGENT_CONTROLLER_TOKEN_FILE", str(scoped))
    assert_capabilities_initializing()
    monkeypatch.setenv("BASE_AGENT_CONTROLLER_TOKEN_FILE", str(root / "controller"))
    monkeypatch.setenv("HOSTOPS_ENABLED", "true")
    monkeypatch.setenv("HOSTOPS_HOST_ID", "test-host")
    monkeypatch.setenv("HOSTOPS_AGENT_TOKEN", "a" * 40)
    assert_capabilities_initializing()
    assert client.get("/api/hostops/v1/hosts").json()["hosts"][0]["state"] == "never_seen"
    pool = client.get(web_route)
    assert pool.status_code == 200 and pool.headers["cache-control"] == "no-store"
    assert {row["project"] for row in pool.json()["applications"]} == {"web", "other"}
    assert "credential" not in pool.text
    assert client.post(web_route, json={"action": "resources", "values": {"concurrency": 2}}).json()["concurrency"] == 2
    binding = dict(project="web", environment="preview")
    budget_url = web_route + "/github-budget"
    monkeypatch.delenv("BASE_GITHUB_BUDGET_ENABLED", raising=False)
    assert client.get(budget_url).json()["runtime"] == "disabled"
    monkeypatch.setenv("BASE_GITHUB_BUDGET_ENABLED", "true")
    assert client.get(budget_url).json()["missing"] == ["core", "feedback"]
    call("github/budget/bind", **binding, consumer="core", subject="test-user", reserve=3)
    assert client.get(budget_url).json()["missing"] == ["feedback"]
    call("github/budget/bind", **binding, consumer="feedback", subject="test-user", reserve=3)
    assert client.get(budget_url).json()["runtime"] == "enabled"
    call("source", **binding, source="issues", kind="github", location="example/web", scope="ready")
    event = call("events", token=web_token, source="issues", external_id="1", event_id="open", payload={})
    job = call("execution/request", token=web_token, sequence=event["sequence"])["execution"]
    url = web_route + "/project"
    assert client.post(url, json={"action": "run", "values": {"id": job}}).json()["state"] == "pending"
    instruction = {"action": "instruction", "values": {"id": job, "instruction_id": "web-1", "text": "Keep tests."}}
    assert client.post(url, json=instruction).json() == client.post(url, json=instruction).json()
    assert client.get(url).json()["logs"][0]["stage"] == "instruction_queued"
    with pytest.raises(RequestError, match="outside this project"):
        call("execution/instruction", token=other_token, **instruction["values"])
    exact = dict(pr=1, head="a" * 40, base="b" * 40, merge="c" * 40, tree="d" * 40)
    action = {"action": "accept", "values": {"merge": exact["merge"]}}
    assert client.post(url, json=action).status_code == 409
    runner = call("macci/credential", **binding, enabled=True)["token"]
    call("macci/candidate", **binding, **exact, repository="example/web", task=event["task"])
    call("macci/results", token=runner, **binding, **exact, repository="example/web", task=event["task"],
         run_id="e" * 32, state="success", phase="passed", started_at=1, finished_at=2, failures=[])
    call("delivery/report", token=web_token, merge=exact["merge"], state="preview")
    assert client.post(url, json=action).json()["delivery"]["state"] == "accepted"
    assert client.post(url, json=action).json()["delivery"]["state"] == "accepted"
    call("delivery/report", token=web_token, merge=exact["merge"], state="complete")
    assert client.get(url).json()["delivery"]["state"] == "complete"
    busy = client.post(web_route, json={"action": "application_control", "values": {
        "project": "web", "environment": "preview", "action": "remove"}})
    assert busy.status_code == 409 and "running tasks" in busy.text
    removed = client.post(web_route, json={"action": "application_control", "values": {
        "project": "other", "environment": "preview", "action": "remove"}})
    assert removed.status_code == 200
    assert "other" not in {row["project"] for row in removed.json()["applications"]}
    assert any(row["action"] == "application-remove" and row["project"] == "other"
               for row in removed.json()["registration_audit"])
    call("credential", **binding, enabled=False)
    assert_capabilities_initializing()
    assert client.get(url).status_code == 503
    monkeypatch.setenv("BASE_AGENT_SOCKET", str(root / "offline.sock"))
    assert_capabilities_initializing()
    assert client.get("/api/hostops/v1/hosts").status_code == 200
    monkeypatch.delenv("BASE_AGENT_CONTROLLER_TOKEN_FILE")
    assert client.get(capability).json()["host_management"] is False
    assert client.get("/api/hostops/v1/hosts").status_code == 403


def test_feedback_activity_returns_only_the_registered_preview_issue_and_candidate(service):
    call, provision, *_ = service
    repo = "layho/web-app-init-base-env"
    binding = {"project": "base", "environment": "preview"}
    app = provision("base", "preview", repo)
    main = provision("base", "main", repo)
    other = provision("other", "preview", "example/other")
    call("source", **binding, source="feedback-issues", kind="github", location=repo, scope="preview-demand")
    call("source", **binding, source="unrelated", kind="github", location=repo, scope="other-tasks")
    event = call("events", token=app, source="feedback-issues", external_id="323", event_id="feedback", payload={})
    call("events", token=app, source="unrelated", external_id="999", event_id="other", payload={})
    exact = dict(pr=324, head="a" * 40, base="b" * 40, merge="c" * 40, tree="d" * 40)
    call("macci/candidate", **binding, **exact, repository=repo, task=event["task"])
    reports = call("execution/feedback", token=app)["feedback"]
    assert len(reports) == 1
    assert (reports[0]["external_id"], reports[0]["pr"], reports[0]["head"], reports[0]["merge"]) == (
        "323", 324, exact["head"], exact["merge"],
    )
    assert call("execution/feedback", token=main) == call("execution/feedback", token=other) == {"feedback": []}


def test_pending_followup_uses_backup_when_original_agent_is_unavailable(service):
    call, tokens, original = provision_recovery(service)
    socket = service[4]
    app = call("credential", project="recovery", environment="preview", enabled=True)["token"]
    call("enroll", token=app, repository="example/recovery", environment="preview")
    fence = {key: original[key] for key in ("id", "generation", "lease")}
    call("execution/finish", token=tokens["first"], **fence, outcome="completed")
    instruction = call("execution/instruction", token=app, id=original["id"],
                       instruction_id="follow-1", text="Keep the original changes.")
    assert ipc(socket, "/v1/execution/claim", token=tokens["backup"], data={})["assignment"] is None
    call("resources", agent="first", vendor="codex", account="shared", model=None, effort=None, enabled=False)
    assigned = ipc(socket, "/v1/execution/claim", token=tokens["backup"], data={})["assignment"]
    assert assigned["id"] == instruction["execution"]
    assert assigned["recovered_from"] == "preferred_agent_unavailable"
    assert assigned["session"] is None


def test_scheduling_priority_order_and_policy_persistence(service):
    call, provision, process, start, socket, _ = service
    binding = {"project": "scheduling", "environment": "preview"}
    app = provision("scheduling", "preview", "example/scheduling")
    call("source", **binding, source="issues", kind="github", location="example/scheduling", scope="ready")
    call("resources", concurrency=3)
    tokens = {}
    for account in ("deepseek-acct", "grok-acct", "codex-acct"):
        call("resources", account=account, concurrency=1)
    for name, account in (("deepseek", "deepseek-acct"), ("grok", "grok-acct"), ("codex", "codex-acct")):
        call("resources", agent=name, vendor="codex", account=account, model=None, effort=None, enabled=True)
        tokens[name] = call("execution/credential", agent=name, enabled=True)["token"]
        call("execution/grant", **binding, agent=name, enabled=True)
    # Executors poll before work arrives; presence is what makes them schedulable.
    for name in ("deepseek", "grok", "codex"):
        assert ipc(socket, "/v1/execution/claim", token=tokens[name], data={})["assignment"] is None
    event = call("events", token=app, source="issues", external_id="1", event_id="open",
                 payload={"title": "优先级任务"})
    call("execution/request", token=app, sequence=event["sequence"])
    assert ipc(socket, "/v1/execution/claim", token=tokens["codex"], data={}) == {
        "assignment": None, "reason": "priority_wait"}
    assert ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={}) == {
        "assignment": None, "reason": "priority_wait"}
    first = ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"]
    assert first["task"] == event["task"]
    fence = {key: first[key] for key in ("id", "generation", "lease")}
    call("execution/finish", token=tokens["deepseek"], **fence, outcome="completed")
    call("scheduling", priorities=[{"agent": "codex", "priority": 0},
                                   {"agent": "grok", "priority": 1},
                                   {"agent": "deepseek", "priority": 2}],
         parallel_enabled=False, max_parallel=5)
    # New top-priority executor polls, then the old top-priority instance must yield.
    assert ipc(socket, "/v1/execution/claim", token=tokens["codex"], data={})["assignment"] is None
    event2 = call("events", token=app, source="issues", external_id="2", event_id="open2",
                  payload={"title": "第二个任务"})
    call("execution/request", token=app, sequence=event2["sequence"])
    assert ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={}) == {
        "assignment": None, "reason": "priority_wait"}
    second = ipc(socket, "/v1/execution/claim", token=tokens["codex"], data={})["assignment"]
    assert second["task"] == event2["task"]
    assert ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={}) == {
        "assignment": None, "reason": "parallel_disabled"}
    pool = call("pool")
    codex = next(agent for agent in pool["agents"] if agent["id"] == "codex")
    assert codex["status"] == "busy"
    assert codex["current_task_title"] == "第二个任务"
    assert pool["scheduling"]["max_parallel"] == 5
    assert pool["scheduling"]["parallel_enabled"] == 0
    process.terminate()
    process.wait(timeout=5)
    start()
    pool = call("pool")
    assert {agent["id"]: agent["priority"] for agent in pool["agents"]} == {
        "codex": 0, "grok": 1, "deepseek": 2}
    assert pool["scheduling"]["max_parallel"] == 5
    assert pool["scheduling"]["parallel_enabled"] == 0


def test_web_pause_holds_lease_until_worker_stops_then_resumes_with_new_fence(service):
    call, tokens, original = provision_recovery(service)
    socket = service[4]
    app = call("credential", project="recovery", environment="preview", enabled=True)["token"]
    call("enroll", token=app, repository="example/recovery", environment="preview")
    job = original["id"]
    fence = {key: original[key] for key in ("id", "generation", "lease")}
    call("execution/heartbeat", token=tokens["first"], **fence, session="11111111-1111-1111-1111-111111111111")
    assert call("execution/control", token=app, id=job, action="pause")["state"] == "leased"
    with pytest.raises(RequestError, match="fully stopped"):
        call("execution/control", token=app, id=job, action="resume")
    with pytest.raises(RequestError, match="expired"):
        call("execution/heartbeat", token=tokens["first"], **fence, session=None)
    assert ipc(socket, "/v1/execution/claim", token=tokens["backup"], data={})["assignment"] is None
    assert call("execution/stop", token=tokens["first"], **fence) == {"state": "stopped"}
    assert call("execution/control", token=app, id=job, action="resume")["state"] == "pending"
    resumed = ipc(socket, "/v1/execution/claim", token=tokens["first"], data={})["assignment"]
    assert resumed["generation"] == fence["generation"] + 1
    assert resumed["id"] == job
    assert resumed["session"] == "11111111-1111-1111-1111-111111111111"
    with pytest.raises(RequestError, match="superseded"):
        call("execution/stop", token=tokens["first"], **fence)


def test_followup_check_replaces_stale_local_head_before_delivery(service):
    call, tokens, original = provision_recovery(service)
    socket = service[4]
    app = call("credential", project="recovery", environment="preview", enabled=True)["token"]
    call("enroll", token=app, repository="example/recovery", environment="preview")
    fence = {key: original[key] for key in ("id", "generation", "lease")}
    call("execution/checked", token=tokens["first"], head="a" * 40, **fence)
    new = call("execution/instruction", token=app, id=original["id"],
               instruction_id="refreshed-head", text="Update the feature.")
    claimed = ipc(socket, "/v1/execution/claim", token=tokens["first"], data={})["assignment"]
    newer = {key: claimed[key] for key in ("id", "generation", "lease")}
    assert newer["id"] == new["execution"]
    call("execution/checked", token=tokens["first"], head="b" * 40, **newer)
    assert [row["id"] for row in call("execution/checked", token=app)["jobs"]] == [newer["id"]]
    exact = {"pr": 1, "head": "a" * 40, "base": "c" * 40, "merge": "d" * 40, "tree": "e" * 40}
    with pytest.raises(RequestError, match="superseded"):
        call("execution/delivered", token=app, id=original["id"], candidate=exact)
    assert "candidate" in call("execution/delivered", token=app, id=newer["id"],
                               candidate={**exact, "head": "b" * 40})


def test_quota_stalls_do_not_consume_the_interruption_retry_budget(service):
    import sqlite3

    call, tokens, active = provision_recovery(service)
    socket = service[4]
    for _ in range(4):
        fence = {key: active[key] for key in ("id", "generation", "lease")}
        assert call("execution/defer", token=tokens["first"], **fence,
                    reason="provider_quota") == {"state": "pending"}
        with sqlite3.connect(socket.parent / "state/state.sqlite3") as db:
            db.execute("UPDATE executor_account_cooldowns SET until_epoch=1")
        active = ipc(socket, "/v1/execution/claim", token=tokens["first"], data={})["assignment"]
        assert active["generation"] == fence["generation"] + 1
    for expected in ("pending", "pending", "failed"):
        fence = {key: active[key] for key in ("id", "generation", "lease")}
        assert call("execution/defer", token=tokens["first"], **fence,
                    reason="executor_interrupted") == {"state": expected}
        if expected == "pending":
            active = ipc(socket, "/v1/execution/claim", token=tokens["first"], data={})["assignment"]


def test_shared_github_budget_recovers_and_keeps_scope(service):
    call, provision, process, start, _, _ = service
    tokens = {name: provision(name, "preview", "example/" + name) for name in ("a", "b", "c")}
    for name, subject, consumer in (
        ("a", "github-user-1", "source"), ("b", "github-user-1", "core"),
        ("b", "github-user-1", "delivery"), ("c", "github-installation-1", "core"),
    ):
        call("github/budget/bind", project=name, environment="preview", consumer=consumer,
             subject=subject, reserve=2)

    def acquire(project, consumer, bucket="core", critical=False):
        return call("github/budget/reserve", token=tokens[project], consumer=consumer, bucket=bucket,
                    operation="read", critical=critical)

    def complete(project, lease, **observation):
        return call("github/budget/finish", token=tokens[project], lease=lease, observation=observation)

    probe = acquire("a", "source")["lease"]
    now = int(time.time())
    with pytest.raises(RequestError, match="out of scope"):
        complete("b", probe, status=200)
    complete("a", probe, status=200, limit=5000, remaining=2, used=4998,
             reset=now + 500, expires=now + 500)
    assert acquire("b", "core", critical=True)["reason"] == "reserved"
    critical = acquire("b", "delivery", critical=True)["lease"]
    complete("b", critical, status=403, limit=5000, remaining=0, used=5000,
             reset=now + 500, expires=now + 500, retry_at=now + 505)
    assert acquire("b", "delivery", critical=True)["reason"] == "cooldown"
    independent = acquire("c", "core")
    assert independent["admitted"]
    complete("c", independent["lease"], status=200)
    graphql = acquire("b", "core", "graphql")
    assert graphql["admitted"]
    complete("b", graphql["lease"], status=403)
    next_graphql = acquire("b", "core", "graphql")["lease"]
    complete("b", next_graphql, status=429, throttle=2, retry_at=now + 60)
    assert acquire("a", "source", "search")["retry_at"] == now + 60
    with pytest.raises(RequestError, match="out of scope"):
        call("github/budget/host", token=tokens["a"])
    status = call("github/budget/status", token=tokens["a"])
    assert {row["project"] for row in status["metrics"]} == {"a"}
    assert all("subject" not in row for row in status["windows"])
    assert any(row["remaining"] == 0 and row["retry_at"] == now + 505 for row in status["windows"])
    process.terminate()
    process.wait(timeout=5)
    start()
    assert acquire("b", "delivery", critical=True)["retry_at"] == now + 505
    assert acquire("c", "core")["admitted"]


def test_github_cache_reuses_identical_get_and_preserves_authorization(service, tmp_path, monkeypatch):
    from email.message import Message
    from io import BytesIO
    import sqlite3
    from urllib.error import HTTPError
    from urllib.request import Request

    from app.github_budget import classify, json_read

    call, provision, _, _, socket, _ = service
    token = provision("repo", "preview", "example/repo")
    call("github/budget/bind", project="repo", environment="preview", consumer="core",
         subject="test-user", reserve=0)
    keyfile = tmp_path / "app-token"
    keyfile.write_text(token)
    keyfile.chmod(0o600)
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    monkeypatch.setenv("BASE_AGENT_SOCKET", str(socket))
    monkeypatch.setenv("BASE_AGENT_APP_TOKEN_FILE", str(keyfile))
    monkeypatch.setenv("BASE_GITHUB_BUDGET_ENABLED", "true")
    monkeypatch.setenv("BASE_GITHUB_READ_CACHE_DIR", str(cache))
    requests = []
    url = "https://api.github.com/repos/example/repo/issues"

    def opener(outbound):
        requests.append(outbound)
        headers = Message()
        headers["ETag"] = '"exact"'
        if outbound.get_header("If-none-match"):
            raise HTTPError(url, 304, "not modified", headers, BytesIO(b""))
        response = BytesIO(b'[{"number":1}]')
        response.status, response.headers = 200, headers
        return response

    def read(auth):
        return json_read(Request(url, headers={"Authorization": "Bearer " + auth}), opener, consumer="core")

    assert read("first") == read("first") == [{"number": 1}]
    assert len(requests) == 1
    assert read("second") == [{"number": 1}]
    assert len(requests) == 2
    with sqlite3.connect(cache / "reads.sqlite3") as db:
        db.execute("UPDATE reads SET checked=0")
    assert read("first") == [{"number": 1}]
    assert requests[-1].get_header("If-none-match") == '"exact"'
    metrics = call("github/budget/status", token=token)["metrics"]
    assert metrics[0]["requests"] == 3 and metrics[0]["cache_hits"] == 2
    assert "retry_at" not in classify(403, {}, now=100)
    assert 108 <= classify(429, {"Retry-After": "8"}, now=100)["retry_at"] <= 111
    observed = classify(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "960",
                              "Date": "Thu, 01 Jan 1970 00:15:00 GMT"}, now=100)
    assert observed["retry_at"] == 165 and observed["reset"] == 960


def test_budget_reserves_concurrency_for_mac_ci_under_three_app_load(service, tmp_path, monkeypatch):
    from email.message import Message
    from io import BytesIO
    from urllib.request import Request

    from deploy.macci import runner

    call, provision, _, _, socket, _ = service
    apps = {name: provision(name, "preview", "example/" + name) for name in ("a", "b", "c")}
    for project in apps:
        call("github/budget/bind", project=project, environment="preview", consumer="core",
             subject="same-user", reserve=5)

    def request_read(project):
        return call("github/budget/reserve", token=apps[project], consumer="core", bucket="core",
                    operation="read", critical=False)

    with ThreadPoolExecutor(max_workers=3) as workers:
        admissions = list(workers.map(request_read, apps))
    assert all(row["admitted"] for row in admissions)
    assert request_read("a")["reason"] == "concurrency"

    macci = call("macci/credential", project="a", environment="preview", enabled=True)["token"]
    call("github/budget/bind", project="a", environment="preview", consumer="macci",
         subject="same-user", reserve=5)
    token_file = tmp_path / "macci-token"
    token_file.touch(mode=0o600)
    token_file.write_text(macci)
    routes = tmp_path / "agent-service.json"
    routes.touch(mode=0o600)
    import json
    routes.write_text(json.dumps({"example/a": {"socket": str(socket), "token_file": str(token_file)}}))
    monkeypatch.setenv("BASE_GITHUB_BUDGET_ENABLED", "true")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "ISOLATED", True)
    monkeypatch.setattr(runner, "REPOS", {"example/a": {"preview"}})
    opened = []

    def fetch(outbound):
        opened.append(outbound.full_url)
        response = BytesIO(b'{"state":"success"}')
        response.status, response.headers = 200, Message()
        return response

    request = Request("https://api.github.com/repos/example/a/statuses/" + "a" * 40,
                      data=b"{}")
    with runner.github_open(request, fetch) as response:
        assert json.load(response) == {"state": "success"}
    assert opened == [request.full_url]
    host = call("github/budget/host")
    metric = next(row for row in host["metrics"] if row["consumer"] == "macci")
    assert metric["operation"] == "write" and metric["subject"] == "same-user" and metric["requests"] == 1


def _owner_pull(number, head, *, draft=False, repo="example/repo"):
    return {
        "number": number, "state": "open", "draft": draft,
        "base": {"ref": "preview", "repo": {"full_name": repo}},
        "head": {"ref": "fix/preview-task-sync-trust-store", "sha": head, "repo": {"full_name": repo}},
    }


def test_adopt_checked_binds_one_ready_pr_and_rejects_duplicates():
    from deploy.agent_service.project import Forge, ProjectError

    head = "a" * 40
    forge = Forge("example/repo")
    forge.api = lambda path, *fields: [_owner_pull(314, head)]
    assert forge.adopt_checked(head)["number"] == 314
    forge.api = lambda path, *fields: []
    assert forge.adopt_checked(head) is None
    forge.api = lambda path, *fields: [_owner_pull(314, head), _owner_pull(315, head)]
    with pytest.raises(ProjectError, match="multiple open PRs"):
        forge.adopt_checked(head)
    forge.api = lambda path, *fields: [_owner_pull(314, head, draft=True)]
    with pytest.raises(ProjectError, match="draft pull request"):
        forge.adopt_checked(head)
    invalid = _owner_pull(314, head)
    invalid["draft"] = "unknown"
    forge.api = lambda path, *fields: [invalid]
    with pytest.raises(ProjectError, match="draft state"):
        forge.adopt_checked(head)
    calls = {"n": 0}

    def full_page(path, *fields):
        calls["n"] += 1
        return [{}] * 100

    forge.api = full_page
    with pytest.raises(ProjectError, match="page limit"):
        forge.adopt_checked(head)
    assert calls["n"] == 10


def test_publish_adopts_existing_pr_without_opening_another(tmp_path):
    from deploy.agent_service.project import Forge, Project, git

    class Host(Project):
        def call(self, endpoint, data=None):
            if endpoint != "identity":
                raise AssertionError(endpoint)
            return {"repository": "example/repo", "environment": "preview", "project": "demo"}

    class Bridge(Forge):
        def __init__(self):
            super().__init__("example/repo")
            self.created = False
            self.pushed = False

        def api(self, path, *fields):
            return [_owner_pull(314, self.head)]

        def find(self, branch):
            return None

        def create(self, branch, title):
            self.created = True
            raise AssertionError("opened a second pull request")

        def pull(self, number):
            return _owner_pull(number, self.head)

        def preview_head(self):
            return self.base

        def candidate(self, pr):
            return {"pr": pr["number"], "head": self.head, "base": self.base,
                    "merge": "c" * 40, "tree": "d" * 40}

        def ready(self, pr, branch, head):
            raise AssertionError("ready changed an already reviewed pull request")

    forge = Bridge()
    project = Host(Path("/dev/null"), "token", "example/repo", tmp_path / "ws", forge=forge)
    task = "task314"
    checkout = project.root / task
    checkout.mkdir()
    git(checkout, "init", "-b", "agent/" + task)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "-c", "user.name=Test",
                    "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                    "commit", "--allow-empty", "-m", "base"], check=True)
    forge.base = git(checkout, "rev-parse", "HEAD")
    git(checkout, "update-ref", "refs/agent/baseline", forge.base)
    (checkout / "work.txt").write_text("work\n")
    git(checkout, "add", "--", "work.txt")
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "-c", "user.name=Test",
                    "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                    "commit", "-m", "head"], check=True)
    forge.head = git(checkout, "rev-parse", "HEAD")
    candidate = project.publish({"task": task, "checked_head": forge.head})
    assert candidate == {"pr": 314, "head": forge.head, "base": forge.base,
                         "merge": "c" * 40, "tree": "d" * 40}
    assert forge.created is False


def test_observed_quota_blocks_shared_account_but_not_other_account(service):
    call, tokens, original = provision_recovery(service)
    socket = service[4]
    reset = int(time.time()) + 3600
    windows = [{"used_percent": 100, "window_minutes": 300, "resets_at": reset}]
    assert call("execution/quota", token=tokens["first"], windows=windows)["observed"] <= reset
    assert ipc(socket, "/v1/execution/claim", token=tokens["sibling"], data={})["reason"] == "account_cooldown"
    with pytest.raises(RequestError):
        call("execution/quota", token=tokens["first"], windows=[{**windows[0], "used_percent": 101}])
    with pytest.raises(RequestError):
        call("execution/quota", windows=windows)
    fence = {key: original[key] for key in ("id", "generation", "lease")}
    call("execution/defer", token=tokens["first"], **fence, reason="provider_quota")
    assert ipc(socket, "/v1/execution/claim", token=tokens["backup"], data={})["assignment"]["id"] == original["id"]


def test_codex_quota_normalization_rejects_invalid_values():
    from deploy.agent_service.codex_quota import normalize
    window = {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": 1800000000}
    assert normalize({"rateLimits": {"primary": window}}) == [
        {"used_percent": 25, "window_minutes": 300, "resets_at": 1800000000}]
    assert normalize({"rateLimits": {"primary": {**window, "usedPercent": True}}}) == []
    assert normalize({"rateLimits": {"primary": {**window, "usedPercent": 101}}}) == []
    assert normalize({"rateLimits": None}) == []


def test_token_roles_cannot_cross_scopes(service):
    """A token issued for one role is rejected by routes of another role."""
    call, provision, _, _, socket, _ = service
    from app.agent_service_client import RequestError
    app = provision("scoped", "preview", "example/scoped")
    call("resources", account="acct-scope", concurrency=1)
    call("resources", agent="codex", vendor="codex", account="acct-scope",
         model=None, effort=None, enabled=True)
    worker = call("execution/credential", agent="codex", enabled=True)["token"]
    # Application token cannot claim/execute an execution.
    with pytest.raises(RequestError) as claim_error:
        call("execution/claim", token=app, **{})
    assert claim_error.value.status in {401, 403, 404}
    # Executor token cannot drive controller-only configuration.
    with pytest.raises(RequestError) as config_error:
        call("agent", token=worker, id="x", vendor="codex", account="acct", concurrency=1, enabled=True)
    assert config_error.value.status in {401, 403, 404}
    # Executor token cannot read application-scoped aggregated data.
    with pytest.raises(RequestError) as read_error:
        call("sessions", token=worker, after=0, limit=1)
    assert read_error.value.status in {401, 403, 404}


def test_forge_config_defaults_and_maps_gitea(monkeypatch):
    from deploy.agent_service import github as gh
    monkeypatch.delenv("APP_FORGE_BASE_URL", raising=False)
    monkeypatch.delenv("APP_FORGE_PROVIDER", raising=False)
    assert gh.forge_config() == ("https://api.github.com", "github")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    assert gh.forge_config() == ("http://127.0.0.1:3000/api/v1", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "not-a-url")
    with pytest.raises(RuntimeError, match="invalid forge base"):
        gh.forge_config()


def test_execution_history_lists_real_rows_only(service):
    call, provision, process, start, socket, command = service
    app = provision("hist", "preview", "example/hist")
    import time
    from deploy.agent_service import execution as ex
    # direct db-level check via the service is covered by the route; here we
    # assert the route exists and answers a list for an empty project.
    import sqlite3
    state = Path(process.args[command.index("--state") + 1])
    db = sqlite3.connect(str(state / "state.sqlite3"))
    db.row_factory = sqlite3.Row
    db.commit()
    class Principal:
        project = "hist"; environment = "preview"
    assert ex.history(db, Principal(), limit=5) == []
    db.close()


def test_project_forge_gitea_api_translates_gh_style_calls(monkeypatch):
    import json as json_module
    from urllib.request import Request
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_FORGE_TOKEN", "t" * 40)
    from deploy.agent_service import project as project_module
    forge = project_module.Forge("layho/demo")
    seen = {}
    class Reply:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, *args):
            return json_module.dumps([{"number": 1,
                "head": {"ref": "task/x", "repo": {"full_name": "layho/demo"}}}]).encode()
    class Opener:
        def open(self, request, timeout=None):
            seen["url"] = request.full_url
            seen["method"] = request.get_method()
            seen["body"] = request.data
            return Reply()
    monkeypatch.setattr(project_module, "build_opener", lambda *a: Opener(), raising=False)
    rows = forge.find("task/x")
    assert rows["number"] == 1
    assert seen["url"] == ("http://127.0.0.1:3000/api/v1/repos/layho/demo/pulls"
                           "?state=open&head=layho%3Atask%2Fx")
    assert seen["method"] == "GET"


def test_project_gitea_uses_title_draft_and_patch_ready(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    from deploy.agent_service import project as project_module
    forge = project_module.Forge("a/b")
    calls = []
    def api(path, *fields):
        calls.append((path, fields))
        if path.endswith("/pulls"):
            return {"number": 3, "title": "WIP: task", "draft": True}
        if path.endswith("/pulls/3"):
            return {"number": 3, "title": "task", "draft": False}
        return {"number": 3, "title": "task", "draft": True, "base": {"ref": "preview"},
                "head": {"ref": "task/x", "sha": "a" * 40, "repo": {"full_name": "a/b"}},
                "state": "open"}
    monkeypatch.setattr(forge, "api", api)
    created = forge.create("task/x", "task")
    assert calls[0][1][1] == "title=WIP: task"
    assert "-F" not in calls[0][1]
    state = {"number": 3, "title": "WIP: task", "draft": True}
    def pull(number):
        return dict(state)
    def api2(path, *fields):
        calls.append((path, fields))
        if "--method" in fields:
            state["title"] = "task"
            state["draft"] = False
            return {"number": 3, "title": "task", "draft": False}
        return dict(state)
    monkeypatch.setattr(forge, "pull", pull)
    monkeypatch.setattr(forge, "api", api2)
    monkeypatch.setattr(forge, "check_pull", lambda pr, branch, head=None: pr)
    pr = {"number": 3, "title": "WIP: task", "draft": True}
    ready = forge.ready(pr, "task/x", "a" * 40)
    assert ready["draft"] is False
    assert any(c[0].endswith("/pulls/3") and "--method" in c[1] for c in calls)


def test_foundation_preview_source_switches_to_gitea_without_touching_other_apps(tmp_path):
    from deploy.agent_service.store import Store

    store = Store(tmp_path / "state.sqlite3")
    store.initialize("test-host", secrets.token_urlsafe(32))
    with store.transaction() as db:
        store.register(db, "base", "preview", "layho/web-app-init-base-env")
        store.register(db, "base", "main", "layho/web-app-init-base-env")
        store.source(db, "base", "preview-demand", "github", "layho/web-app-init-base-env",
                     "preview-demand", "preview")
        store.source(db, "base", "main-demand", "github", "layho/web-app-init-base-env",
                     "main-demand", "main")
        store.register(db, "base-v070-soak-a", "preview", "layho/base-v070-soak-a")
        store.source(db, "base-v070-soak-a", "codex-trial", "github", "layho/base-v070-soak-a",
                     "codex-trial", "preview")
        store.register(db, "office-panel", "standalone", "example/panel")
        store.source(db, "office-panel", "issues", "github", "example/panel", "ready", "standalone")
    store.initialize("test-host")
    with store.transaction() as db:
        kinds = {(row["project"], row["id"]): row["kind"] for row in db.execute("SELECT project, id, kind FROM sources")}
    assert kinds[("base", "preview-demand")] == "gitea"
    assert kinds[("base", "main-demand")] == "gitea"
    assert kinds[("base-v070-soak-a", "codex-trial")] == "github"
    assert kinds[("office-panel", "issues")] == "github"


def test_gitea_kind_uses_loopback_and_github_kind_keeps_the_configured_forge(monkeypatch):
    from deploy.agent_service.github import forge_for, issue_url

    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    assert forge_for("gitea") == ("http://127.0.0.1:3000/api/v1", "gitea")
    assert forge_for("github") == ("http://127.0.0.1:3000/api/v1", "gitea")
    assert issue_url("layho/web-app-init-base-env", 5, "gitea") == (
        "http://127.0.0.1:3000/layho/web-app-init-base-env/issues/5"
    )
    monkeypatch.setenv("APP_FORGE_PROVIDER", "github")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "https://api.github.com")
    assert issue_url("a/b", 5, "github") == "https://github.com/a/b/issues/5"
    with pytest.raises(RuntimeError, match="loopback"):
        forge_for("gitea")


def test_trial_removal_checks_running_work_and_keeps_other_registrations(service):
    call, provision, _, _, _, _ = service
    soak = provision("base-v070-soak-a", "preview", "layho/base-v070-soak-a")
    provision("other-app", "standalone", "example/other-app")
    provision("office-panel", "standalone", "example/panel")
    call("source", project="base-v070-soak-a", source="codex-trial", kind="github",
         location="layho/base-v070-soak-a", scope="codex-trial", environment="preview")
    call("source", project="office-panel", source="issues", kind="github",
         location="example/panel", scope="ready", environment="standalone")
    call("execution/automatic", project="base-v070-soak-a", environment="preview", enabled=True)
    call("resources", account="shared-account", concurrency=1)
    call("resources", agent="codex-main", vendor="codex", account="shared-account",
         model=None, effort=None, enabled=True)
    call("execution/credential", agent="codex-main", enabled=True)
    call("execution/grant", project="base-v070-soak-a", environment="preview", agent="codex-main", enabled=True)
    call("github/budget/bind", project="base-v070-soak-a", environment="preview",
         consumer="source", subject="shared-subject", reserve=1)
    call("github/budget/bind", project="other-app", environment="standalone",
         consumer="source", subject="shared-subject", reserve=1)
    assert call("github/budget/reserve", token=soak, consumer="source", bucket="core",
                operation="read", critical=False)["admitted"] is True
    call("events", token=soak, source="codex-trial", external_id="10", event_id="opened",
         payload={"title": "trial"})
    for action in ("remove", "disable"):
        with pytest.raises(RequestError, match="running tasks"):
            call("application/control", project="base-v070-soak-a", environment="preview", action=action)
    with pytest.raises(RequestError, match="running tasks"):
        call("source/control", project="base-v070-soak-a", source="codex-trial",
             environment="preview", action="remove")
    job = call("execution/activity", token=soak)["executions"][0]
    assert job["state"] == "pending"
    call("execution/control", token=soak, id=job["id"], action="cancel")
    call("application/control", project="base-v070-soak-a", environment="preview", action="remove")
    pool = call("pool")
    assert {row["project"] for row in pool["applications"]} == {"other-app", "office-panel"}
    assert {(row["project"], row["kind"]) for row in pool["sources"]} == {("office-panel", "github")}
    assert any(row["id"] == "codex-main" for row in pool["agents"])
    assert any(row["id"] == "shared-account" for row in pool["accounts"])
    assert any(row["action"] == "application-remove" and row["project"] == "base-v070-soak-a"
               for row in pool["registration_audit"])
    budget = call("github/budget/host")
    assert all(row.get("project") != "base-v070-soak-a" for row in budget["windows"] + budget["metrics"])
    assert any(row.get("project") == "other-app" and row.get("subject") == "shared-subject"
               for row in budget["windows"])
    assert call("execution/credential", agent="codex-main", enabled=True)["token"]
    with pytest.raises(RequestError, match="formal application"):
        call("application/control", project="office-panel", environment="standalone", action="remove")
    restored = provision("base-v070-soak-a", "preview", "layho/base-v070-soak-a")
    visible = call("pool")
    assert any(row["project"] == "base-v070-soak-a" and row["suspended"] == 0
               for row in visible["applications"])
    assert all(row["id"] != "codex-trial" for row in visible["sources"])
    history = call("execution/activity", token=restored)
    assert any(row["state"] == "stopped" and row["reason"] == "operator_cancelled"
               for row in history["executions"])
    assert any(item.get("external_id") == "10" for item in call("events", token=restored)["events"])
    provision("base", "preview", "layho/web-app-init-base-env")
    call("source", project="base", source="issues", kind="github",
         location="layho/web-app-init-base-env", scope="preview-demand", environment="preview")
    with pytest.raises(RequestError, match="formal application"):
        call("application/control", project="base", environment="preview", action="disable")
    with pytest.raises(RequestError, match="formal task source"):
        call("source/control", project="base", source="issues", environment="preview", action="remove")
    assert call("source/control", project="base", source="issues", environment="preview",
                action="use_gitea")["kind"] == "gitea"
    recorded = next(row for row in call("pool")["sources"] if row["project"] == "base")
    assert recorded["kind"] == "gitea" and recorded["location"] == "layho/web-app-init-base-env"


def test_quota_reset_sets_backoff_and_recovery_resumes_original_session(service):
    import sqlite3
    import time

    call, tokens, original = provision_recovery(service)
    socket = service[4]
    session = "22222222-2222-2222-2222-222222222222"
    fence = {key: original[key] for key in ("id", "generation", "lease")}
    call("execution/heartbeat", token=tokens["first"], **fence, session=session)
    now = int(time.time())
    reset = now + 1800
    call("execution/quota", token=tokens["first"],
         windows=[{"used_percent": 100, "window_minutes": 300, "resets_at": reset}])
    assert call("execution/defer", token=tokens["first"], **fence, reason="provider_quota") == {"state": "pending"}
    with sqlite3.connect(socket.parent / "state/state.sqlite3") as db:
        until = db.execute(
            "SELECT until_epoch FROM executor_account_cooldowns WHERE account='shared'").fetchone()[0]
    assert now + 1700 <= until <= reset, until
    assert ipc(socket, "/v1/execution/claim", token=tokens["sibling"], data={}) == {
        "assignment": None, "reason": "account_cooldown"}
    # Provider reports recovered quota: pending deferrals must be released before
    # the earlier reset estimate expires, and the same agent resumes its session.
    call("execution/quota", token=tokens["first"],
         windows=[{"used_percent": 12, "window_minutes": 300, "resets_at": now + 3600}])
    resumed = ipc(socket, "/v1/execution/claim", token=tokens["first"], data={})["assignment"]
    assert resumed["id"] == original["id"]
    assert resumed["generation"] == original["generation"] + 1
    assert resumed["recovered_from"] == "provider_quota"
    assert resumed["session"] == session


def test_quota_backoff_is_bounded_for_far_future_reset(service):
    import sqlite3
    import time

    from deploy.agent_service.execution import QUOTA_MAX_BACKOFF_SECONDS

    call, tokens, original = provision_recovery(service)
    socket = service[4]
    fence = {key: original[key] for key in ("id", "generation", "lease")}
    now = int(time.time())
    call("execution/quota", token=tokens["first"],
         windows=[{"used_percent": 100, "window_minutes": 10080, "resets_at": now + 30 * 86400}])
    assert call("execution/defer", token=tokens["first"], **fence, reason="provider_quota") == {"state": "pending"}
    with sqlite3.connect(socket.parent / "state/state.sqlite3") as db:
        until = db.execute(
            "SELECT until_epoch FROM executor_account_cooldowns WHERE account='shared'").fetchone()[0]
    assert until <= now + QUOTA_MAX_BACKOFF_SECONDS + 5


def _open_task(call, app, binding, external_id, payload):
    event = call("events", token=app, source="issues", external_id=external_id,
                 event_id="event-" + external_id, payload=payload)
    call("execution/request", token=app, sequence=event["sequence"])
    return event


def _finish(call, token, assignment):
    fence = {key: assignment[key] for key in ("id", "generation", "lease")}
    call("execution/finish", token=token, **fence, outcome="completed")
    return fence


def test_dispatch_priority_parallel_quota_dependency_and_queue(service):
    """Real local Agent Service: priority, parallel work, quota handoff and queueing."""
    call, provision, process, start, socket, _ = service
    binding = {"project": "dispatch", "environment": "preview"}
    app = provision("dispatch", "preview", "example/dispatch")
    call("source", **binding, source="issues", kind="github", location="example/dispatch", scope="ready")
    call("resources", concurrency=3)
    tokens = {}
    for name in ("deepseek", "grok", "codex", "custom"):
        call("resources", account=name + "-acct", concurrency=1)
        call("resources", agent=name, vendor="codex", account=name + "-acct", model=None, effort=None, enabled=True)
        tokens[name] = call("execution/credential", agent=name, enabled=True)["token"]
        call("execution/grant", **binding, agent=name, enabled=True)
        assert ipc(socket, "/v1/execution/claim", token=tokens[name], data={})["assignment"] is None
    pool = call("pool")
    assert {row["id"]: row["priority"] for row in pool["agents"]} == {
        "deepseek": 0, "grok": 1, "codex": 2, "custom": 3}
    assert all(row["quota_state"] == "unknown" and row["claim_allowed"] is True for row in pool["agents"])
    assert all(row["status"] != "quota" for row in pool["agents"])
    call("resources", agent="custom", vendor="codex", account="custom-acct", model=None, effort=None, enabled=False)
    with pytest.raises(RequestError, match="disabled"):
        ipc(socket, "/v1/execution/claim", token=tokens["custom"], data={})
    call("resources", agent="custom", vendor="codex", account="custom-acct", model=None, effort=None, enabled=True)
    assert ipc(socket, "/v1/execution/claim", token=tokens["custom"], data={})["assignment"] is None
    with pytest.raises(RequestError, match="out of scope"):
        call("scheduling", token=app, parallel_enabled=False)

    single = _open_task(call, app, binding, "1", {"title": "单个任务"})
    assert ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={})["reason"] == "priority_wait"
    first = ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"]
    assert first["task"] == single["task"]
    _finish(call, tokens["deepseek"], first)

    left = _open_task(call, app, binding, "2", {"title": "并行甲"})
    right = _open_task(call, app, binding, "3", {"title": "并行乙"})
    held = ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"]
    other = ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={})["assignment"]
    assert {held["task"], other["task"]} == {left["task"], right["task"]}
    assert held["id"] != other["id"]
    busy = next(row for row in call("pool")["agents"] if row["id"] == "deepseek")
    assert busy["status"] == "busy" and busy["claim_allowed"] is False
    assert busy["current_task_title"] in {"并行甲", "并行乙"}
    _finish(call, tokens["deepseek"], held)
    _finish(call, tokens["grok"], other)

    earlier = _open_task(call, app, binding, "4", {"title": "前置任务"})
    blocked = _open_task(call, app, binding, "5", {"title": "后续任务", "depends_on": ["4"]})
    leading = ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"]
    assert leading["task"] == earlier["task"]
    assert ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={})["reason"] == "dependency_wait"
    pending = next(row for row in call("execution/activity", token=app)["executions"] if row["task"] == blocked["task"])
    assert pending["state"] == "pending" and pending["hold_reason"] == "dependency_wait"
    _finish(call, tokens["deepseek"], leading)
    assert ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={})["reason"] == "priority_wait"
    followed = ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"]
    assert followed["task"] == blocked["task"]
    _finish(call, tokens["deepseek"], followed)

    shared = {"paths": ["src/app.py"]}
    conflict_a = _open_task(call, app, binding, "6", {"title": "冲突甲", **shared})
    conflict_b = _open_task(call, app, binding, "7", {"title": "冲突乙", **shared})
    owner = ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"]
    assert owner["task"] == conflict_a["task"]
    assert ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={})["reason"] == "conflict_wait"
    _finish(call, tokens["deepseek"], owner)
    assert ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={})["reason"] == "priority_wait"
    second = ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"]
    assert second["task"] == conflict_b["task"]
    _finish(call, tokens["deepseek"], second)

    quota_task = _open_task(call, app, binding, "8", {"title": "额度转派"})
    active = ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"]
    fence = {key: active[key] for key in ("id", "generation", "lease")}
    session = "33333333-3333-3333-3333-333333333333"
    call("execution/heartbeat", token=tokens["deepseek"], **fence, session=session)
    call("execution/quota", token=tokens["deepseek"],
         windows=[{"used_percent": 100, "window_minutes": 300, "resets_at": int(time.time()) + 3600}])
    exhausted = next(row for row in call("pool")["agents"] if row["id"] == "deepseek")
    assert exhausted["quota_state"] == "exhausted" and exhausted["quota_resets_at"]
    assert exhausted["status"] == "busy"
    assert call("execution/defer", token=tokens["deepseek"], **fence, reason="provider_quota")["state"] == "pending"
    cooled = next(row for row in call("pool")["agents"] if row["id"] == "deepseek")
    assert cooled["status"] == "quota" and cooled["claim_allowed"] is False
    assert ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["reason"] == "account_cooldown"
    taken = ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={})["assignment"]
    assert taken["id"] == active["id"] and taken["task"] == quota_task["task"]
    assert taken["recovered_from"] == "provider_quota" and taken["session"] is None
    assert taken["continuation"]["from_agent"] == "deepseek"
    assert taken["continuation"]["branch"] == "agent/" + quota_task["task"]
    assert taken["continuation"]["previous_session"] == session
    call("execution/quota", token=tokens["deepseek"],
         windows=[{"used_percent": 10, "window_minutes": 300, "resets_at": int(time.time()) + 3600}])
    assert ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"] is None
    grok_fence = {key: taken[key] for key in ("id", "generation", "lease")}
    call("execution/quota", token=tokens["grok"],
         windows=[{"used_percent": 100, "window_minutes": 300, "resets_at": int(time.time()) + 3600}])
    assert call("execution/defer", token=tokens["grok"], **grok_fence, reason="provider_quota")["state"] == "pending"
    inherited = ipc(socket, "/v1/execution/claim", token=tokens["codex"], data={})["assignment"]
    assert inherited["id"] == active["id"] and inherited["continuation"]["from_agent"] == "grok"
    assert ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"] is None
    timeline = next(row for row in call("execution/activity", token=app)["executions"] if row["id"] == active["id"])
    assert [item["stage"] for item in timeline["timeline"]] == [
        "claimed", "session_opened", "provider_quota", "claimed", "reassigned", "provider_quota", "claimed", "reassigned"]
    _finish(call, tokens["codex"], inherited)
    call("execution/quota", token=tokens["grok"],
         windows=[{"used_percent": 10, "window_minutes": 300, "resets_at": int(time.time()) + 3600}])

    call("scheduling", quota_skip=False)
    pinned = _open_task(call, app, binding, "10", {"title": "额度不跳过"})
    pinned_lease = ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"]
    assert pinned_lease["task"] == pinned["task"]
    pinned_fence = {key: pinned_lease[key] for key in ("id", "generation", "lease")}
    call("execution/quota", token=tokens["deepseek"],
         windows=[{"used_percent": 100, "window_minutes": 300, "resets_at": int(time.time()) + 3600}])
    assert call("execution/defer", token=tokens["deepseek"], **pinned_fence, reason="provider_quota")["state"] == "pending"
    assert ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={})["assignment"] is None
    independent = _open_task(call, app, binding, "11", {"title": "额度不阻塞"})
    moved = ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={})["assignment"]
    assert moved["task"] == independent["task"]
    _finish(call, tokens["grok"], moved)
    call("execution/quota", token=tokens["deepseek"],
         windows=[{"used_percent": 10, "window_minutes": 300, "resets_at": int(time.time()) + 3600}])
    released = ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"]
    assert released["id"] == pinned_lease["id"]
    assert released["recovered_from"] == "provider_quota"
    _finish(call, tokens["deepseek"], released)
    call("scheduling", quota_skip=True)

    queued = _open_task(call, app, binding, "9", {"title": "全体不可用"})
    for name in ("deepseek", "grok", "codex", "custom"):
        call("execution/quota", token=tokens[name],
             windows=[{"used_percent": 100, "window_minutes": 300, "resets_at": int(time.time()) + 3600}])
        assert ipc(socket, "/v1/execution/claim", token=tokens[name], data={})["reason"] == "account_cooldown"
    waiting = call("execution/activity", token=app)["executions"]
    assert next(row for row in waiting if row["task"] == queued["task"])["state"] == "pending"
    call("execution/quota", token=tokens["codex"],
         windows=[{"used_percent": 5, "window_minutes": 300, "resets_at": int(time.time()) + 3600}])
    resumed = ipc(socket, "/v1/execution/claim", token=tokens["codex"], data={})["assignment"]
    assert resumed["task"] == queued["task"]
    call("scheduling", max_parallel=4, parallel_enabled=True)
    process.terminate()
    process.wait(timeout=5)
    start()
    restored = call("pool")
    assert restored["scheduling"]["max_parallel"] == 4
    assert restored["scheduling"]["parallel_enabled"] == 1
    assert {row["id"]: row["priority"] for row in restored["agents"]}["custom"] == 3
    still = next(row for row in call("execution/activity", token=app)["executions"] if row["id"] == resumed["id"])
    assert still["state"] == "leased" and still["agent"] == "codex"
    call("execution/quota", token=tokens["deepseek"],
         windows=[{"used_percent": 5, "window_minutes": 300, "resets_at": int(time.time()) + 3600}])
    assert ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"] is None
    renewed = {key: resumed[key] for key in ("id", "generation", "lease")}
    assert "expires" in call("execution/heartbeat", token=tokens["codex"], **renewed, session=None)


@pytest.mark.parametrize("service", [True], indirect=True)
def test_dispatch_restores_session_then_hands_work_to_the_next_agent(service):
    import sqlite3

    call, provision, _, _, socket, _ = service
    binding = {"project": "recover", "environment": "preview"}
    app = provision("recover", "preview", "example/recover")
    call("source", **binding, source="issues", kind="github", location="example/recover", scope="ready")
    call("resources", concurrency=3)
    tokens = {}
    for name in ("deepseek", "grok"):
        call("resources", account=name + "-acct", concurrency=1)
        call("resources", agent=name, vendor="codex", account=name + "-acct", model=None, effort=None, enabled=True)
        tokens[name] = call("execution/credential", agent=name, enabled=True)["token"]
        call("execution/grant", **binding, agent=name, enabled=True)
        ipc(socket, "/v1/execution/claim", token=tokens[name], data={})
    event = _open_task(call, app, binding, "1", {"title": "中断恢复"})
    original = ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"]
    fence = {key: original[key] for key in ("id", "generation", "lease")}
    session = "44444444-4444-4444-4444-444444444444"
    call("execution/heartbeat", token=tokens["deepseek"], **fence, session=session)
    call("scheduling", reassign_on_recovery_failure=False)
    with sqlite3.connect(socket.parent / "state/state.sqlite3") as db:
        db.execute("UPDATE executions SET expires=1 WHERE id=?", (original["id"],))
        db.execute("UPDATE executor_presence SET seen=1 WHERE agent='deepseek'")
    assert ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={})["assignment"] is None
    held = next(row for row in call("execution/activity", token=app)["executions"] if row["id"] == original["id"])
    assert held["state"] == "pending" and held["reason"] == "executor_interrupted"
    restored = ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"]
    assert restored["id"] == original["id"] and restored["session"] == session
    assert restored["recovered_from"] == "executor_interrupted"
    assert restored["continuation"]["previous_session"] == session
    restored_fence = {key: restored[key] for key in ("id", "generation", "lease")}
    with sqlite3.connect(socket.parent / "state/state.sqlite3") as db:
        db.execute("UPDATE executions SET expires=1 WHERE id=?", (original["id"],))
        db.execute("UPDATE executor_presence SET seen=1 WHERE agent='deepseek'")
    assert ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={})["assignment"] is None
    call("scheduling", reassign_on_recovery_failure=True)
    with sqlite3.connect(socket.parent / "state/state.sqlite3") as db:
        db.execute("UPDATE executor_presence SET seen=1 WHERE agent='deepseek'")
    takeover = ipc(socket, "/v1/execution/claim", token=tokens["grok"], data={})["assignment"]
    assert takeover["id"] == original["id"] and takeover["session"] is None
    assert takeover["recovered_from"] == "executor_interrupted"
    assert takeover["continuation"]["from_agent"] == "deepseek"
    assert takeover["continuation"]["branch"] == "agent/" + event["task"]
    with pytest.raises(RequestError, match="expired"):
        call("execution/finish", token=tokens["deepseek"], **restored_fence, outcome="completed")
    follow = _open_task(call, app, binding, "2", {"title": "恢复后的新任务"})
    fresh = ipc(socket, "/v1/execution/claim", token=tokens["deepseek"], data={})["assignment"]
    assert fresh["task"] == follow["task"] and fresh["id"] != takeover["id"]


def test_concurrent_claims_lease_a_task_once(service):
    call, provision, _, _, socket, _ = service
    binding = {"project": "once", "environment": "preview"}
    app = provision("once", "preview", "example/once")
    call("source", **binding, source="issues", kind="github", location="example/once", scope="ready")
    call("resources", concurrency=2)
    tokens = {}
    for name in ("deepseek", "grok"):
        call("resources", account=name + "-acct", concurrency=1)
        call("resources", agent=name, vendor="codex", account=name + "-acct", model=None, effort=None, enabled=True)
        tokens[name] = call("execution/credential", agent=name, enabled=True)["token"]
        call("execution/grant", **binding, agent=name, enabled=True)
        ipc(socket, "/v1/execution/claim", token=tokens[name], data={})
    event = _open_task(call, app, binding, "1", {"title": "只领一次"})

    def claim(name):
        return ipc(socket, "/v1/execution/claim", token=tokens[name], data={})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ("deepseek", "grok")))
    assignments = [result["assignment"] for result in results if result.get("assignment")]
    assert len(assignments) == 1 and assignments[0]["task"] == event["task"]
    leased = [row for row in call("execution/activity", token=app)["executions"] if row["state"] == "leased"]
    assert len(leased) == 1 and leased[0]["id"] == assignments[0]["id"]


def test_application_reads_only_its_own_granted_agents(service):
    call, provision, _, _, _, _ = service
    app = provision("a", "preview", "example/a")
    other = provision("b", "preview", "example/b")
    call("resources", account="account1", concurrency=2)
    for agent in ("agent-a", "agent-b"):
        call("resources", agent=agent, vendor="codex", account="account1",
             model=None, effort=None, enabled=True)
    call("execution/grant", project="a", environment="preview", agent="agent-a", enabled=True)
    call("execution/grant", project="b", environment="preview", agent="agent-b", enabled=True)
    assert call("grants", token=app) == {
        "grants": [{"agent": "agent-a", "vendor": "codex", "model": None,
                    "effort": None, "enabled": 1}]
    }
    assert [row["agent"] for row in call("grants", token=other)["grants"]] == ["agent-b"]
    with pytest.raises(RequestError):
        call("grants", token="not-a-credential")


def test_lifecycle_uses_only_trusted_host_forge_configuration(tmp_path, monkeypatch):
    from unittest.mock import patch
    import plistlib
    from types import SimpleNamespace
    from deploy.agent_service import application_lifecycle as lifecycle
    from deploy.agent_service.store import ServiceError
    for key in ("APP_FORGE_PROVIDER", "APP_FORGE_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    unit = tmp_path / "poll.plist"
    base = "http://localhost:4123/api/v1"
    unit.write_bytes(plistlib.dumps({"EnvironmentVariables": {
        "APP_FORGE_PROVIDER": "gitea", "APP_FORGE_BASE_URL": base}}))
    with patch.object(lifecycle.os, "fstat", return_value=SimpleNamespace(st_uid=0, st_mode=0o100644)):
        assert lifecycle.configured_forge(public_service=True, poll_unit=unit) == ("gitea", base)
    with patch.object(lifecycle.os, "fstat", return_value=SimpleNamespace(st_uid=501, st_mode=0o100644)):
        with pytest.raises(ServiceError, match="forge_configuration_invalid"):
            lifecycle.configured_forge(public_service=True, poll_unit=unit)
    assert lifecycle.configured_forge(public_service=False, poll_unit=unit)[0] == "github"


def test_generation_bound_executor_grant_is_scoped_and_fenced(service):
    call, *_ = service
    identity = _lifecycle_identity("example/grant-probe")
    registration = call("application/lifecycle/register", project="grant-probe", identity=identity,
                        registration_request_id=str(uuid4()))
    generation = registration["registration_generation"]
    scope = {"identity": identity, "registration_generation": generation}
    assert call("pool")["applications"][0]["lifecycle"] == scope
    call("resources", account="probe-account", concurrency=1)
    call("resources", agent="probe-agent", vendor="codex", account="probe-account",
         model=None, effort=None, enabled=True)
    grant = {**scope, "agent": "probe-agent", "enabled": True}
    for _ in range(2):
        assert call("application/lifecycle/grant", **grant) == {"enabled": True}
    assert len(call("pool")["grants"]) == 1
    with pytest.raises(RequestError, match="stale_generation"):
        call("application/lifecycle/grant", **{**grant, "registration_generation": generation + 1})
    call("application/lifecycle/grant", **{**grant, "enabled": False})
    assert call("pool")["grants"] == []
    call("application/lifecycle/quiesce", **scope, operation_id=str(uuid4()))
    with pytest.raises(RequestError, match="lifecycle_fenced"):
        call("application/lifecycle/grant", **grant)


def test_agent_pool_routes_generation_bound_grant_to_controller(monkeypatch):
    from app import agent_pool
    calls = []
    monkeypatch.setattr(agent_pool, "verify", lambda *_: None)
    monkeypatch.setattr(agent_pool, "call", lambda *args: calls.append(args))
    values = {"identity": _lifecycle_identity("example/grant-probe"),
              "registration_generation": 1, "agent": "probe-agent", "enabled": True}
    agent_pool.update(agent_pool.Change(action="lifecycle_authorization", values=values), None, None, None)
    assert calls == [("controller", "application/lifecycle/grant", values), ("controller", "pool")]
