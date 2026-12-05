"""Network center backend (W13): probe matrix, read-only view and retest queue.

Reads and reports only. The independent Clash self-healing service keeps
ownership of node detection, selection and switching; this module never
calls it to change a node. It never changes system proxy, TUN, DNS, Tunnel
routes or production ingress. Direct GitHub probes are an explicit read-only
diagnosis. Snapshots and repairs stay inside a bounded queue.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
HISTORY = ROOT / "logs" / "network-center.json"
LATEST = ROOT / "logs" / "network-center-latest.json"
ALERTS = ROOT / "logs" / "network-center-alerts.json"
REPAIRS = ROOT / "logs" / "network-center-repairs.json"
MAX_HISTORY = 200
MAX_ALERTS = 100
TIMEOUT = 8
PROBE_BYTES = 4096
PROBE_WORKERS = 2
MAX_QUEUE = 8
MAX_ATTEMPTS = 3
STALE_SECONDS = 900
BACKGROUND_INTERVAL = 300
OPERATOR_COOLDOWN = 10
RETRY_CLASSIFICATIONS = {"timeout", "refused", "dns", "tls", "failed", "unknown"}
DOCKER_INFO = ("docker", "info", "--format", "{{.ServerVersion}}")
DOCKER_BUILDX = ("docker", "buildx", "ls")
_LOCK = threading.Lock()
_WAKE = threading.Condition(_LOCK)
_IO = threading.RLock()
_PENDING = []
_RUNNING = None
_WORKER = None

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
            return _outcome("ok", started, code=code)
    except urllib.error.HTTPError as error:
        return _outcome("http", started, code=error.code)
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
        return _outcome(state, started, detail=class_name)
    except (TimeoutError, OSError, ssl.SSLError) as error:
        state = "timeout" if isinstance(error, TimeoutError) else "tls" if isinstance(error, ssl.SSLError) else "unknown"
        return _outcome(state, started, detail=type(error).__name__)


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
        return _outcome(state, started, code=code)
    except subprocess.TimeoutExpired:
        return _outcome("timeout", started, code=None)
    except FileNotFoundError:
        return _outcome("unavailable", started, code=None, classification="unconfigured")
    except (OSError, subprocess.SubprocessError) as error:
        return _outcome("unavailable", started, code=None, detail=type(error).__name__,
                        classification="unknown")
    finally:
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)


def probe_all(proxy=None, github_direct=True):
    proxy = proxy if proxy is not None else proxy_url()
    results = {}
    for name, target in TARGETS.items():
        results[name] = {**target, "proxy": bool(proxy), "mode": "proxy" if proxy else "direct",
                         **_probe(target["url"], proxy)}
    for name, (tool, argv) in CONSUMER_PROBES.items():
        for mode, mode_proxy in (("direct", None), ("proxy", proxy)):
            if mode == "direct" and name == "git" and not github_direct:
                continue
            outcome = consumer_probe(tool, argv, mode_proxy)
            results[f"{name}-{mode}"] = {"consumer": name, "proxy": bool(mode_proxy),
                                         "mode": mode, "tool": tool, **outcome,
                                         "diagnosis": name == "git" and mode == "direct"}
    return {"schema": 1, "observed_at": int(time.time()),
            "proxy": proxy, "targets": results}


def read_history():
    try:
        data = json.loads(HISTORY.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("entries"), list) else {"entries": []}
    except (OSError, ValueError):
        return {"entries": []}


def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.staging")
    try:
        staged.write_text(text, encoding="utf-8")
        os.replace(staged, path)
    finally:
        try:
            staged.unlink()
        except OSError:
            pass


def record_probe(result):
    with _IO:
        history = read_history()
        entries = history["entries"][-MAX_HISTORY + 1:]
        entries.append({"at": result["observed_at"],
                        "proxy": result["proxy"],
                        "summary": {name: target["state"] for name, target in result["targets"].items()}})
        _atomic_write(HISTORY, json.dumps({"schema": 1, "entries": entries}, ensure_ascii=False))
        return entries


def snapshot(github_direct=True):
    """One bounded full pass: probe, persist and return history + latest."""
    result = probe_all(github_direct=github_direct)
    result.setdefault("targets", {}).update(probe_local())
    result["registry_generation"] = registry_generation()
    result["schema"] = 2
    entries = record_probe(result)
    write_latest(result)
    return {"latest": result, "history": entries[-50:]}


def _outcome(state, started, code=None, detail=None, classification=None):
    if classification is None:
        if code in (401, 403):
            classification = "auth"
        elif code == 429:
            classification = "rate_limit"
        elif state == "ok":
            classification = "reachable"
        elif state == "failed":
            classification = "failed"
        elif state == "unavailable":
            classification = "unconfigured"
        elif state in CLASSES:
            classification = state
        else:
            classification = "unknown"
    payload = {"state": state, "classification": classification,
               "latency_ms": round((time.monotonic() - started) * 1000)}
    if code is not None:
        payload["code"] = code
    if detail:
        payload["detail"] = detail
    return payload


def _read_json(path, fallback):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback
    return data if isinstance(data, dict) else fallback


def _write_json(path, payload):
    with _IO:
        _atomic_write(path, json.dumps(payload, ensure_ascii=False))


_SECRET = re.compile(r"(?i)(authorization|token|password|secret|bearer )")


def _scrub(value):
    if isinstance(value, dict):
        return {key: _scrub(item) for key, item in value.items()
                if key not in ("argv", "stdout", "stderr", "env")}
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    if isinstance(value, str) and _SECRET.search(value):
        return "redacted"
    return value


def write_latest(result):
    _write_json(LATEST, _scrub(result))


def read_latest():
    data = _read_json(LATEST, None)
    if not isinstance(data, dict) or not isinstance(data.get("targets"), dict):
        return None
    return data


def read_alerts():
    data = _read_json(ALERTS, {"alerts": []})
    alerts = data.get("alerts") if isinstance(data, dict) else None
    return alerts if isinstance(alerts, list) else []


def record_alert(entry):
    with _IO:
        alerts = read_alerts()
        for previous in reversed(alerts):
            if previous.get("target") != entry.get("target"):
                continue
            if previous.get("reason") == entry.get("reason"):
                return alerts
            break
        alerts = alerts[-(MAX_ALERTS - 1):]
        alerts.append(entry)
        _write_json(ALERTS, {"schema": 1, "alerts": alerts})
        return alerts


def read_repairs():
    data = _read_json(REPAIRS, {"repairs": {}})
    repairs = data.get("repairs") if isinstance(data, dict) else None
    return repairs if isinstance(repairs, dict) else {}


def write_repairs(repairs):
    _write_json(REPAIRS, {"schema": 1, "repairs": repairs})


REGISTRY = (
    {"id": "github-api", "kind": "http", "consumer": "github", "modes": ("proxy",), "direct": "diagnosis", "timeout": 8},
    {"id": "base-origin", "kind": "http", "consumer": "web", "modes": ("proxy",), "direct": "diagnosis", "timeout": 8},
    {"id": "git", "kind": "consumer", "consumer": "github", "modes": ("proxy",), "direct": "diagnosis", "timeout": 15},
    {"id": "npm", "kind": "dependency", "consumer": "npm", "modes": ("direct", "proxy"), "timeout": 15,
     "source": "https://registry.npmjs.org/"},
    {"id": "pip", "kind": "dependency", "consumer": "pip", "modes": ("direct", "proxy"), "timeout": 15,
     "source": "https://pypi.org/simple/six/"},
    {"id": "uid", "kind": "identity", "consumer": "process", "modes": ("observe",), "timeout": 2},
    {"id": "container", "kind": "container", "consumer": "docker", "modes": ("observe",), "timeout": 4},
    {"id": "buildkit", "kind": "buildkit", "consumer": "buildkit", "modes": ("observe",), "timeout": 4},
    {"id": "tunnel", "kind": "tunnel", "consumer": "cloudflared", "modes": ("observe",), "timeout": 4},
    {"id": "internal-web", "kind": "internal", "consumer": "web", "modes": ("observe",), "timeout": 2},
    {"id": "internal-db", "kind": "internal", "consumer": "database", "modes": ("observe",), "timeout": 4},
    {"id": "clash-listener", "kind": "clash", "consumer": "clash", "modes": ("observe",), "timeout": 2},
)
REGISTRY_BY_ID = {spec["id"]: spec for spec in REGISTRY}
LOCAL_KINDS = {"identity", "container", "buildkit", "tunnel", "internal", "clash"}


def public_registry():
    rows = []
    for spec in REGISTRY:
        row = {"id": spec["id"], "kind": spec["kind"], "consumer": spec["consumer"],
               "modes": list(spec["modes"]), "timeout": spec["timeout"]}
        if "direct" in spec:
            row["direct"] = spec["direct"]
        if "source" in spec:
            row["source"] = spec["source"]
        rows.append(row)
    return rows


def registry_generation():
    payload = json.dumps(public_registry(), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def lookup(target):
    if not isinstance(target, str) or not re.fullmatch(r"[a-z0-9-]{1,40}", target):
        return None, None
    if target in REGISTRY_BY_ID:
        return REGISTRY_BY_ID[target], None
    if "-" in target:
        base, suffix = target.rsplit("-", 1)
        if suffix in ("direct", "proxy", "observe") and base in REGISTRY_BY_ID:
            return REGISTRY_BY_ID[base], suffix
    return None, None


def target_key(spec, mode):
    if spec["kind"] in ("http",) or spec["kind"] in LOCAL_KINDS:
        return spec["id"]
    return f"{spec['id']}-{mode}"


def _service_probe(labels):
    from app.host_service_console import probe
    return probe(labels)


def _service_outcome(service_id, started):
    from app.host_service_console import SERVICES
    try:
        row = _service_probe(SERVICES[service_id][1])
    except (OSError, subprocess.SubprocessError, KeyError):
        return _outcome("unknown", started, classification="unknown")
    observed = row.get("state") if isinstance(row, dict) else None
    if observed not in ("running", "loaded_idle", "not_visible", "unknown", "last_exit_failed"):
        observed = "unknown"
    if observed in ("running", "loaded_idle"):
        state, classification = "ok", "reachable"
    elif observed == "not_visible":
        state, classification = "unavailable", "unconfigured"
    elif observed == "last_exit_failed":
        state, classification = "failed", "failed"
    else:
        state, classification = "unknown", "unknown"
    return {**_outcome(state, started, classification=classification), "detail": observed,
            "mode": "observe", "proxy": False}


def _run_fixed(argv, timeout):
    started = time.monotonic()
    try:
        result = subprocess.run(
            list(argv), capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL, check=False)
    except FileNotFoundError:
        return _outcome("unavailable", started, classification="unconfigured")
    except subprocess.TimeoutExpired:
        return _outcome("timeout", started)
    except (OSError, subprocess.SubprocessError):
        return _outcome("unavailable", started, classification="unknown")
    if result.returncode == 0:
        return _outcome("ok", started, code=0)
    if result.returncode == 127:
        return _outcome("unavailable", started, code=127, classification="unconfigured")
    return _outcome("unknown", started, code=result.returncode, classification="unknown")


def _web_port():
    """The port this process was asked to bind. Never guess another listener."""
    for index, item in enumerate(sys.argv):
        if item == "--port" and index + 1 < len(sys.argv) and sys.argv[index + 1].isdigit():
            port = int(sys.argv[index + 1])
        elif item.startswith("--port=") and item[7:].isdigit():
            port = int(item[7:])
        else:
            continue
        if 1 <= port <= 65535:
            return port
    for name in ("BASE_PREVIEW_PORT", "APP_ACCEPTANCE_PORT", "PORT"):
        raw = os.environ.get(name, "")
        if raw.isdigit() and 1 <= int(raw) <= 65535:
            return int(raw)
    return None


def _probe_loopback():
    """Read one status line from this process's health route. No redirects, no proxy."""
    started = time.monotonic()
    port = _web_port()
    if port is None:
        return {**_outcome("unavailable", started, classification="unconfigured"),
                "mode": "observe", "proxy": False, "consumer": "web"}
    request = b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
            sock.settimeout(2)
            sock.sendall(request)
            raw = sock.recv(128)
    except ConnectionRefusedError:
        return {**_outcome("refused", started), "mode": "observe", "proxy": False, "consumer": "web"}
    except TimeoutError:
        return {**_outcome("timeout", started), "mode": "observe", "proxy": False, "consumer": "web"}
    except OSError:
        return {**_outcome("unknown", started), "mode": "observe", "proxy": False, "consumer": "web"}
    line = raw.split(b"\r\n", 1)[0].decode("ascii", "replace")
    parts = line.split()
    code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else None
    state = "ok" if code is not None else "unknown"
    return {**_outcome(state, started, code=code), "mode": "observe", "proxy": False, "consumer": "web"}


