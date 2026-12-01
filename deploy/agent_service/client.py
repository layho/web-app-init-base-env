"""Client for the local service and its versioned request contract."""

import http.client
import json
import socket


class ServiceUnavailable(RuntimeError):
    pass


class RequestError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Connection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=6)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


def request(path, route, *, token=None, data=None):
    connection = Connection(path)
    try:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if data is None:
            connection.request("GET", route, headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            connection.request("POST", route, json.dumps(data, ensure_ascii=True), headers=headers)
        reply = connection.getresponse()
        result = json.loads(reply.read(4 * 1024 * 1024))
        if reply.status != 200:
            raise RequestError(reply.status, result["error"])
        return result
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise ServiceUnavailable("local Agent Service unavailable") from error
    finally:
        connection.close()
