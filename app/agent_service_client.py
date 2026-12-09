"""Client for the local service and its versioned request contract."""

import http.client
import json
import socket


MAX_BODY = 64 * 1024


class ServiceUnavailable(RuntimeError):
    pass


class RequestError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Connection(http.client.HTTPConnection):
    def __init__(self, path, *, timeout=6):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


def request(path, route, *, token=None, data=None, allow_list=False, method=None, timeout=6):
    connection = Connection(path, timeout=timeout)
    try:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if method not in (None, "GET", "POST", "PUT"):
            raise ValueError("unsupported Agent Service method")
        encoded = None if data is None else json.dumps(data, ensure_ascii=True)
        if encoded is not None and len(encoded.encode()) > MAX_BODY:
            # Refuse before writing: a streaming server closes early on an
            # oversized body, so a local 413 keeps the error semantics clear.
            raise RequestError(413, "request too large")
        if method == "PUT":
            if encoded is None:
                raise ValueError("PUT requires a JSON body")
            headers["Content-Type"] = "application/json"
            connection.request("PUT", route, encoded, headers=headers)
        elif encoded is None:
            connection.request("GET", route, headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            connection.request("POST", route, encoded, headers=headers)
        reply = connection.getresponse()
        raw = reply.read(4 * 1024 * 1024)
        if reply.status != 200:
            try:
                problem = json.loads(raw)
            except (ValueError, UnicodeError):
                problem = None
            message = problem.get("error") if isinstance(problem, dict) else None
            raise RequestError(reply.status, message if isinstance(message, str) else "Agent Service rejected request")
        result = json.loads(raw)
        # Most routes return an object. Session activity and notification feeds
        # are arrays, and only those callers opt in.
        if isinstance(result, dict) or (allow_list and isinstance(result, list)):
            return result
        raise ValueError("invalid Agent Service response")
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise ServiceUnavailable("local Agent Service unavailable") from error
    finally:
        connection.close()