def _probe_clash():
    started = time.monotonic()
    try:
        url = proxy_url()
    except urllib.error.URLError:
        url = None
    if not url:
        outcome = _outcome("unavailable", started, classification="unconfigured")
    else:
        parsed = urlsplit(url)
        host = parsed.hostname
        if host not in ("127.0.0.1", "localhost", "::1") or not parsed.port:
            outcome = _outcome("unknown", started, classification="unknown")
        else:
            try:
                with socket.create_connection((host, parsed.port), timeout=2):
                    outcome = _outcome("ok", started)
            except ConnectionRefusedError:
                outcome = _outcome("refused", started)
            except TimeoutError:
                outcome = _outcome("timeout", started)
            except OSError:
                outcome = _outcome("unknown", started)
    outcome.update(mode="observe", proxy=False, consumer="clash", operable=False,
                   owner="independent-clash")
    return outcome


def probe_uid():
    started = time.monotonic()
    uid, euid = os.getuid(), os.geteuid()
    return {**_outcome("ok", started, code=uid), "detail": "same" if uid == euid else "euid-differs",
            "mode": "observe", "proxy": False, "consumer": "process"}


def run_target(spec, mode, diagnosis=False):
    """Probe one registered target. The mode selects the path; nothing here edits routes."""
    if spec["kind"] == "http":
        proxy = None if mode == "direct" else proxy_url()
        url = TARGETS[spec["id"]]["url"]
        outcome = _probe(url, proxy, timeout=spec["timeout"])
        outcome.update(consumer=spec["consumer"], proxy=bool(proxy), mode=mode, url=url,
                       diagnosis=mode == "direct")
        return outcome
    if spec["kind"] in ("consumer", "dependency"):
        proxy = None if mode == "direct" else proxy_url()
        tool, argv = CONSUMER_PROBES[spec["id"]]
        outcome = consumer_probe(tool, argv, proxy, timeout=spec["timeout"])
        outcome.update(consumer=spec["consumer"], proxy=bool(proxy), mode=mode, tool=tool,
                       diagnosis=bool(diagnosis and mode == "direct"))
        if "source" in spec:
            outcome["source"] = spec["source"]
        return outcome
    if spec["id"] == "uid":
        return probe_uid()
    if spec["id"] == "container":
        outcome = _run_fixed(DOCKER_INFO, spec["timeout"])
        outcome.update(mode="observe", proxy=False, consumer="docker", tool="docker")
        return outcome
    if spec["id"] == "buildkit":
        outcome = _run_fixed(DOCKER_BUILDX, spec["timeout"])
        outcome.update(mode="observe", proxy=False, consumer="buildkit", tool="docker")
        return outcome
    if spec["id"] == "tunnel":
        outcome = _service_outcome("tunnel", time.monotonic())
        outcome["consumer"] = "cloudflared"
        return outcome
    if spec["id"] == "internal-web":
        return _probe_loopback()
    if spec["id"] == "internal-db":
        outcome = _service_outcome("database", time.monotonic())
        outcome["consumer"] = "database"
        return outcome
    if spec["id"] == "clash-listener":
        return _probe_clash()
    return _outcome("unknown", time.monotonic(), classification="unknown")


