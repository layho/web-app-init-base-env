"""Darwin updater regressions with a clean Git archive and real child processes."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from threading import Thread

import pytest


ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="uses Darwin's host pytest temporary root")


@pytest.mark.parametrize(
    ("probe", "status", "receipt"),
    [
        ("", 0, None),
        ("raise RuntimeError('fixture-private-value')", 1, "host_test_case_failed"),
        ("os.kill(os.getpid(), signal.SIGTERM)", 143, "host_test_runner_failed"),
        (None, 5, "host_test_runner_failed"),
    ],
)
def test_real_host_pytest_archive_and_failure_receipt(tmp_path, probe, status, receipt):
    home = tmp_path.resolve() / "disposable-home"
    home.mkdir(mode=0o700)
    checkout = home / "checkout"
    checkout.mkdir()
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home), "LANG": "C",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "TMPDIR": str(tmp_path.resolve()), "APP_GITHUB_TOKEN": "fixture-private-value",
           "DATABASE_URL": "sentinel://never-connect"}

    def git(*args):
        return subprocess.check_output(["/usr/bin/git", "-C", checkout, *args],
                                       env=env, text=True, stderr=subprocess.STDOUT, timeout=15).strip()

    git("init")
    for directory in ("tests", "app", "logs", ".venv/bin"):
        (checkout / directory).mkdir(parents=True)
    executable = checkout / ".venv/bin/python"
    executable.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
    executable.chmod(0o700)
    (checkout / "app/__init__.py").touch()
    (checkout / "tests/test_gate_probe.py").write_text(
        "" if probe is None else
        "import os, signal, socket\n"
        "from pathlib import Path\n"
        "import tempfile\n"
        "import pytest\n"
        "@pytest.fixture\n"
        "def setup_child():\n"
        f"    {probe or 'return None'}\n"
        "def test_archived_child(setup_child):\n"
        "    root = Path.cwd()\n"
        "    assert not (root / '.git').exists()\n"
        "    assert not (root / '.live-deploy-lock').exists()\n"
        "    assert os.environ['DATABASE_URL'] == 'sqlite:///:memory:'\n"
        "    assert 'APP_GITHUB_TOKEN' not in os.environ\n"
        f"    assert os.geteuid() == {os.geteuid()}\n"
        "    assert Path(tempfile.gettempdir()).resolve() == Path(tempfile.gettempdir())\n"
        "    with tempfile.TemporaryDirectory() as folder:\n"
        "        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as ipc:\n"
        "            ipc.bind(str(Path(folder) / 'service.sock'))\n",
        encoding="utf-8",
    )
    git("add", "app", "tests")
    git("-c", "user.name=Integration", "-c", "user.email=integration@example.invalid",
        "commit", "-m", "fixture")
    sha = git("rev-parse", "HEAD")
    (checkout / ".live-deploy-lock").write_text("untouched")
    before = set(checkout.glob("logs/*"))
    script = (ROOT / "deploy/macmini/manage.sh").read_text()
    function = script[script.index("test_app() {"):script.index("\nbuild() {")]
    program = (
        "set -euo pipefail\nROOT=$PWD\n"
        + function
        + "\nlog() { printf '%s\\n' \"$*\"; }\n"
        + "record_operation() { printf 'operation %s\\n' \"$*\"; }\n"
        + "test_app\n"
    )
    result = subprocess.run(["/bin/bash", "-c", program], cwd=checkout, env=env,
                            capture_output=True, text=True, timeout=35)
    assert result.returncode == status, result.stdout + result.stderr
    assert "fixture-private-value" not in result.stdout + result.stderr
    if receipt is None:
        assert "operation " not in result.stdout
    else:
        detail = {143: "signal", 5: "no_tests"}.get(status, "tests/test_gate_probe.py::test_archived_child")
        assert f"operation {receipt} {sha} {detail}" in result.stdout
    assert (checkout / ".live-deploy-lock").read_text() == "untouched"
    assert before == set(checkout.glob("logs/*"))


def test_darwin_health_gate_and_rollback_restore_exact_previous_release(tmp_path):
    checkout = tmp_path.resolve()
    script = (ROOT / "deploy/macmini/manage.sh").read_text()
    executable = checkout / ".venv/bin/python"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
    executable.chmod(0o700)
    deployed_script = checkout / "deploy/macmini/manage.sh"
    deployed_script.parent.mkdir(parents=True)
    deployed_script.write_text(script)
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(checkout), "LANG": "C",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args):
        return subprocess.check_output(["/usr/bin/git", *args], cwd=checkout, env=env,
                                       text=True, stderr=subprocess.STDOUT, timeout=15).strip()

    git("init")
    git("add", "deploy")
    git("-c", "user.name=Integration", "-c", "user.email=integration@example.invalid",
        "commit", "-m", "candidate")
    sha = git("rev-parse", "HEAD")
    healthy = {
        "/api/version": (200, json.dumps({"running_sha": sha})),
        "/api/health": (200, '{"status":"ok"}'),
        "/": (200, '<script src="/assets/app.js"></script>'),
        "/build-sha.txt": (200, sha),
        "/api/v1/feedback": (401, ""),
        "/api/session": (401, ""),
    }
    responses = healthy.copy()
    restart = checkout / "restart-requested"

    class Probe(BaseHTTPRequestHandler):
        def do_GET(self):
            if restart.exists():
                assets = {"/": "index.html", "/build-sha.txt": "build-sha.txt"}
                if self.path in assets:
                    artifact = checkout / "frontend/dist" / assets[self.path]
                    status, body = (200, artifact.read_text()) if artifact.is_file() else (404, "")
                else:
                    status, body = healthy.get(self.path, (404, ""))
            else:
                status, body = responses.get(self.path, (404, ""))
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *_):
            pass

    function = script[script.index("health_once() {"):script.index("\nhealth() {")]
    program = "set -euo pipefail\nPORT=$1\n" + function + '\nhealth_once "$2"\n'
    with ThreadingHTTPServer(("127.0.0.1", 0), Probe) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            def check(command=program, *extra):
                return subprocess.run(["/bin/bash", "-c", command, "health-probe",
                                       str(server.server_port), sha, *extra], cwd=checkout,
                                      env=env, capture_output=True, text=True, timeout=40)

            result = check()
            assert result.returncode == 0, result.stderr

            for path, bad_response in (
                ("/api/version", (200, json.dumps({"running_sha": "0" * 40}))),
                ("/api/health", (200, '{"status":"failed"}')),
                ("/", (200, "<html>missing assets</html>")),
                ("/build-sha.txt", (200, "0" * 40)),
                ("/api/v1/feedback", (200, "")),
                ("/api/session", (200, "")),
            ):
                responses[path] = bad_response
                assert check().returncode == 1, path
                responses[path] = healthy[path]
            result = check()
            assert result.returncode == 0, result.stderr

            # The previous HTTP response becomes available only after the
            # isolated restart hook. No launchd job is addressed by this test.
            git("-c", "user.name=Integration", "-c", "user.email=integration@example.invalid",
                "commit", "--allow-empty", "-m", "next candidate")
            bad = git("rev-parse", "HEAD")
            for directory in ("dist", "dist.previous", "dist.next"):
                (checkout / "frontend" / directory).mkdir(parents=True)
            (checkout / "frontend/dist.previous/index.html").write_text(healthy["/"][1])
            (checkout / "frontend/dist.previous/build-sha.txt").write_text(sha)
            (checkout / "frontend/dist/build-sha.txt").write_text(bad)
            (checkout / ".venv.previous").mkdir()
            previous_executable = checkout / ".venv.previous/bin/python"
            previous_executable.parent.mkdir()
            previous_executable.write_bytes(executable.read_bytes())
            previous_executable.chmod(0o700)
            (checkout / ".venv.previous/environment").write_text("previous")
            responses["/api/version"] = (200, json.dumps({"running_sha": bad}))

            rollback = (
                "set -euo pipefail\nPORT=$1\nWEB=isolated-preview\n"
                + script[script.index("replace_path_entry() {"):script.index("\ncheck_schema() {")]
                + script[script.index("\nhealth_once() {"):script.index("\nserve() {")]
                + script[script.index("\nrollback() {"):script.index("\n# Classify the captured error")]
                + "\nlog() { printf '%s\\n' \"$*\"; }\n"
                + "record_operation() { printf 'operation %s\\n' \"$*\"; }\n"
                + "restart_web() { test ! -e restart-requested && touch restart-requested; }\n"
                + 'rollback "$2" "$3"\n'
            )
            result = check(rollback, bad)
            assert result.returncode == 0, result.stdout + result.stderr
            assert restart.is_file()
            assert git("rev-parse", "HEAD") == sha
            assert (checkout / ".webapp-failed-sha").read_text().strip() == bad
            assert (checkout / "frontend/dist/build-sha.txt").read_text() == sha
            assert (checkout / ".venv/environment").read_text() == "previous"
            assert not (checkout / "frontend/dist.next").exists()
            assert f"operation rollback {bad}" in result.stdout
            assert f"operation rollback_ok {sha}" in result.stdout
        finally:
            server.shutdown()
            worker.join(timeout=5)
