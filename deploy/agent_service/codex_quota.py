"""Read Codex account rate limits without creating a model turn."""
import json
import os
from pathlib import Path
from selectors import DefaultSelector, EVENT_READ
import subprocess
import time
from urllib.parse import urlsplit

from .codex import ENV_PATH, stop_group


def normalize(result):
    snapshot = result.get("rateLimits") if isinstance(result, dict) else None
    if not isinstance(snapshot, dict):
        return []
    windows = []
    for key in ("primary", "secondary"):
        window = snapshot.get(key)
        if not isinstance(window, dict):
            continue
        used, minutes, reset = (window.get(k) for k in ("usedPercent", "windowDurationMins", "resetsAt"))
        if (type(used) not in (int, float) or not 0 <= used <= 100
                or type(minutes) is not int or not 0 < minutes <= 525600
                or type(reset) is not int or not 0 < reset < 2**53):
            continue
        windows.append({"used_percent": used, "window_minutes": minutes, "resets_at": reset})
    return windows


def read_limits(binary, home, codex_home, proxy=None, timeout=12):
    binary, home, codex_home = map(Path, (binary, home, codex_home))
    if not binary.is_absolute() or not binary.is_file() or not home.is_dir() or not codex_home.is_dir():
        return []
    env = {"PATH": ENV_PATH, "HOME": str(home), "CODEX_HOME": str(codex_home), "LANG": "en_US.UTF-8"}
    if proxy:
        try:
            parsed = urlsplit(proxy)
            if (parsed.scheme not in {"http", "https", "socks5", "socks5h"}
                    or not parsed.hostname or not parsed.port or parsed.username is not None
                    or parsed.password is not None or parsed.path not in ("", "/")
                    or parsed.query or parsed.fragment):
                return []
        except ValueError:
            return []
        for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            env[key] = proxy
    try:
        with subprocess.Popen([str(binary), "app-server"], cwd=home, env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              start_new_session=True) as process:
            try:
                def send(message):
                    process.stdin.write((json.dumps(message) + "\n").encode())
                    process.stdin.flush()
                send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "base-agent-quota", "version": "1.0"}}})
                deadline = time.monotonic() + timeout
                buffer = bytearray()
                initialized = False
                with DefaultSelector() as selector:
                    selector.register(process.stdout, EVENT_READ)
                    while time.monotonic() < deadline:
                        if not selector.select(max(0, deadline-time.monotonic())):
                            break
                        chunk = os.read(process.stdout.fileno(), 8192)
                        if not chunk:
                            break
                        buffer.extend(chunk)
                        if len(buffer) > 1048576:
                            break
                        while (end := buffer.find(b"\n")) >= 0:
                            line = bytes(buffer[:end])
                            del buffer[:end+1]
                            message = json.loads(line)
                            if not isinstance(message, dict):
                                continue
                            if message.get("id") == 1 and not initialized:
                                if "error" in message:
                                    return []
                                initialized = True
                                send({"method": "initialized"})
                                send({"id": 2, "method": "account/rateLimits/read"})
                            elif message.get("id") == 2 and initialized:
                                return normalize(message.get("result"))
            finally:
                stop_group(process)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError, RecursionError):
        return []
    return []