def _local_probe(name):
    return run_target(REGISTRY_BY_ID[name], "observe")


def probe_local():
    names = [spec["id"] for spec in REGISTRY if spec["kind"] in LOCAL_KINDS]
    results = {}
    with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as pool:
        futures = {pool.submit(_local_probe, name): name for name in names}
        for future, name in ((future, futures[future]) for future in futures):
            try:
                results[name] = future.result()
            except Exception:
                results[name] = _outcome("unknown", time.monotonic(), classification="unknown")
    return results


def _public_ticket(job, started):
    return {"id": job["id"], "kind": job["kind"], "target": job.get("target"),
            "mode": job.get("mode"), "started": started, "automatic": bool(job.get("automatic"))}


def queue_snapshot():
    with _WAKE:
        tickets = [_public_ticket(job, False) for job in _PENDING]
        running = _RUNNING is not None
        if _RUNNING is not None:
            tickets.insert(0, _public_ticket(_RUNNING, True))
        return {"pending": len(_PENDING), "running": running, "tickets": tickets,
                "limit": MAX_QUEUE, "workers": PROBE_WORKERS}


def action_catalog():
    pending = any(not ticket["started"] and ticket["kind"] == "retest" and not ticket["automatic"]
                  for ticket in queue_snapshot()["tickets"])
    return [
        {"id": "retest", "enabled": True, "reason": "入队复测，不在读取状态时探测"},
        {"id": "diagnose-direct", "enabled": True, "reason": "仅对标明 diagnosis 的目标做只读直连，不改变代理"},
        {"id": "clash-switch", "enabled": False, "reason": "节点切换由独立 Clash 服务负责，本模块没有已审核控制接口"},
        {"id": "tunnel-route", "enabled": False, "reason": "禁止修改生产路由"},
        {"id": "rollback", "enabled": pending, "reason": "只能撤回尚未开始的复测；只读探测不修改网络配置"},
    ]


