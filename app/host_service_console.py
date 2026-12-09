"""Local service console for the foundation Preview administrator.

Only fixed launchd jobs and bounded diagnostic summaries. No arbitrary command,
path, credentials, sudo or cross-user mutation.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from collections import defaultdict, deque
import json
import math
import os
from pathlib import Path
import platform
import re
import stat
import subprocess

from . import operations

ROOT = Path(__file__).resolve().parents[1]
# id: (display label, fixed launchd labels, interval seconds, control, log basenames)
SERVICES = {
    "web": ("Web 服务", ("com.layho.basepreview.web",), None, "restart", ("serve.out.log", "serve.err.log", "com.layho.basepreview.web.out", "com.layho.basepreview.web.err")),
    "database": ("PostgreSQL 数据库", ("com.layho.basepreview.db",), None, None, ("com.layho.basepreview.db.out", "com.layho.basepreview.db.err")),
    "tunnel": ("Cloudflare Tunnel", ("com.cloudflare.cloudflared", "homebrew.mxcl.cloudflared", "com.cloudflare.cloudflared.service"), None, None, ()),
    "feedback": ("需求与反馈同步", ("com.layho.basepreview.feedback",), 60, "run", ("feedback.out.log", "feedback.err.log", "com.layho.basepreview.feedback.out", "com.layho.basepreview.feedback.err")),
    "preview": ("Preview 合并协调器", ("com.layho.delivery.preview-merge", "com.layho.macci-preview-merge"), 60, "run", ("preview-merge.log", "preview-merge.stderr.log")),
    "updater": ("Preview 部署更新器", ("com.layho.basepreview.updater",), 300, "run", ("update.out.log", "update.err.log", "com.layho.basepreview.updater.out", "com.layho.basepreview.updater.err")),
    "publish": ("Main 发布协调器", ("com.layho.delivery.main-publish", "com.layho.macci-main-publish"), 60, "run", ("main-publish.log", "main-publish.stderr.log")),
    "receipts": ("部署状态回执", ("com.layho.delivery.receipts", "com.layho.macci-receipt-delivery"), 60, "run", ("receipt-delivery.log", "receipt-delivery.stderr.log")),
    "agent-service": ("公共 Agent 服务", ("com.layho.base-agent",), None, "restart", ()),
    "hostops": ("HostOps Agent", ("com.layho.hostops.agent",), None, "restart", ("agent.log", "agent.stderr.log", "hostops.log", "hostops.stderr.log")),
}
# The unloaded com.layho.macci test executor stays out of this list. Delivery
# jobs use com.layho.delivery.*. The second label is only the legacy name, so
# a console probe still sees a service until that plist is unloaded.
RUNTIME_IDS = {"preview", "publish", "receipts"}
DUTY = {
    "web": "基座 Preview 站点。",
    "database": "Preview 数据库。此处只诊断。",
    "tunnel": "公网入口。此处只诊断。",
    "feedback": "同步需求与反馈。",
    "preview": "测试通过后合并到 Preview。不写 CI 测试状态。",
    "updater": "把已合并的 Preview 部署到本机验收站点。",
    "publish": "受权后的 Main 发布路径。未加载时不会自动发布。",
    "receipts": "CI 测试状态由 Gitea Actions 写入 delivery-ci/exact-candidate。本服务只把 Preview 部署结果写成提交状态 macmini/deployment-v1，并在部署失败时补建任务；失败后下一轮自动重试。不跑测试、不合并、不发布 Main。",
    "agent-service": "公共 Agent 服务。",
    "hostops": "宿主运维代理。",
}
MAX_BYTES = 65536
MAX_API_DIAGNOSTIC_BYTES = 2 * 1024 * 1024
API_DIAGNOSTIC_MODULES = ("tasks", "pr_tracking", "release_notes", "deployment", "version",
                          "feedback_issue_states", "capabilities", "notifications")
API_DIAGNOSTIC_ROUTES = {"/api/v1/development-tasks", "/api/release-notes",
                         "/api/v1/deploy/status", "/api/hostops/v1/agent-pool/capabilities",
                         "/api/version", "/api/v1/feedback"}


def enabled():
    return os.getenv("APP_BASE_PREVIEW") == "1" and platform.system() == "Darwin" and os.getuid() != 0


def stamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def run_launchctl(*args):
    return subprocess.run(["/bin/launchctl", *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=15 if args and args[0] == "kickstart" else 4, check=False)


def diagnostic_domains():
    """Read-only probes of fixed labels; never grant cross-user actions."""
    uid = os.getuid()
    domains = [f"gui/{uid}", "system", f"user/{uid}"]
    candidates = set()
    try:
        console_uid = os.stat("/dev/console").st_uid
        if console_uid > 0:
            candidates.add(console_uid)
    except OSError:
        pass
    # Preview services owned by the approved operator run in that user's GUI
    # domain; the web service is a different uid and cannot read it otherwise.
    for name in ("APP_OPERATOR_UID",):
        try:
            value = int(os.environ.get(name, ""))
        except ValueError:
            value = 0
        if 0 < value < 2**32:
            candidates.add(value)
    try:
        import pwd
        candidates.add(pwd.getpwnam("layho").pw_uid)
    except (KeyError, OSError):
        pass
    for candidate in sorted(candidates):
        if candidate != uid:
            domains.extend((f"gui/{candidate}", f"user/{candidate}"))
    return domains


def probe(labels):
    """Never return launchctl environment or raw command arguments."""
    unknown = False
    for label in labels:
        for domain in diagnostic_domains():
            target = f"{domain}/{label}"
            try:
                result = run_launchctl("print", target)
            except (OSError, subprocess.SubprocessError):
                unknown = True
                continue
            if result.returncode:
                if not re.search(r"could not find service|could not find domain", result.stderr, re.I):
                    unknown = True
                continue
            raw = result.stdout
            def number(key):
                match = re.search(r"(?m)^\s*" + key + r"\s*=\s*(-?\d{1,10})(?:\s+seconds)?\s*$", raw)
                return int(match[1]) if match else None
            state = re.search(r"(?m)^\s*state\s*=\s*([a-z ]+)\s*$", raw)
            pid, code = number("pid"), number("last exit code")
            return {"target": target, "label": label, "pid": pid, "last_exit_code": code,
                    "runs": number("runs"), "interval_seconds": number("run interval"),
                    "state": "running" if pid or (state and state[1] == "running") else
                    "last_exit_failed" if code not in (0, None) else "loaded_idle"}
    return {"target": None, "label": labels[0], "state": "unknown" if unknown else "not_visible"}


def log_paths(service_id):
    if service_id not in SERVICES:
        raise ValueError("unknown service")
    if service_id in RUNTIME_IDS:
        base = Path.home() / ".local/share/macmini-pr-tests"
    elif service_id == "hostops":
        base = Path.home() / ".hostops"
    else:
        base = ROOT / "logs"
    paths = [base / name for name in SERVICES[service_id][4]]
    if service_id == "macci":
        # Runner logs are per exact candidate; do not include other applications.
        candidates = []
        try:
            for path in base.glob("layho--web-app-init-base-env-*.log"):
                if not re.fullmatch(r"layho--web-app-init-base-env-\d+-[0-9a-f]{12}-[0-9a-f]{12}\.log", path.name):
                    continue
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
                    candidates.append((info.st_mtime, path))
        except OSError:
            pass
        paths.extend(path for _, path in sorted(candidates, reverse=True)[:3])
    return paths


def safe_file(path):
    # No symlink traversal, special files or foreign-owner logs.
    if path.resolve() != path.absolute():
        raise OSError("non-canonical log path")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stream = os.fdopen(fd, "rb")
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        stream.close()
        raise OSError("unsupported log owner or type")
    return stream, info


def summary_line(line):
    """Extract bounded, recognized diagnostic fields, not arbitrary log text."""
    when = re.match(r"^(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:Z)?)", line)
    prefix = when[1] + " " if when else ""
    patterns = (
        r"\bAcceptance #\d+: published main [0-9a-f]{40}\b",
        r"\bAcceptance #\d+: (?:main baseline changed; no release|test/PR evidence missing or stale|blocked: [A-Za-z]{1,40})",
        r"\bMain publisher blocked: [A-Za-z]{1,40}",
        r"\b(?:MacCI report delivery pending; will retry|MacCI report unavailable; local test log retained|Deployment status delivery pending; will retry|Deployment failure issue delivery pending; will retry|Administrator-pinned Preview evidence target is unavailable; will retry|Deployment journal delivery unavailable; will retry|Receipt delivery deferred; retry next tick|Another receipt sender is active; retry next tick|Receipt delivery lock unavailable; retry next tick|Preview integration trigger failed; scheduled coordinator can retry)\b",
        r"\bPR #\d+: (?:Preview updater signalled|preview advanced to tested SHA [0-9a-f]{40}; GitHub merged=(?:True|False))",
        r"\b(?:DEPLOY_OK|ROLLBACK_OK|ROLLBACK_FAILED|Failed SHA held:|Already at tracked branch SHA) [0-9a-f]{40}",
        r"\bHost pytest failed \(exit \d+\)",
        r"\b(?:frontend|Frontend) (?:build|test) failed\b",
        r"\b(?:HTTP Error|HTTPError:|HTTP status|HTTP) [45]\d\d\b",
        r"\bcurl: \(\d+\)(?: The requested URL returned error: \d{3})?",
        r"\b(?:tests/[A-Za-z0-9_/]{1,120}\.py::[A-Za-z_][A-Za-z0-9_:]{1,160})",
        r"\b(?:frontend/)?(?:src|tests)/[A-Za-z0-9_./-]{1,180}\.(?:tsx?|jsx?|mjs|css)\(\d{1,7},\d{1,7}\): TS\d{4,5}",
        r"\b\d+ passed(?:, \d+ skipped)?(?: in \d+(?:\.\d+)?s)?",
        r"\b(?:Health check failed|Startup checks passed|GitHub token absent|Development task sync did not complete|Active PR sync failed|trusted MacCI evidence channel is not configured|MacCI job active|Schema current: \d+ migrations)\b",
        r"\b(?:PermissionError|TimeoutError|ConnectionError|URLError|HTTPError|ConnectionRefusedError|ModuleNotFoundError|OperationalError|IntegrityError)\b",
        r"\b(?:permission denied|connection refused|timed out|could not resolve host|no space left on device)\b",
        r"\bHostOps (?:service action failed|action requested): (?:web|database|tunnel|feedback|macci|preview|updater|publish|receipts|hostops) (?:run|restart)\b",
    )
    for pattern in patterns:
        match = re.search(pattern, line, re.I)
        if match:
            return prefix + match[0]
    return None


def logs(service_id):
    if service_id not in SERVICES:
        raise ValueError("unknown service")
    sources = []
    for path in log_paths(service_id):
        try:
            stream, info = safe_file(path)
            with stream:
                offset = max(0, info.st_size - MAX_BYTES)
                stream.seek(offset)
                raw = stream.read(MAX_BYTES).decode("utf-8", "replace")
            lines = raw.splitlines()[1 if offset else 0:]
            selected = [value for line in lines if (value := summary_line(line))]
            sources.append({"name": path.name, "modified_at": stamp(info.st_mtime),
                            "lines": selected[-80:], "omitted": len(lines) - min(80, len(selected))})
        except (OSError, ValueError):
            continue
    if service_id == "web":
        sources.extend(api_query_diagnostic_sources())
    events = []
    if service_id in {"web", "updater", "feedback"}:
        try:
            events = [e for e in operations.recent_operations(ROOT / "logs/operations.tsv")
                      if (e["code"].startswith("feedback_") if service_id == "feedback" else
                          e["code"] == "startup_ok" if service_id == "web" else
                          not e["code"].startswith("feedback_"))][:60]
        except OSError:
            pass
    return {"service_id": service_id, "sources": sources, "events": events}


def _bounded_json(path: Path):
    stream, info = safe_file(path)
    with stream:
        if info.st_size > MAX_API_DIAGNOSTIC_BYTES:
            return None, info
        value = json.loads(stream.read(MAX_API_DIAGNOSTIC_BYTES + 1).decode("utf-8"))
    return value, info


def _safe_label(value, limit=100):
    if (not isinstance(value, str)
            or re.fullmatch(r"[A-Za-z0-9_-]{32,}", value)
            or re.search(r"(?i)(?:token|secret|password|authorization|credential)\s*[:=]", value)
            or re.search(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{16,}", value)):
        return None
    cleaned = re.sub(r"[^A-Za-z0-9_.:/+-]", "_", value[:limit])
    return cleaned or None


def _safe_identity(value, length):
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{" + str(length) + r"}", value):
        return value
    return None


def _api_snapshot_diagnostic():
    path = ROOT / "logs" / "api-query-snapshot.json"
    try:
        data, info = _bounded_json(path)
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    modules = data.get("module_statuses") if isinstance(data.get("module_statuses"), dict) else {}
    lines = ["snapshot " + json.dumps({"generation":_safe_identity(data.get("generation"),32),
        "synced_at":_safe_label(data.get("synced_at")), "running_sha":_safe_identity(data.get("running_sha"),40),
        "task_count":len(data.get("tasks")) if isinstance(data.get("tasks"),list) else None,
        "state":_safe_label(data.get("sync_state")), "stale":data.get("stale") is True},separators=(",",":"))]
    for name in API_DIAGNOSTIC_MODULES:
        status = modules.get(name)
        if not isinstance(status, dict):
            lines.append(name + " " + json.dumps({"state":"unknown","stale":True},separators=(",",":")))
            continue
        fields = {"state":_safe_label(status.get("state")), "stale":status.get("stale") is True,
                  "last_attempt_at":_safe_label(status.get("last_attempt_at")),
                  "last_success_at":_safe_label(status.get("last_success_at")),
                  "last_failure_at":_safe_label(status.get("last_failure_at")),
                  "consecutive_failures":status.get("consecutive_failures") if type(status.get("consecutive_failures")) is int else None,
                  "next_retry_at":_safe_label(status.get("next_retry_at")),
                  "sanitized_error":_safe_label(status.get("sanitized_error"))}
        lines.append(name + " " + json.dumps(fields,separators=(",",":")))
    return {"name":"api-query-snapshot (allowlisted module status)",
            "modified_at":stamp(info.st_mtime),"lines":lines,"omitted":0}


def _worker_diagnostic():
    try:
        data, info = _bounded_json(ROOT / "logs" / "task-sync-status.json")
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    fields = {key:_safe_label(data.get(key)) for key in
              ("state", "phase", "updated_at", "started_at", "finished_at", "last_success_at", "reason")}
    for key in ("requests", "elapsed_seconds"):
        value = data.get(key)
        fields[key] = value if type(value) in (int,float) and math.isfinite(value) and value >= 0 else None
    return {"name":"task-sync-status (allowlisted worker state)",
            "modified_at":stamp(info.st_mtime),
            "lines":["worker " + json.dumps(fields,separators=(",",":"))],"omitted":0}


def _api_performance_diagnostic():
    path = ROOT / "logs" / "api-performance.log"
    try:
        stream, info = safe_file(path)
        with stream:
            offset = max(0, info.st_size - MAX_API_DIAGNOSTIC_BYTES)
            stream.seek(offset)
            raw = stream.read(MAX_API_DIAGNOSTIC_BYTES).decode("utf-8", "replace")
    except (OSError, ValueError):
        return None
    samples = defaultdict(lambda: deque(maxlen=1000))
    for line in raw.splitlines()[1 if offset else 0:]:
        try:
            row = json.loads(line)
        except (ValueError, TypeError):
            continue
        route = row.get("route") if isinstance(row, dict) else None
        if route not in API_DIAGNOSTIC_ROUTES:
            continue
        def number(name):
            value = row.get(name)
            return float(value) if type(value) in (int,float) and math.isfinite(value) and value >= 0 else 0.0
        samples[route].append({"total_ms":number("total_ms"),"status":row.get("status") if type(row.get("status")) is int else 0,
            "forge_requests":int(number("forge_requests")),"forge_ms":number("forge_ms"),
            "git_subprocesses":int(number("git_subprocesses")),"git_ms":number("git_ms"),
            "auth_ms":number("auth_ms"),"db_ms":number("db_ms"),"file_ms":number("file_ms"),
            "aggregation_ms":number("aggregation_ms"),"lock_wait_ms":number("lock_wait_ms"),
            "cache_hits":int(number("cache_hits"))})
    lines=[]
    for route, rows in sorted(samples.items()):
        times=sorted(row["total_ms"] for row in rows)
        pct=lambda q: round(times[min(len(times)-1,int((len(times)-1)*q))],3) if times else 0
        lines.append(json.dumps({"route":route,"sampled":True,"samples":len(rows),"errors":sum(row["status"]>=400 for row in rows),
            "p50_ms":pct(.5),"p95_ms":pct(.95),"p99_ms":pct(.99),
            "forge_requests":sum(row["forge_requests"] for row in rows),"forge_ms":round(sum(row["forge_ms"] for row in rows),3),
            "git_subprocesses":sum(row["git_subprocesses"] for row in rows),"git_ms":round(sum(row["git_ms"] for row in rows),3),
            "auth_ms":round(sum(row["auth_ms"] for row in rows),3),"db_ms":round(sum(row["db_ms"] for row in rows),3),
            "file_ms":round(sum(row["file_ms"] for row in rows),3),"aggregation_ms":round(sum(row["aggregation_ms"] for row in rows),3),
            "lock_wait_ms":round(sum(row["lock_wait_ms"] for row in rows),3),"cache_hits":sum(row["cache_hits"] for row in rows)},separators=(",",":")))
    return {"name":"api-performance.log (sampled allowlist summary)","modified_at":stamp(info.st_mtime),
            "lines":lines[-80:],"omitted":0}


def api_query_diagnostic_sources():
    """Expose only fixed API module/worker/timing fields in the existing web log view."""
    sources = [source for source in (_api_snapshot_diagnostic(),_worker_diagnostic(),_api_performance_diagnostic())
               if source is not None]
    return sources


def action_for(service_id, row):
    configured = SERVICES[service_id][3]
    if not configured:
        return None, "共享或系统级服务，仅诊断；未配置受权控制"
    target = row.get("target") or ""
    if row.get("state") == "running" and configured == "run":
        return None, "正在执行，不重复启动"
    if service_id == "updater" and target and operations.updater_target() == "local-signal":
        return "run", None
    if target.startswith(f"gui/{os.getuid()}/"):
        return configured, None
    return None, "当前服务未加载到同用户域，或没有系统级控制授权"


# These phrases are emitted by the existing trusted MacCI runner, not guesses
# based on exit code 1. Log timestamps are file update timestamps only.
RECEIPT_HINTS = {
    "MacCI report delivery pending; will retry": "测试回执发送未完成；发送器会重试",
    "MacCI report unavailable; local test log retained": "生成或保存测试回执失败；本机测试日志仍保留",
    "Deployment status delivery pending; will retry": "部署状态回执未发送成功；将重试",
    "Deployment failure issue delivery pending; will retry": "部署失败任务未同步；将重试",
    "Administrator-pinned Preview evidence target is unavailable; will retry": "可信 Preview 证据目标不可用；请核对宿主配置",
    "Deployment journal delivery unavailable; will retry": "部署证据日志不可读或校验失败；将重试",
    "Receipt delivery deferred; retry next tick": "回执通道异常，原程序未记录具体异常类型；将重试",
    "Another receipt sender is active; retry next tick": "已有另一个回执发送进程持锁；本轮延后",
    "Receipt delivery lock unavailable; retry next tick": "回执发送锁不可用；将重试",
}


def receipt_diagnostic():
    detail = logs("receipts")
    events = []
    for source in detail["sources"]:
        for line in source["lines"]:
            for marker, hint in RECEIPT_HINTS.items():
                if marker in line:
                    events.append((source["modified_at"], hint))
    if events:
        at, hint = max(enumerate(events), key=lambda x: (x[1][0], x[0]))[1]
        return hint + "（最近可识别日志；不保证为本轮退出原因）"
    return "退出码 1：回执未完全发送或发送锁未取得；尚无可识别日志，请查看日志详情"


def inventory_row(service_id):
    name, labels, default_interval, _, _ = SERVICES[service_id]
    row = probe(labels) if enabled() else {"state": "unsupported", "label": labels[0], "target": None}
    action, reason = action_for(service_id, row) if enabled() else (None, "仅在 macOS 基座验收宿主启用")
    last = None
    for path in log_paths(service_id) if enabled() else []:
        try:
            stream, info = safe_file(path)
            stream.close()
            last = max(last or 0, info.st_mtime)
        except (OSError, ValueError):
            continue
    failure = ("最近退出码 " + str(row["last_exit_code"])) if row["state"] == "last_exit_failed" else None
    if service_id == "receipts" and row["state"] == "last_exit_failed":
        failure = receipt_diagnostic()
    if service_id == "preview" and row["state"] == "not_visible":
        reason = "独立合并服务未加载；Gitea Actions 测试通过后直接触发合并，实际结果以 PR 回执为准"
    # Expose interval and log update time, not a fabricated last/next run timestamp.
    return {"service_id": service_id, "name": name, "duty": DUTY[service_id], "label": row["label"], "state": row["state"],
            "pid": row.get("pid"), "last_exit_code": row.get("last_exit_code"), "runs": row.get("runs"),
            "interval_seconds": row.get("interval_seconds") or (None if service_id == "preview" and row["state"] == "not_visible" else default_interval),
            "last_log_at": stamp(last) if last is not None else None,
            "action": action, "action_reason": reason,
            "failure_reason": failure}


def inventory():
    with ThreadPoolExecutor(max_workers=5) as pool:
        rows = list(pool.map(inventory_row, SERVICES))
    return {"services": rows, "observed_at": stamp(datetime.now(timezone.utc).timestamp()), "enabled": enabled()}


def trigger(service_id, action):
    """Validate again at execution; never bootstrap, enable or escalate jobs."""
    if not enabled() or service_id not in SERVICES:
        raise ValueError("服务控制不可用")
    row = probe(SERVICES[service_id][1])
    allowed, reason = action_for(service_id, row)
    if allowed != action or allowed is None:
        raise ValueError(reason or "操作不受支持")
    if service_id == "updater" and operations.updater_target() == "local-signal":
        operations.request_update("local-signal")
        return
    target = row["target"]
    if not target.startswith(f"gui/{os.getuid()}/"):
        raise ValueError("没有同用户服务控制权限")
    result = run_launchctl("kickstart", *(("-k",) if action == "restart" else ()), target)
    if result.returncode:
        raise ValueError("launchd 拒绝操作，退出码 " + str(result.returncode))
