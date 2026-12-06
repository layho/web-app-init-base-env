"""Agent Service wire protocol across a real isolated process restart."""
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

import pytest

from app.agent_service_client import RequestError, ServiceUnavailable, request


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("check_other", [
    False,
    pytest.param(True, marks=pytest.mark.xfail(strict=True, raises=pytest.fail.Exception,
                      reason="#124: conversation reads require execution/project/environment binding")),
])
def test_restart_preserves_session_cursor_and_rejects_completed_execution_lease(check_other):
    temp_base = "/private/tmp" if sys.platform == "darwin" else "/tmp"
    with TemporaryDirectory(prefix="v08c-", dir=temp_base) as folder:
        root = Path(folder)
        socket = root / "a.sock"
        database = root / "state"
        database.mkdir(mode=0o700)
        controller = secrets.token_urlsafe(32)
        key = root / "controller"
        key.touch(mode=0o600)
        key.write_text(controller)
        command = [sys.executable, "-B", "-m", "deploy.agent_service.server", "--state", str(database),
                   "--socket", str(socket), "--host", "isolated-c"]
        env = {"PATH": "/usr/bin:/bin", "HOME": str(root), "LANG": "C.UTF-8", "TMPDIR": temp_base,
               "PYTHONDONTWRITEBYTECODE": "1"}
        process = None

        def start(first=False):
            proc = subprocess.Popen(command + (["--controller-token-file", str(key)] if first else []),
                                    cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            for _ in range(150):
                if proc.poll() is not None:
                    diagnostic = proc.communicate()[1].decode()
                    pytest.fail(diagnostic)
                try:
                    if request(socket, "/v1/health").get("protocol") == 1:
                        return proc
                except ServiceUnavailable:
                    time.sleep(0.02)
            proc.kill()
            proc.communicate(timeout=5)
            pytest.fail("isolated service did not bind its short Unix socket")

        def stop(proc):
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=6)

        def call(route, token=controller, data=None):
            return request(socket, "/v1/" + route, token=token, data=data, allow_list=True)

        def application(project, repository):
            binding = {"project": project, "environment": "preview"}
            call("register", data={**binding, "repository": repository})
            token = call("credential", data={**binding, "enabled": True})["token"]
            call("enroll", token, {"repository": repository, "environment": "preview"})
            return token

        def claim(worker):
            return call("execution/claim", worker, {})["assignment"]

        try:
            process = start(first=True)
            repo = "example/c-suite"
            scope = {"project": "base", "environment": "preview"}
            site = application("base", repo)
            other = application("foreign", "example/foreign")
            call("resources", data={"account": "isolated", "concurrency": 1})
            call("resources", data={"agent": "codex", "vendor": "codex", "account": "isolated",
                                    "model": None, "effort": None, "enabled": True})
            work = call("execution/credential", data={"agent": "codex", "enabled": True})["token"]
            call("execution/grant", data={**scope, "agent": "codex", "enabled": True})
            call("source", data={**scope, "source": "issues", "kind": "github", "location": repo, "scope": "ready"})
            event = call("events", site, {"source": "issues", "event_id": "new", "external_id": "8", "payload": {}})
            call("execution/request", site, {"sequence": event["sequence"]})
            job = claim(work)
            fence = {name: job[name] for name in ("id", "generation", "lease")}
            session = "11111111-1111-4111-8111-111111111111"
            call("execution/sessions/record", work, {**fence, "session": session})
            for number in range(3):
                call("execution/sessions/message", work, {**fence, "role": "agent", "kind": "reply",
                                                          "summary": f"checkpoint {number}"})
            first = call("execution/sessions/messages", site, {"execution": job["id"], "after": None, "limit": 1})
            assert [row["summary"] for row in first["messages"]] == ["checkpoint 0"]
            cursor = first["cursor"]
            call("execution/finish", work, {**fence, "outcome": "completed"})
            stop(process)
            with pytest.raises(ServiceUnavailable):
                call("execution/sessions/messages", site, {"execution": job["id"], "after": cursor, "limit": 10})
            process = start()
            rest = call("execution/sessions/messages", site, {"execution": job["id"], "after": cursor, "limit": 10})
            assert [row["summary"] for row in rest["messages"]] == ["checkpoint 1", "checkpoint 2"]
            with pytest.raises(RequestError):
                call("execution/sessions/message", work, {**fence, "role": "agent", "kind": "reply",
                                                           "summary": "after completion"})
            assert call("execution/sessions/messages", site, {"execution": job["id"], "after": cursor, "limit": 10}) == rest
            if check_other:
                with pytest.raises(RequestError):
                    call("execution/sessions/messages", other, {"execution": job["id"], "after": cursor, "limit": 10})
        finally:
            if process is not None:
                stop(process)