def _freshness(latest):
    if not latest or latest.get("partial") or latest.get("observed_at") is None:
        return "unknown"
    try:
        age = int(time.time()) - int(latest["observed_at"])
    except (TypeError, ValueError):
        return "expired"
    if latest.get("registry_generation") != registry_generation() or age > STALE_SECONDS:
        return "expired"
    return "fresh"


def view():
    """Return the stored snapshot. This function does not probe."""
    latest = read_latest()
    history = read_history()["entries"][-50:]
    clash_state = "unknown"
    if latest and isinstance(latest.get("targets"), dict):
        clash_state = latest["targets"].get("clash-listener", {}).get("state", "unknown")
    return {
        "latest": latest,
        "history": history,
        "freshness": _freshness(latest),
        "registry": public_registry(),
        "queue": queue_snapshot(),
        "alerts": read_alerts()[-20:],
        "actions": action_catalog(),
        "clash": {"operable": False, "owner": "independent-clash", "state": clash_state,
                  "reason": "节点切换由独立 Clash 服务负责，本模块没有已审核控制接口"},
        "notification": "unknown",
    }


def _cooling():
    try:
        entries = read_history()["entries"]
    except (OSError, ValueError, AttributeError):
        return False
    if not entries:
        return False
    try:
        newest = max(int(entry["at"]) for entry in entries)
    except (TypeError, ValueError, KeyError):
        return False
    return int(time.time()) - newest < OPERATOR_COOLDOWN


