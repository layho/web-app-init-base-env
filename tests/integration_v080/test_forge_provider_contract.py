"""Real loopback TLS with synthetic repository data and fault injection."""

from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import ssl
import subprocess
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from app import forge_provider as forge


@pytest.fixture
def local_forge(tmp_path, monkeypatch):
    config = tmp_path / "openssl.cnf"
    config.write_text("[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ext\n"
                      "[dn]\nCN=127.0.0.1\n[ext]\nsubjectAltName=IP:127.0.0.1\n")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-config", str(config), "-keyout", str(key), "-out", str(cert)],
                   check=True, timeout=15, capture_output=True)
    requests = []
    issues = []
    modes = {"reads": [], "write": "disconnect"}

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, payload, **headers):
            data = json.dumps(payload).encode()
            self.send_response(status)
            headers.setdefault("Content-Length", str(len(data)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            requests.append(("GET", self.path, self.headers.get("Authorization")))
            if modes["reads"]:
                code, headers = modes["reads"].pop(0)
                return self.reply(code, {}, **headers)
            path = urlsplit(self.path)
            if path.path == "/api/v1/repos/isolated/sample":
                return self.reply(200, {"full_name": "isolated/sample", "default_branch": "trunk"})
            page = parse_qs(path.query).get("page", [])
            if path.path.endswith("/issues") and page == ["1"]:
                return self.reply(200, issues, Link='<https://other.invalid/>; rel="next"')
            return self.reply(200, [])

        def do_POST(self):
            requests.append(("POST", self.path, self.headers.get("Authorization")))
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if modes["write"] == "rejected":
                return self.reply(422, {})
            row = {"number": 17, "state": "open", "user": {"login": "fixture-user"}, **payload}
            issues.append(row)
            if modes["write"] == "disconnect":
                self.close_connection = True
                return
            if modes["write"] == "server-error":
                return self.reply(503, {})
            if modes["write"] == "unconfirmed":
                return self.reply(200, row)
            if modes["write"] == "truncated":
                return self.reply(201, row, **{"Content-Length": "4096"})
            return self.reply(201, row)

        def log_message(self, *_):
            pass

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("NO_PROXY", "")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            binding = forge.Binding("isolated", "gitea", "isolated/sample", "preview",
                                    "fixture-token", f"https://127.0.0.1:{server.server_port}")
            client_tls = ssl.create_default_context(cafile=str(cert))
            yield binding, client_tls, requests, modes
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_lost_write_response_is_reconciled_by_read_without_a_second_post(local_forge):
    binding, tls, requests, _ = local_forge
    provider = forge.ForgeProvider(binding, forge.Credential(binding, "fixtureSecret"), tls=tls)
    assert provider.repository() == forge.Repository(("isolated", "isolated/sample"), "trunk")
    with pytest.raises(forge.ForgeError) as caught:
        provider.create_issue_once("Acceptance", "Existing protocol marker")
    assert caught.value.outcome == "unknown"
    issues, next_page = provider.issues()
    assert len(issues) == 1
    assert issues[0].identity == ("isolated", "isolated/sample", "issue", 17)
    assert issues[0].body == "Existing protocol marker"
    assert issues[0].author == "fixture-user"
    assert issues[0].url == binding.web_origin + "/isolated/sample/issues/17"
    assert next_page == 2
    assert provider.issues(page=next_page) == ((), None)
    assert [request[0] for request in requests] == ["GET", "POST", "GET", "GET"]
    assert all(auth == "token fixtureSecret" for _, _, auth in requests)
    assert parse_qs(urlsplit(requests[-1][1]).query)["limit"] == ["30"]


def test_redirect_scope_rate_limit_and_tls_fail_closed(local_forge):
    binding, tls, requests, modes = local_forge
    secret = forge.Credential(binding, "fixtureSecret")
    for other in (replace(binding, instance="other"), replace(binding, environment="main"),
                  replace(binding, repository="isolated/other")):
        with pytest.raises(forge.ForgeError, match="credential_scope"):
            forge.ForgeProvider(other, secret, tls=tls)
    assert requests == []
    with pytest.raises(forge.ForgeError, match="tls"):
        forge.ForgeProvider(binding, secret, tls=ssl.create_default_context()).repository()
    assert requests == []
    provider = forge.ForgeProvider(binding, secret, tls=tls)
    modes["reads"] = [(302, {"Location": binding.web_origin + "/unexpected"})]
    with pytest.raises(forge.ForgeError, match="redirect"):
        provider.repository()
    assert len(requests) == 1
    modes["reads"] = [(429, {"Retry-After": "120"})]
    with pytest.raises(forge.ForgeError, match="rate_limited") as caught:
        provider.repository()
    assert caught.value.retry_at is not None and len(requests) == 2
    modes["reads"] = [(503, {}), (429, {"Retry-After": "0"})]
    assert provider.repository().default_branch == "trunk"
    assert len(requests) == 5
    modes["write"] = "rejected"
    with pytest.raises(forge.ForgeError) as rejected:
        provider.create_issue_once("Rejected", "Fixture")
    assert rejected.value.outcome == "rejected" and rejected.value.status == 422
    assert len(requests) == 6


@pytest.mark.parametrize("mode, status", [("server-error", 503), ("unconfirmed", 200), ("truncated", 201)])
def test_unconfirmed_write_is_never_resent(local_forge, mode, status):
    binding, tls, requests, modes = local_forge
    modes["write"] = mode
    provider = forge.ForgeProvider(binding, forge.Credential(binding, "fixtureSecret"), tls=tls)
    with pytest.raises(forge.ForgeError) as caught:
        provider.create_issue_once("Fixture", "Already applied by the fixture")
    assert caught.value.outcome == "unknown" and caught.value.status == status
    assert [row[0] for row in requests] == ["POST"]


def test_github_uses_existing_proxy_and_budget_reservation(monkeypatch):
    binding = forge.Binding("github-01", "github", "isolated/sample", "preview",
                            "fixture-token", "https://github.com")
    monkeypatch.setenv("BASE_GITHUB_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("BASE_GITHUB_BUDGET_ENABLED", "true")
    budget_calls = []
    from app import github_budget

    def host_budget(path, route, *, token, data):
        budget_calls.append((route.rsplit("/", 1)[-1], data))
        return {"admitted": True, "lease": "fixture"} if route.endswith("/reserve") else None

    monkeypatch.setattr(github_budget, "credentials", lambda: ("fixture.sock", "fixture-budget"))
    monkeypatch.setattr(github_budget, "request", host_budget)
    provider = forge.ForgeProvider(binding, forge.Credential(binding, "fixtureSecret"), consumer="feedback")

    @contextmanager
    def connect(outbound, *, timeout):
        assert outbound.host == "127.0.0.1:7897"
        assert outbound.get_header("Host") == "api.github.com"
        assert outbound.get_header("Authorization") == "Bearer fixtureSecret"
        assert 0 < timeout <= 5
        response = io.BytesIO(b"[]")
        response.status = 200
        response.headers = {}
        yield response

    monkeypatch.setattr(provider._opener, "open", connect)
    assert provider.issues() == ((), None)
    assert [operation for operation, _ in budget_calls] == ["reserve", "finish"]
    assert budget_calls[0][1]["consumer"] == "feedback"


@pytest.mark.parametrize("fault", [
    None, "moved-base", "moved-head", "removed-head", "bad-ref", "reversed", "other-repo", "closed", "indeterminate",
])
def test_exact_github_candidate_uses_current_base_ordered_parents_and_tree(monkeypatch, fault):
    repo = "isolated/sample"
    binding = forge.Binding("github-01", "github", repo, "preview", "fixture-token", "https://github.com")
    monkeypatch.setenv("BASE_GITHUB_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("BASE_GITHUB_BUDGET_ENABLED", "false")
    provider = forge.ForgeProvider(binding)
    head, base, merge, tree = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
    owner = {"full_name": repo}
    parents = [{"sha": base}, {"sha": head}]
    if fault == "reversed":
        parents.reverse()
    rows = {
        "/pulls/12": {
            "number": 12, "state": "closed" if fault == "closed" else "open", "merged": False,
            "head": {"ref": "agent/../test" if fault == "bad-ref" else "agent/test", "sha": head,
                     "repo": {"full_name": "isolated/other"} if fault == "other-repo" else owner},
            "base": {"ref": "preview", "sha": base, "repo": owner},
            "merge_commit_sha": merge, "mergeable": None if fault == "indeterminate" else True,
        },
        f"/git/commits/{merge}": {"sha": merge, "parents": parents, "tree": {"sha": tree}},
        "/git/ref/heads/agent/test": {
            "ref": "refs/heads/agent/test",
            "object": {"type": "commit", "sha": base if fault == "moved-head" else head},
        },
        "/git/ref/heads/preview": {
            "ref": "refs/heads/preview",
            "object": {"type": "commit", "sha": head if fault == "moved-base" else base},
        },
    }
    requests = []

    @contextmanager
    def connect(outbound, *, timeout):
        assert outbound.get_method() == "GET" and 0 < timeout <= 5
        path = urlsplit(outbound.full_url).path.removeprefix("/repos/" + repo)
        requests.append(path)
        if fault == "removed-head" and path == "/git/ref/heads/agent/test":
            raise HTTPError(outbound.full_url, 404, "fixture branch removed", {}, None)
        response = io.BytesIO(json.dumps(rows[path]).encode())
        response.status = 200
        response.headers = {}
        yield response

    monkeypatch.setattr(provider._opener, "open", connect)
    if fault:
        code = ("candidate_changed" if fault in {"moved-head", "moved-base", "removed-head"}
                else "candidate_unavailable")
        with pytest.raises(forge.ForgeError, match=code):
            provider.test_candidate(12, "preview")
        if fault == "bad-ref":
            assert requests == ["/pulls/12"]
    else:
        assert provider.test_candidate(12, "preview") == forge.TestCandidate(
            ("github-01", repo, "pull", 12), head, base, merge, tree,
        )
        assert requests == list(rows)


def test_gitea_does_not_substitute_unverified_test_merge(local_forge):
    binding, tls, requests, _ = local_forge
    with pytest.raises(forge.ForgeError, match="capability_unavailable"):
        forge.ForgeProvider(binding, tls=tls).test_candidate(12, "preview")
    assert requests == []


@pytest.mark.parametrize("origin", [
    "http://127.0.0.1:3000/path", "http://localhost:3000", "http://127.0.0.1:0",
    "http://127.0.0.1:3000@external.invalid", "https://127.0.0.1:3000",
])
def test_gitea_cleartext_binding_requires_exact_ipv4_loopback(origin):
    with pytest.raises(ValueError, match="loopback"):
        forge.Binding("gitea-01", "gitea", "fixture/sample", "preview", "fixture-token",
                      "https://git.example.invalid", loopback_origin=origin)


def test_candidate_stops_when_a_response_spends_the_shared_budget(monkeypatch):
    binding = forge.Binding("github-01", "github", "isolated/sample", "preview", "fixture-token", "https://github.com")
    monkeypatch.setenv("BASE_GITHUB_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("BASE_GITHUB_BUDGET_ENABLED", "false")
    provider = forge.ForgeProvider(binding)
    elapsed = [0]
    timeouts = []
    monkeypatch.setattr(forge.time, "monotonic", lambda: elapsed[0])
    repo = {"full_name": "isolated/sample"}
    head, base, merge, tree = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
    payloads = iter([
        {"number": 12, "state": "open", "merged": False, "mergeable": True, "merge_commit_sha": merge,
         "head": {"ref": "topic", "sha": head, "repo": repo},
         "base": {"ref": "preview", "sha": base, "repo": repo}},
        {"sha": merge, "parents": [{"sha": base}, {"sha": head}], "tree": {"sha": tree}},
        {"ref": "refs/heads/topic", "object": {"type": "commit", "sha": head}},
        {"ref": "refs/heads/preview", "object": {"type": "commit", "sha": base}},
    ])

    @contextmanager
    def connect(outbound, *, timeout):
        timeouts.append(timeout)
        # The socket timeout is an idle limit. A peer can deliver bytes and
        # still exhaust the operation deadline before returning a full body.
        elapsed[0] += 5
        response = io.BytesIO(json.dumps(next(payloads)).encode())
        response.status = 200
        response.headers = {}
        yield response

    monkeypatch.setattr(provider._opener, "open", connect)
    with pytest.raises(forge.ForgeError, match="timeout"):
        provider.test_candidate(12, "preview")
    assert timeouts == [5, 5, 2]
