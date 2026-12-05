import json
import os
import socket
import tempfile
import threading
from pathlib import Path

import pytest

from app.agent_service_client import ServiceUnavailable, request


def _socket_path(name):
    root = Path(tempfile.gettempdir())
    path = root / name
    if len(str(path)) > 100:
        path = Path("/tmp") / name
    return path


def _serve(path, body, status=200):
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    server.settimeout(5)

    def run():
        connection, _ = server.accept()
        connection.settimeout(5)
        connection.recv(8192)
        payload = body if isinstance(body, bytes) else body.encode()
        head = f"HTTP/1.0 {status} OK\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
        connection.sendall(head + payload)
        connection.close()
        server.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_request_accepts_object_and_array():
    path = _socket_path(f"ba-agent-{os.getpid()}.sock")
    path.unlink(missing_ok=True)
    thread = _serve(path, json.dumps([{"execution": 7}]))
    try:
        assert request(path, "/v1/execution/sessions", allow_list=True) == [{"execution": 7}]
    finally:
        thread.join(timeout=2)
    path.unlink(missing_ok=True)
    thread = _serve(path, json.dumps([{"execution": 7}]))
    try:
        with pytest.raises(ServiceUnavailable):
            request(path, "/v1/execution/sessions")
    finally:
        thread.join(timeout=2)
        path.unlink(missing_ok=True)
    thread = _serve(path, json.dumps({"ok": True}))
    try:
        assert request(path, "/v1/health") == {"ok": True}
    finally:
        thread.join(timeout=2)
        path.unlink(missing_ok=True)


def test_request_rejects_a_scalar_payload():
    path = _socket_path(f"ba-agent-{os.getpid()}-bad.sock")
    path.unlink(missing_ok=True)
    thread = _serve(path, json.dumps("secret-text"))
    try:
        with pytest.raises(ServiceUnavailable):
            request(path, "/v1/execution/sessions")
    finally:
        thread.join(timeout=2)
        path.unlink(missing_ok=True)