def _reject(status, reason):
    return {"accepted": False, "http_status": status, "reason": reason, "ticket": None}


def enqueue(kind="snapshot", target=None, mode=None, diagnosis=False, automatic=False,
            repeat=False, not_before=0, start_worker=True):
    if target:
        kind = "retest"
    spec = None
    if kind == "retest":
        spec, implied = lookup(target)
        if spec is None:
            return _reject(409, "目标不在注册表中")
        mode = mode or implied or spec["modes"][0]
        if mode not in ("direct", "proxy", "observe"):
            return _reject(409, "探测模式无效")
        allowed = mode in spec["modes"] or (mode == "direct" and spec.get("direct") == "diagnosis" and diagnosis)
        if not allowed:
            if mode == "direct" and spec.get("consumer") == "github" and not diagnosis:
                return _reject(409, "GitHub 直连只允许显式只读诊断")
            return _reject(409, "该目标不允许此探测模式")
        if mode == "direct" and spec.get("direct") == "diagnosis" and not diagnosis:
            return _reject(409, "直连诊断必须显式请求")
    elif kind != "snapshot":
        return _reject(409, "队列项无效")
    cooling = False if automatic else _cooling()
    with _WAKE:
        if kind == "snapshot" and not automatic and cooling:
            if _RUNNING is not None and _RUNNING["kind"] == "snapshot":
                return {"accepted": True, "http_status": 202, "reason": "快照正在执行", "ticket": _RUNNING["id"]}
            return _reject(429, "复测过于频繁，请稍后再试")
        if kind == "snapshot":
            for job in _PENDING:
                if job["kind"] == "snapshot":
                    if not automatic:
                        # This pass is the operator's, so it must include git-direct.
                        # Keep an existing repeat so the 300s chain is not dropped.
                        job["automatic"] = False
                        job["not_before"] = 0
                        _WAKE.notify()
                    elif repeat:
                        job["repeat"] = True
                    return {"accepted": True, "http_status": 202, "reason": "快照已在队列", "ticket": job["id"]}
        else:
            for job in _PENDING:
                if job["kind"] == "retest" and job.get("target") == spec["id"] and job.get("mode") == mode:
                    return {"accepted": True, "http_status": 202, "reason": "相同复测已在队列", "ticket": job["id"]}
        if not automatic and cooling:
            return _reject(429, "复测过于频繁，请稍后再试")
        reserved = kind == "snapshot" and automatic and repeat
        if len(_PENDING) >= MAX_QUEUE and not (reserved and len(_PENDING) == MAX_QUEUE):
            return _reject(429, "复测队列已满")
        job = {"id": secrets.token_hex(8), "kind": kind, "target": None if spec is None else spec["id"],
               "mode": mode, "diagnosis": bool(diagnosis), "automatic": bool(automatic),
               "repeat": bool(repeat), "not_before": float(not_before or 0)}
        _PENDING.append(job)
        _WAKE.notify()
        ticket = job["id"]
    if start_worker:
        ensure_worker()
    return {"accepted": True, "http_status": 202, "reason": "已入队", "ticket": ticket}


