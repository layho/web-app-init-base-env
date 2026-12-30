import os
import platform
import threading
import time

import pytest

from app import host_resources as hr


VM = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages active:                               10.
Pages wired down:                           5.
Pages occupied by compressor:               3.
"""

NET = """Name Mtu Network Address Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll
en0 1500 <Link#6> aa:bb 0 0 0 0 0 0 0
en1 1500 <Link#15> 86:34:67:80:6f:66 10 0 1000 8 0 400 0
en1 1500 192.168.0 192.168.0.141 10 0 1000 8 0 400 0
lo0 16384 <Link#1> 1 0 999 1 0 999 0
bridge0 1500 <Link#12> - 1 0 50 1 0 50 0
"""


def test_parse_vm_stat_and_memory_cap():
    pages = hr.parse_vm_stat(VM)
    assert pages == {"page_size": 16384, "active": 10, "wired": 5, "compressor": 3}
    used, percent, error = hr.memory_usage(16384 * 18, pages)
    assert error is None and used == 16384 * 18 and percent == 100.0
    used, percent, error = hr.memory_usage(100, pages)
    assert used is None and percent is None and "超过物理内存" in error


def test_parse_netstat_counts_link_rows_once():
    parsed = hr.parse_netstat(NET)
    assert parsed == {"rx": 1000, "tx": 400, "interfaces": ["en0", "en1"]}
    with pytest.raises(hr.HostSampleError, match="未找到物理网卡"):
        hr.parse_netstat("lo0 16384 <Link#1> - 1 0 9 1 0 9 0\n")


def test_cpu_and_network_deltas():
    assert hr.cpu_percent(None, (1, 1, 1, 0))[1] == "使用率需等待下一次 5 秒采样"
    percent, error = hr.cpu_percent((0, 0, 100, 0), (10, 10, 170, 0))
    assert error is None and percent == pytest.approx(22.2, abs=0.05)
    assert "回绕" in hr.cpu_percent((100, 0, 0, 0), (10, 0, 0, 0))[1]
    assert hr.network_rate(None, 10, 10, 5)[2] == "速率需等待下一次 5 秒采样"
    assert "过短" in hr.network_rate({"net_rx": 0, "net_tx": 0, "mono": 5}, 100, 50, 5.2)[2]
    rx, tx, error = hr.network_rate({"net_rx": 1000, "net_tx": 400, "mono": 1}, 3000, 1400, 3)
    assert error is None and rx == 1000 and tx == 500
    assert "回绕" in hr.network_rate({"net_rx": 50, "net_tx": 10, "mono": 1}, 10, 10, 3)[2]


def test_uptime_rejects_a_future_boot():
    assert hr.parse_boot_seconds("{ sec = 1794896203, usec = 1 }") == 1794896203
    seconds, error = hr.uptime_seconds(50, 80)
    assert seconds == 30 and error is None
    assert hr.uptime_seconds(100, 90)[1] == "启动时间晚于当前时间"


def test_linux_refusal_does_not_call_host_commands(monkeypatch):
    monkeypatch.setattr(hr.platform, "system", lambda: "Linux")
    monkeypatch.setattr(hr, "in_container", lambda: False)

    def fail(*_args, **_kwargs):
        raise AssertionError("host command")

    monkeypatch.setattr(hr.subprocess, "run", fail)
    monkeypatch.setattr(hr.shutil, "disk_usage", fail)
    monkeypatch.setattr(hr.os, "getloadavg", fail)
    monkeypatch.setattr(hr, "read_cpu_ticks", fail)
    public, private = hr.collect({"cpu_ticks": (1, 1, 1, 0)})
    assert "macOS" in public["blocked"]
    assert public["cpu"]["error"] == public["blocked"]
    assert public["observed_at"] is None
    assert "cpu_ticks" not in public
    assert private["cpu_ticks"] == (1, 1, 1, 0)


def test_dockerenv_on_darwin_refuses(monkeypatch):
    monkeypatch.setattr(hr.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(hr, "in_container", lambda: True)

    def fail(*_args, **_kwargs):
        raise AssertionError("host command")

    monkeypatch.setattr(hr.subprocess, "run", fail)
    monkeypatch.setattr(hr, "read_cpu_ticks", fail)
    public, _private = hr.collect(None)
    assert "容器" in public["blocked"]
    assert public["disk"]["error"] == public["blocked"]


def test_one_field_failure_keeps_the_others(monkeypatch):
    monkeypatch.setattr(hr.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(hr, "in_container", lambda: False)
    monkeypatch.setattr(hr, "read_cpu_ticks", lambda: (10, 0, 0, 0))
    monkeypatch.setattr(hr.os, "getloadavg", lambda: (1.5, 1.0, 0.5))
    def disk_usage(path):
        assert path == "/"
        return type("Usage", (), {"total": 1000, "used": 400, "free": 600})()

    monkeypatch.setattr(hr.shutil, "disk_usage", disk_usage)

    def run(argv):
        if argv[0] == "/usr/bin/curl":
            return "8.8.4.4\n"
        if argv[:3] == ["/usr/sbin/sysctl", "-n", "hw.memsize"]:
            return "1000\n4\n"
        if argv[-1] == "kern.boottime":
            return "{ sec = 10, usec = 0 }\n"
        if argv[0].endswith("vm_stat"):
            raise hr.HostSampleError("vm_stat 失败：无权限")
        if argv[0].endswith("netstat"):
            return NET
        raise AssertionError(argv)

    monkeypatch.setattr(hr, "_run", run)
    monkeypatch.setattr(hr, "read_local_ip", lambda: "192.168.0.141")
    monkeypatch.setattr(hr.time, "time", lambda: 70)
    public, private = hr.collect(None)
    assert public["disk"]["path"] == "/" and public["disk"]["percent"] == 40.0
    assert public["memory"]["error"] == "vm_stat 失败：无权限"
    assert public["cpu"]["error"] == "使用率需等待下一次 5 秒采样"
    assert public["cpu"]["cores"] == 4
    assert public["load"]["one"] == 1.5
    assert public["uptime"]["seconds"] == 60
    assert public["network"]["error"] == "速率需等待下一次 5 秒采样"
    assert public["local_ip"] == "192.168.0.141"
    assert public["public_ip"] == "8.8.4.4"
    assert private["cpu_ticks"] == (10, 0, 0, 0)
    assert private["net_rx"] == 1000
    assert "cpu_ticks" not in public


def test_current_serves_cache_and_does_not_collect_inside_the_call():
    started = threading.Event()
    release = threading.Event()

    def slow(_previous):
        started.set()
        release.wait(3)
        sample = hr.blank("不应出现")
        sample["blocked"] = None
        sample["observed_at"] = "2026-12-07T00:00:00Z"
        return sample, {"cpu_ticks": (1, 2, 3, 0)}

    sampler = hr.Sampler(interval=30, collect=slow)
    try:
        began = time.monotonic()
        first = sampler.current()
        assert time.monotonic() - began < 0.3
        assert first["observed_at"] is None
        assert first["cpu"]["error"] == "首次采样尚未完成"
        assert started.wait(1)
        release.set()
        cached = first
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            cached = sampler.current()
            if cached.get("observed_at"):
                break
            time.sleep(0.02)
        assert cached["observed_at"] == "2026-12-07T00:00:00Z"
        began = time.monotonic()
        again = sampler.current()
        assert time.monotonic() - began < 0.1
        assert again["observed_at"] == cached["observed_at"]
    finally:
        release.set()
        sampler.stop()


def test_collection_failure_replaces_the_cached_sample_and_the_next_sample_returns():
    calls = {"n": 0}
    entered = threading.Event()
    release = threading.Event()

    def sample(stamp, percent):
        row = hr.blank(None)
        row["blocked"] = None
        row["observed_at"] = stamp
        row["cpu"] = {"percent": percent, "cores": 4, "error": None}
        return row

    def collect(_previous):
        calls["n"] += 1
        entered.set()
        assert release.wait(2)
        release.clear()
        if calls["n"] == 1:
            return sample("2026-12-30T00:00:01Z", 10), {"n": 1}
        if calls["n"] == 2:
            raise RuntimeError("disconnected")
        return sample("2026-12-30T00:00:03Z", 20), {"n": 3}

    sampler = hr.Sampler(interval=0, collect=collect)
    try:
        sampler.start()
        assert entered.wait(1)
        entered.clear()
        release.set()
        assert entered.wait(1)
        assert sampler.current()["observed_at"] == "2026-12-30T00:00:01Z"
        assert sampler.current()["cpu"]["percent"] == 10
        entered.clear()
        release.set()
        assert entered.wait(1)
        failed = sampler.current()
        assert failed["observed_at"] not in (None, "2026-12-30T00:00:01Z")
        assert failed["blocked"] == "采样失败：disconnected"
        assert failed["cpu"]["percent"] is None
        entered.clear()
        release.set()
        assert entered.wait(1)
        restored = sampler.current()
        assert restored["observed_at"] == "2026-12-30T00:00:03Z"
        assert restored["cpu"]["percent"] == 20
        assert restored["blocked"] is None
    finally:
        release.set()
        sampler.stop()


def test_public_ip_cache_refreshes_and_clears_failed_results(monkeypatch):
    addresses = iter(["8.8.4.4", None, "2606:4700:4700::1111"])
    local_ip = "192.168.0.141"
    monkeypatch.setattr(hr, "read_local_ip", lambda: local_ip)
    monkeypatch.setattr(hr, "read_public_ip", lambda: next(addresses))
    now = 100
    monkeypatch.setattr(hr.time, "monotonic", lambda: now)
    public, previous = {}, {}
    for now, expected in ((100, "8.8.4.4"), (105, "8.8.4.4"), (160, None), (165, None)):
        private = {"mono": now}
        hr.sample_addresses(public, private, previous)
        assert public == {"local_ip": local_ip, "public_ip": expected}
        previous = private
    local_ip = "192.168.0.142"
    hr.sample_addresses(public, {"mono": 170}, previous)
    assert public == {"local_ip": local_ip, "public_ip": "2606:4700:4700::1111"}


@pytest.mark.parametrize("body", ["192.168.0.1", "224.0.0.1", "invalid"])
def test_public_ip_rejects_unusable_responses(monkeypatch, body):
    monkeypatch.setattr(hr, "_run", lambda _: body)
    assert hr.read_public_ip() is None


def test_live_collect_matches_this_host(monkeypatch):
    monkeypatch.setattr(hr, "read_public_ip", lambda: None)
    public, private = hr.collect(None)
    if public.get("blocked"):
        assert "容器" in public["blocked"] or "macOS" in public["blocked"]
        return
    assert public["disk"]["path"] == "/"
    assert public["disk"]["error"] is None
    assert 0 <= public["memory"]["percent"] <= 100
    assert public["uptime"]["seconds"] > 0
    assert public["load"]["one"] >= 0
    assert "下一次" in public["cpu"]["error"]
    second = public
    for _ in range(8):
        time.sleep(0.25)
        second, private = hr.collect(private)
        if second["cpu"]["error"] is None:
            break
    assert second["cpu"]["error"] is None
    assert 0 <= second["cpu"]["percent"] <= 100
    assert second["network"]["interfaces"]
    assert "cpu_ticks" not in second
    if platform.system() != "Darwin":
        pytest.fail("non-Darwin host returned a live sample")
    assert not os.path.exists("/.dockerenv")
