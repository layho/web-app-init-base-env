from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from app.github_budget import github_environment, github_request_route
from app.foundation_version import GitHubPublicRedirect


def test_github_connect_cannot_be_bypassed_by_ambient_no_proxy(monkeypatch):
    connections = []

    class ClosedTunnel(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            connections.append(self.path)
            self.send_response(502)
            self.end_headers()

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), ClosedTunnel) as server:
        proxy = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("BASE_GITHUB_PROXY", proxy)
        monkeypatch.setenv("NO_PROXY", "github.com,api.github.com")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            opener = build_opener(ProxyHandler({}))
            with pytest.raises(URLError, match="502"):
                opener.open(github_request_route(Request("https://api.github.com/repos/example/demo")), timeout=2)
            assert connections == ["api.github.com:443"]
        finally:
            server.shutdown()
            thread.join(timeout=2)
        env = github_environment({"NO_PROXY": "github.com", "ALL_PROXY": "http://elsewhere"})
        assert env["HTTPS_PROXY"] == proxy and env["NO_PROXY"] == "localhost,127.0.0.1,::1"
        assert "ALL_PROXY" not in env


def test_public_download_redirects_stay_on_approved_proxy_destinations(monkeypatch):
    monkeypatch.setenv("BASE_GITHUB_PROXY", "http://127.0.0.1:7897")
    initial = github_request_route(Request("https://api.github.com/repos/example/demo/zipball"))
    redirect = GitHubPublicRedirect()
    allowed = redirect.redirect_request(initial, None, 302, "Found", {},
                                        "https://codeload.github.com/example/demo/zip/main")
    assert allowed.host == "127.0.0.1:7897"
    assert allowed.get_header("Host") == "codeload.github.com"
    with pytest.raises(URLError, match="outside the proxy route"):
        redirect.redirect_request(initial, None, 302, "Found", {}, "https://other.example/demo")
    monkeypatch.setenv("BASE_GITHUB_PROXY", "")
    with pytest.raises(URLError, match="configuration is invalid"):
        github_request_route(Request("https://api.github.com/"))
