"""Network center backend (W13-A): real probe matrix, classification and history.

Reads and reports only. The independent Clash self-healing service keeps
ownership of node detection, selection and switching (user-confirmed); this
module probes actual consumer paths, classifies failures and keeps a bounded
history for the network page. It never changes system proxy, TUN, DNS or
Tunnel settings, and never stores credentials or proxy bodies.
"""
from __future__ import annotations

import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HISTORY = ROOT / "logs" / "network-center.json"
MAX_HISTORY = 200
TIMEOUT = 8
PROBE_BYTES = 4096

TARGETS = {
    "github-api": {"url": "https://api.github.com/rate_limit", "consumer": "github"},
    "base-origin": {"url": "https://base.layho.com/", "consumer": "web"},
}
# Real consumer probes: the actual tools the platform drives, both network
# modes. Each invocation is fixed-argv, timeout-bounded and side-effect-free
# for the application (pip downloads into a throwaway directory).
CONSUMER_PROBES = {
    "git": ("git", ["ls-remote", "https://github.com/layho/web-app-init-base-env.git", "HEAD"]),
    "npm": ("npm", ["ping", "--registry", "https://registry.npmjs.org/"]),
    "pip": ("pip", ["download", "--no-deps", "--no-cache-dir", "--dest", None,
                    "--timeout", "8", "--retries", "0", "six==1.16.0"]),
}
CLASSES = ("ok", "tls", "timeout", "http", "dns", "refused", "unknown")


def proxy_url():
    from app.github_budget import github_proxy_url
    try:
        return github_proxy_url()
    except urllib.error.URLError:
        return None


def _probe(url, proxy, timeout=TIMEOUT):
    started = time.monotonic()
    try:
        handlers = []
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"https": proxy, "http": proxy}))
        else:
            handlers.append(urllib.request.ProxyHandler({}))
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        opener = urllib.request.build_opener(*handlers)
        request = urllib.request.Request(url, headers={"User-Agent": "base-network-center"})
        with opener.open(request, timeout=timeout) as response:
            response.read(PROBE_BYTES)
            code = response.getcode()
            # Any HTTP response means the path is reachable; the code is
            # reported as evidence, connectivity failures are the URL errors.
            return {"state": "ok", "code": code,
                    "latency_ms": round((time.monotonic() - started) * 1000)}
    except urllib.error.HTTPError as error:
        return {"state": "http", "code": error.code,
                "latency_ms": round((time.monotonic() - started) * 1000)}
    except urllib.error.URLError as error:
        reason = getattr(error, "reason", None)
        class_name = type(reason).__name__ if reason else "URLError"
        if isinstance(reason, TimeoutError):
            state = "timeout"
        elif isinstance(reason, ssl.SSLError):
            state = "tls"
        elif isinstance(reason, ConnectionRefusedError):
            state = "refused"
        elif isinstance(reason, OSError) and getattr(reason, "errno", None) in (8, -2, -3, -5):
            state = "dns"
        else:
            state = "unknown"
        return {"state": state, "detail": class_name,
                "latency_ms": round((time.monotonic() - started) * 1000)}
    except (TimeoutError, OSError, ssl.SSLError) as error:
        state = "timeout" if isinstance(error, TimeoutError) else "tls" if isinstance(error, ssl.SSLError) else "unknown"
        return {"state": state, "detail": type(error).__name__,
                "latency_ms": round((time.monotonic() - started) * 1000)}


def _consumer_environment(proxy):
    """Direct mode must not inherit the operator proxy; proxy mode sets only that URL."""
    environment = dict(os.environ)
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        environment.pop(key, None)
    if proxy:
        environment["http_proxy"] = environment["https_proxy"] = proxy
        environment["HTTP_PROXY"] = environment["HTTPS_PROXY"] = proxy
    environment["NO_PROXY"] = environment["no_proxy"] = ""
    return environment


def consumer_command(tool, argv):
    """The tool name is the executable. pip is the interpreter module, not a PATH guess."""
    if tool == "pip":
        return [sys.executable, "-m", "pip", *argv]
    return [tool, *argv]


def consumer_probe(tool, argv, proxy, timeout=15):
    """Run one real consumer command; classify by exit code, never by text."""
    started = time.monotonic()
    if tool == "pip":
        directory = tempfile.mkdtemp(prefix="base-net-probe-")
        argv = [argument if argument is not None else directory for argument in argv]
    else:
        directory = None
    command = consumer_command(tool, argv)
    environment = _consumer_environment(proxy)
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL, env=environment, check=False)
        code = result.returncode
        state = "ok" if code == 0 else "failed"
        return {"state": state, "code": code,
                "latency_ms": round((time.monotonic() - started) * 1000)}
    except subprocess.TimeoutExpired:
        return {"state": "timeout", "code": None,
                "latency_ms": round((time.monotonic() - started) * 1000)}
    except (OSError, subprocess.SubprocessError) as error:
        return {"state": "unavailable", "code": None, "detail": type(error).__name__,
                "latency_ms": round((time.monotonic() - started) * 1000)}
    finally:
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)


def probe_all(proxy=None):
    proxy = proxy if proxy is not None else proxy_url()
    results = {}
    for name, target in TARGETS.items():
        results[name] = {**target, "proxy": bool(proxy), "mode": "proxy" if proxy else "direct",
                         **_probe(target["url"], proxy)}
    for name, (tool, argv) in CONSUMER_PROBES.items():
        for mode, mode_proxy in (("direct", None), ("proxy", proxy)):
            outcome = consumer_probe(tool, argv, mode_proxy)
            results[f"{name}-{mode}"] = {"consumer": name, "proxy": bool(mode_proxy),
                                         "mode": mode, "tool": tool, **outcome}
    return {"schema": 1, "observed_at": int(time.time()),
            "proxy": proxy, "targets": results}


def read_history():
    try:
        data = json.loads(HISTORY.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("entries"), list) else {"entries": []}
    except (OSError, ValueError):
        return {"entries": []}


def record_probe(result):
    history = read_history()
    entries = history["entries"][-MAX_HISTORY + 1:]
    entries.append({"at": result["observed_at"],
                    "proxy": result["proxy"],
                    "summary": {name: target["state"] for name, target in result["targets"].items()}})
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    staged = HISTORY.with_name(HISTORY.name + ".staging")
    staged.write_text(json.dumps({"schema": 1, "entries": entries}, ensure_ascii=False))
    os.replace(staged, HISTORY)
    return entries


def snapshot():
    """One bounded full pass: probe, persist and return history + latest."""
    result = probe_all()
    entries = record_probe(result)
    return {"latest": result, "history": entries[-50:]}