def rollback(ticket):
    if not isinstance(ticket, str) or not re.fullmatch(r"[0-9a-f]{16}", ticket):
        return {"rolled_back": False, "applied": False, "http_status": 400, "reason": "复测单号无效"}
    removed = None
    refused = False
    with _WAKE:
        for job in list(_PENDING):
            if job["id"] != ticket:
                continue
            if job.get("automatic") or job.get("repeat") or job.get("kind") != "retest":
                refused = True
                break
            _PENDING.remove(job)
            removed = job
            _WAKE.notify_all()
            break
    if refused:
        return {"rolled_back": False, "applied": False, "http_status": 409,
                "reason": "后台快照和自动复测不能撤回"}
    if removed is None:
        return {"rolled_back": False, "applied": False, "http_status": 409,
                "reason": "只能撤回尚未开始的复测；进行中的只读探测不会修改网络配置"}
    record_alert({"at": int(time.time()), "target": removed.get("target") or "snapshot",
                  "mode": removed.get("mode") or "", "classification": "unknown",
                  "reason": "rolled-back", "notification": "unknown"})
    payload = view()
    payload.update(rolled_back=True, applied=False, ticket=ticket)
    return payload


def _store_outcome(spec, mode, outcome):
    """Update one target. A partial retest must not refresh the snapshot clock."""
    latest = read_latest()
    if latest is None:
        latest = {"schema": 2, "observed_at": None, "proxy": None, "targets": {},
                  "registry_generation": None, "partial": True}
    stored = dict(outcome)
    stored["observed_at"] = int(time.time())
    latest.setdefault("targets", {})[target_key(spec, mode)] = stored
    write_latest(latest)
    return latest


def _arm_repeat():
    return enqueue(kind="snapshot", automatic=True, repeat=True,
                   not_before=time.time() + BACKGROUND_INTERVAL, start_worker=False)


def execute(job):
    try:
        if job["kind"] == "snapshot":
            # Automatic refresh keeps GitHub on the proxy. Direct git is an explicit diagnosis.
            done = snapshot(github_direct=not job.get("automatic"))
            if job.get("repeat"):
                _arm_repeat()
            schedule_repairs(done["latest"])
            return done
        spec, _implied = lookup(job.get("target"))
        if spec is None:
            return None
        mode = job.get("mode") or spec["modes"][0]
        outcome = run_target(spec, mode, diagnosis=bool(job.get("diagnosis")))
        latest = _store_outcome(spec, mode, outcome)
        if outcome.get("state") == "ok":
            repairs = read_repairs()
            repairs.pop(target_key(spec, mode), None)
            write_repairs(repairs)
        return latest
    finally:
        if job.get("kind") == "snapshot" and job.get("repeat"):
            try:
                _arm_repeat()
            except Exception:
                pass


