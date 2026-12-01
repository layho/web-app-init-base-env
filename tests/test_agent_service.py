from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

import pytest

from deploy.agent_service.client import RequestError, ServiceUnavailable, request
from deploy.agent_service.enrollment import discover

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def service():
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
        processes = []

        def start(bootstrap=False):
            args = command + (["--controller-token-file", str(credential)] if bootstrap else [])
            proc = subprocess.Popen(args, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            processes.append(proc)
            for _ in range(150):
                if proc.poll() is not None:
                    pytest.fail(proc.stderr.read().decode())
                try:
                    if request(socket, "/v1/health") == {"protocol": 1}:
                        return proc
                except ServiceUnavailable:
                    time.sleep(0.02)
            pytest.fail("local service did not start")

        def call(route, *, token=controller, **data):
            return request(socket, "/v1/" + route, token=token, data=data or None)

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


def test_periodic_poll_retry_is_independent_and_resumes_after_failure(tmp_path):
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
