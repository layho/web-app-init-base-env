"""Read-only Mac mini resource cache for the preview web process.

The sampler runs on the host launchd process. It refuses Linux and container
markers so a CI job cannot publish cgroup numbers as the Mac mini. The signed
host.health heartbeat still leaves cpu_percent empty; this is a separate read.
"""
import ctypes
import ipaddress
import os
import platform
import re
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

INTERVAL_SECONDS = 5
PUBLIC_IP_INTERVAL_SECONDS = 60
# This Mac has no kern.cp_time OID. HOST_CPU_LOAD_INFO is the Darwin source.
_HOST_CPU_LOAD_INFO = 3
_CPU_STATES = 4
_EN = re.compile(r"^en\d+$")
_LIB = None


class HostSampleError(Exception):
    pass


def blank(reason):
    field = {"error": reason}
    return {
        "schema": 1,
        "source": "darwin-host",
        "observed_at": None,
        "interval_seconds": INTERVAL_SECONDS,
        "blocked": reason,
        "cpu": {"percent": None, "cores": None, **field},
        "memory": {"total_bytes": None, "used_bytes": None, "percent": None, **field},
        "disk": {"path": "/", "total_bytes": None, "used_bytes": None, "free_bytes": None, "percent": None, **field},
        "load": {"one": None, "five": None, "fifteen": None, **field},
        "uptime": {"seconds": None, **field},
        "network": {"rx_bytes_per_sec": None, "tx_bytes_per_sec": None, "interfaces": [], **field},
        "local_ip": None,
        "public_ip": None,
    }


def in_container():
    if os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="replace")
    except OSError:
        cgroup = ""
    if any(token in cgroup for token in ("docker", "kubepods", "containerd", "libpod")):
        return True
    return bool(os.getenv("container"))


def refusal_reason():
    if in_container():
        return "检测到容器环境，拒绝采用容器资源计数"
    if platform.system() != "Darwin":
        return "当前进程不在 macOS 宿主上，拒绝把其它系统的计数当作 Mac mini"
    return None


def _err(exc):
    text = str(exc).strip() or type(exc).__name__
    return text[:200]