def schedule_repairs(result):
    """Queue one read-only retest of a failed context. Never edits routes or Clash."""
    targets = result.get("targets") if isinstance(result, dict) else None
    if not isinstance(targets, dict):
        return []
    repairs = read_repairs()
    queued = []
    for key, target in targets.items():
        if not isinstance(target, dict):
            continue
        if target.get("state") == "ok":
            repairs.pop(key, None)
            continue
        if target.get("diagnosis") or (
                target.get("mode") == "direct" and target.get("consumer") in ("git", "github")):
            record_alert({"at": int(time.time()), "target": key, "mode": "direct",
                          "classification": target.get("classification") or "unknown",
                          "reason": "direct-diagnosis-not-retried", "notification": "unknown"})
            continue
        classification = target.get("classification") or target.get("state") or "unknown"
        if classification not in RETRY_CLASSIFICATIONS:
            record_alert({"at": int(time.time()), "target": key, "mode": target.get("mode") or "",
                          "classification": classification, "reason": "not-retriable",
                          "notification": "unknown"})
            continue
        record = repairs.get(key) if isinstance(repairs.get(key), dict) else {"attempts": 0}
        if int(record.get("attempts") or 0) >= MAX_ATTEMPTS:
            record_alert({"at": int(time.time()), "target": key, "mode": target.get("mode") or "",
                          "classification": classification, "reason": "attempts-exhausted",
                          "notification": "unknown"})
            continue
        spec, implied = lookup(key)
        if spec is None:
            continue
        mode = target.get("mode") or implied or spec["modes"][0]
        with _WAKE:
            already = any(job["kind"] == "retest" and job.get("target") == spec["id"] and job.get("mode") == mode
                          for job in _PENDING)
            full = len(_PENDING) >= MAX_QUEUE
        if already:
            continue
        if full:
            record_alert({"at": int(time.time()), "target": key, "mode": mode,
                          "classification": classification, "reason": "queue-full",
                          "notification": "unknown"})
            continue
        result_enqueue = enqueue(kind="retest", target=spec["id"], mode=mode, automatic=True, start_worker=False)
        if result_enqueue.get("reason") != "已入队":
            if result_enqueue.get("reason") != "相同复测已在队列":
                record_alert({"at": int(time.time()), "target": key, "mode": mode,
                              "classification": classification, "reason": "not-queued",
                              "notification": "unknown"})
            continue
        record["attempts"] = int(record.get("attempts") or 0) + 1
        record["last"] = int(time.time())
        repairs[key] = record
        queued.append(result_enqueue["ticket"])
    write_repairs(repairs)
    return queued


def _pop_ready(now):
    for index, job in enumerate(_PENDING):
        if job.get("not_before", 0) <= now:
            return _PENDING.pop(index)
    return None


def _loop():
    global _RUNNING
    while True:
        with _WAKE:
            while True:
                now = time.time()
                job = _pop_ready(now)
                if job is not None:
                    break
                future = [job["not_before"] for job in _PENDING if job.get("not_before", 0) > now]
                wait = 30 if not future else max(0.1, min(30, min(future) - now))
                _WAKE.wait(timeout=wait)
            _RUNNING = job
        try:
            execute(job)
        except Exception:
            try:
                record_alert({"at": int(time.time()), "target": job.get("target") or "snapshot",
                              "mode": job.get("mode") or "", "classification": "unknown",
                              "reason": "probe-failed", "notification": "unknown"})
            except Exception:
                pass
        finally:
            with _WAKE:
                _RUNNING = None


def ensure_worker():
    global _WORKER
    if os.getenv("PYTEST_CURRENT_TEST"):
        return False
    with _WAKE:
        if _WORKER is not None and _WORKER.is_alive():
            return True
        _WORKER = threading.Thread(target=_loop, name="network-center", daemon=True)
        _WORKER.start()
        return True


def start_background():
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("NETWORK_CENTER_BACKGROUND") == "0":
        return False
    enqueue(kind="snapshot", automatic=True, repeat=True, start_worker=True)
    return True


def reset_runtime():
    global _RUNNING
    with _WAKE:
        _PENDING.clear()
        _RUNNING = None