def _run(argv):
    try:
        completed = subprocess.run(argv, check=False, capture_output=True, text=True, timeout=2)
    except subprocess.TimeoutExpired as exc:
        raise HostSampleError(f"{Path(argv[0]).name} 超时") from exc
    except OSError as exc:
        raise HostSampleError(f"无法执行 {Path(argv[0]).name}：{exc.strerror or exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "命令失败").strip().splitlines()
        tail = detail[0][:160] if detail else str(completed.returncode)
        raise HostSampleError(f"{Path(argv[0]).name} 失败：{tail}")
    return completed.stdout


def _libsystem():
    global _LIB
    if _LIB is None:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        lib.mach_host_self.restype = ctypes.c_uint
        lib.mach_host_self.argtypes = []
        lib.host_statistics.restype = ctypes.c_int
        lib.host_statistics.argtypes = [
            ctypes.c_uint, ctypes.c_int, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
        ]
        _LIB = lib
    return _LIB


def read_cpu_ticks():
    lib = _libsystem()
    ticks = (ctypes.c_uint * _CPU_STATES)()
    count = ctypes.c_uint(_CPU_STATES)
    kr = lib.host_statistics(lib.mach_host_self(), _HOST_CPU_LOAD_INFO, ticks, ctypes.byref(count))
    if kr != 0 or count.value != _CPU_STATES:
        raise HostSampleError(f"host_statistics 失败（{kr}）")
    return tuple(int(ticks[index]) for index in range(_CPU_STATES))


def cpu_percent(previous, ticks):
    """Idle is CPU_STATE index 2: user, system, idle, nice."""
    if not previous:
        return None, "使用率需等待下一次 5 秒采样"
    if len(previous) != _CPU_STATES or len(ticks) != _CPU_STATES:
        return None, "CPU 计数无效"
    deltas = [ticks[index] - previous[index] for index in range(_CPU_STATES)]
    if any(delta < 0 for delta in deltas):
        return None, "CPU 计数回绕，等待下一次采样"
    total = sum(deltas)
    if total <= 0:
        return None, "使用率需等待下一次 5 秒采样"
    return round(100.0 * (total - deltas[2]) / total, 1), None


def parse_vm_stat(text):
    page = re.search(r"page size of (\d+) bytes", text)
    if not page:
        raise HostSampleError("vm_stat 未给出页大小")

    def pages(label):
        match = re.search(rf"^{re.escape(label)}:\s+(\d+)\.?$", text, re.M)
        if not match:
            raise HostSampleError(f"vm_stat 缺少{label}")
        return int(match.group(1))

    return {
        "page_size": int(page.group(1)),
        "active": pages("Pages active"),
        "wired": pages("Pages wired down"),
        "compressor": pages("Pages occupied by compressor"),
    }


def memory_usage(total, pages):
    used = (pages["active"] + pages["wired"] + pages["compressor"]) * pages["page_size"]
    if total <= 0:
        return None, None, "物理内存无效"
    if used > total:
        return None, None, "内存使用量超过物理内存，拒绝采用该计数"
    return used, round(100.0 * used / total, 1), None


def parse_boot_seconds(text):
    match = re.search(r"sec\s*=\s*(\d+)", text)
    if match:
        return int(match.group(1))
    if text.strip().isdigit():
        return int(text.strip())
    raise HostSampleError("无法解析启动时间")


def uptime_seconds(boot_sec, now):
    if boot_sec > now:
        return None, "启动时间晚于当前时间"
    return int(now - boot_sec), None


def parse_netstat(text):
    """Sum en* link rows only. netstat -ibn puts <Link#N> in the Network column."""
    rx = tx = 0
    names = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 10 or not _EN.match(parts[0]) or not parts[2].startswith("<Link"):
            continue
        try:
            ibytes = int(parts[6])
            obytes = int(parts[9])
        except ValueError:
            raise HostSampleError("网卡计数不是整数") from None
        if ibytes < 0 or obytes < 0:
            raise HostSampleError("网卡计数为负")
        rx += ibytes
        tx += obytes
        if parts[0] not in names:
            names.append(parts[0])
    if not names:
        raise HostSampleError("未找到物理网卡")
    return {"rx": rx, "tx": tx, "interfaces": names}


def network_rate(previous, rx, tx, now_mono):
    if not previous or "net_rx" not in previous or "mono" not in previous:
        return None, None, "速率需等待下一次 5 秒采样"
    elapsed = now_mono - previous["mono"]
    if elapsed < 1:
        return None, None, "采样间隔过短，拒绝计算速率"
    if rx < previous["net_rx"] or tx < previous["net_tx"]:
        return None, None, "网卡计数回绕，等待下一次采样"
    return round((rx - previous["net_rx"]) / elapsed, 1), round((tx - previous["net_tx"]) / elapsed, 1), None


def _sysctl_pair():
    lines = _run(["/usr/sbin/sysctl", "-n", "hw.memsize", "hw.ncpu"]).split()
    if len(lines) != 2:
        raise HostSampleError("sysctl 未返回内存和核数")
    return int(lines[0]), int(lines[1])


def read_local_ip():
    # UDP connect selects a source address without sending a packet.
    for family, destination in ((socket.AF_INET, ("1.1.1.1", 443)),
                                (socket.AF_INET6, ("2606:4700:4700::1111", 443))):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as probe:
                probe.connect(destination)
                address = ipaddress.ip_address(probe.getsockname()[0])
        except (OSError, ValueError):
            continue
        if not (address.is_loopback or address.is_unspecified or address.is_link_local):
            return str(address)
    return None


def read_public_ip():
    try:
        output = _run(["/usr/bin/curl", "-q", "--noproxy", "*", "--fail", "--silent",
                       "--max-filesize", "64", "https://api64.ipify.org"])
        address = ipaddress.ip_address(output.strip())
    except (HostSampleError, ValueError):
        return None
    return str(address) if address.is_global and not address.is_multicast else None


def sample_addresses(public, private, previous):
    local_ip = read_local_ip()
    public_ip = previous.get("public_ip")
    checked_at = previous.get("public_ip_checked_at")
    if (checked_at is None or local_ip != previous.get("local_ip")
            or private["mono"] - checked_at >= PUBLIC_IP_INTERVAL_SECONDS):
        public_ip = read_public_ip()
        checked_at = time.monotonic()
    public.update(local_ip=local_ip, public_ip=public_ip)
    private.update(local_ip=local_ip, public_ip=public_ip, public_ip_checked_at=checked_at)


def collect(previous=None):
    previous = dict(previous or {})
    reason = refusal_reason()
    if reason:
        return blank(reason), previous
    public = blank(None)
    public["observed_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    public["blocked"] = None
    private = {
        "mono": time.monotonic(),
        "cpu_ticks": previous.get("cpu_ticks"),
        "net_rx": previous.get("net_rx"),
        "net_tx": previous.get("net_tx"),
    }
    memsize = None
    cores = None
    core_error = None
    try:
        memsize, cores = _sysctl_pair()
        if cores <= 0:
            cores = None
        if memsize <= 0:
            memsize = None
    except (HostSampleError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        core_error = _err(exc)
    try:
        ticks = read_cpu_ticks()
        percent, error = cpu_percent(previous.get("cpu_ticks"), ticks)
        public["cpu"] = {
            "percent": percent, "cores": cores,
            "error": error or (core_error if percent is None else None),
        }
        private["cpu_ticks"] = ticks
    except (HostSampleError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        public["cpu"] = {"percent": None, "cores": cores, "error": _err(exc)}
    try:
        if memsize is None:
            raise HostSampleError(core_error or "物理内存无效")
        pages = parse_vm_stat(_run(["/usr/bin/vm_stat"]))
        used, percent, error = memory_usage(memsize, pages)
        public["memory"] = {"total_bytes": memsize, "used_bytes": used, "percent": percent, "error": error}
    except (HostSampleError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        public["memory"] = {"total_bytes": None, "used_bytes": None, "percent": None, "error": _err(exc)}
    try:
        usage = shutil.disk_usage("/")
        if usage.total <= 0 or usage.used < 0 or usage.free < 0 or usage.used > usage.total:
            raise HostSampleError("磁盘用量无效")
        public["disk"] = {
            "path": "/", "total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free,
            "percent": round(100.0 * usage.used / usage.total, 1), "error": None,
        }
    except (HostSampleError, OSError, ValueError) as exc:
        public["disk"] = {
            "path": "/", "total_bytes": None, "used_bytes": None, "free_bytes": None,
            "percent": None, "error": _err(exc),
        }
    try:
        one, five, fifteen = os.getloadavg()
        if min(one, five, fifteen) < 0:
            raise HostSampleError("系统负载为负")
        public["load"] = {"one": one, "five": five, "fifteen": fifteen, "error": None}
    except (HostSampleError, OSError, ValueError) as exc:
        public["load"] = {"one": None, "five": None, "fifteen": None, "error": _err(exc)}
    try:
        boot = parse_boot_seconds(_run(["/usr/sbin/sysctl", "-n", "kern.boottime"]))
        seconds, error = uptime_seconds(boot, time.time())
        public["uptime"] = {"seconds": seconds, "error": error}
    except (HostSampleError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        public["uptime"] = {"seconds": None, "error": _err(exc)}
    try:
        parsed = parse_netstat(_run(["/usr/sbin/netstat", "-ibn"]))
        rx_rate, tx_rate, error = network_rate(previous, parsed["rx"], parsed["tx"], private["mono"])
        public["network"] = {
            "rx_bytes_per_sec": rx_rate, "tx_bytes_per_sec": tx_rate,
            "interfaces": parsed["interfaces"], "error": error,
        }
        private["net_rx"] = parsed["rx"]
        private["net_tx"] = parsed["tx"]
    except (HostSampleError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        public["network"] = {
            "rx_bytes_per_sec": None, "tx_bytes_per_sec": None, "interfaces": [], "error": _err(exc),
        }
    sample_addresses(public, private, previous)
    return public, private


class Sampler:
    def __init__(self, interval=INTERVAL_SECONDS, collect=collect):
        self.interval = interval
        self._collect = collect
        self._lock = threading.Lock()
        self._snapshot = None
        self._private = None
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="host-resources", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=2)

    def current(self):
        """Return the last sample. Never collects inside the caller."""
        self.start()
        with self._lock:
            if self._snapshot is None:
                return blank("首次采样尚未完成")
            return self._snapshot

    def _loop(self):
        while not self._stop.is_set():
            started = time.monotonic()
            with self._lock:
                previous = self._private
            try:
                public, private = self._collect(previous)
                reason = None
            except Exception as exc:
                public = None
                private = previous
                reason = f"采样失败：{_err(exc)}"
            with self._lock:
                # A failed read must not keep the previous success looking current.
                if public is None:
                    failed = blank(reason)
                    failed["observed_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                    self._snapshot = failed
                else:
                    self._snapshot = public
                if isinstance(private, dict):
                    self._private = private
            remaining = self.interval - (time.monotonic() - started)
            if self._stop.wait(max(0.0, remaining)):
                return


sampler = Sampler()
