import base64
import json
from datetime import datetime, timedelta, timezone

from app import foundation_version as fv


def test_legacy_is_unregistered(tmp_path, monkeypatch):
    monkeypatch.setattr(fv, "ROOT", tmp_path)
    monkeypatch.delenv("APP_BASE_PREVIEW", raising=False)
    (tmp_path / ".app-init.json").write_text('{"repository":"example/app"}')
    result = fv.snapshot()
    assert result["status"] == "unregistered"
    assert result["current"] is None
    assert not result["auto_upgrade_enabled"]


def test_pinned_latest(monkeypatch):
    sha = "b" * 40
    calls = []
    def fake(url):
        calls.append(url)
        if url.endswith("/branches/main"):
            return {"commit": {"sha": sha}}
        return {"content": base64.b64encode(b'[{"version":"0.1.5"}]').decode()}
    monkeypatch.setattr(fv, "get_json", fake)
    assert fv.fetch_latest() == {"version": "0.1.5", "sha": sha}
    assert calls[-1].endswith("?ref=" + sha)


def test_registered_version_and_stale_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(fv, "ROOT", tmp_path)
    cache_path = tmp_path / "logs" / "foundation-version.json"
    monkeypatch.setattr(fv, "CACHE_PATH", cache_path)
    monkeypatch.delenv("APP_BASE_PREVIEW", raising=False)
    metadata = {"foundation": {"schema": 1, "repository": fv.REPOSITORY, "version": "0.1.3", "sha": "a" * 40}, "secret": "never expose"}
    (tmp_path / ".app-init.json").write_text(json.dumps(metadata))
    old = {"version": "0.1.5", "sha": "b" * 40}
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({"latest": old,
        "checked_at": (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat(),
        "stale": False, "source": "gitea_api"}))
    def offline():
        raise OSError("offline")
    monkeypatch.setattr(fv, "fetch_latest", offline)
    monkeypatch.setattr(fv, "fetch_latest_via_git", offline)
    result = fv.snapshot()
    assert result["current"] == {"version": "0.1.3", "sha": "a" * 40}
    assert result["latest"] == old and result["stale"]
    assert result["status"] == "unknown"
    assert "never expose" not in json.dumps(result)


def test_api_failure_uses_pinned_git_fallback(monkeypatch):
    from urllib.error import HTTPError
    from types import SimpleNamespace
    sha = "c" * 40
    monkeypatch.setattr(fv, "_cache", {"latest":None, "checked_at":None, "stale":True, "expires":0})
    monkeypatch.setattr(fv, "_cache_loaded", True)
    def limited():
        raise HTTPError("https://api.github.com", 403, "limited", None, None)
    monkeypatch.setattr(fv, "fetch_latest", limited)
    def git(args, **kwargs):
        assert args[-2:] == [fv.GIT_URL, "refs/heads/main"]
        assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
        return SimpleNamespace(stdout=sha + "\trefs/heads/main\n")
    monkeypatch.setattr(fv.subprocess, "run", git)
    def raw(url):
        assert url == f"{fv.RAW}/{sha}/app/release_notes.json"
        return [{"version": "0.1.12"}]
    monkeypatch.setattr(fv, "get_json", raw)
    result = fv.latest_status()
    assert result["latest"] == {"version":"0.1.12","sha":sha}
    assert result["source"] == "git_raw" and not result["stale"]
    assert result["error"] is None


def test_manual_refresh_bypasses_cache_but_throttles(monkeypatch):
    monkeypatch.setattr(fv, "_cache", {"latest":None, "checked_at":None, "stale":True, "expires":0})
    monkeypatch.setattr(fv, "_cache_loaded", True)
    clock = [100]
    monkeypatch.setattr(fv.time, "monotonic", lambda: clock[0])
    calls = []
    def fetch():
        calls.append(1)
        return {"version":"0.1.12","sha":"d"*40}
    monkeypatch.setattr(fv, "fetch_latest", fetch)
    fv.latest_status()
    clock[0] += 11
    fv.latest_status()
    assert len(calls) == 1
    fv.latest_status(force=True)
    fv.latest_status(force=True)
    assert len(calls) == 2


def test_git_fallback_rejects_preview(monkeypatch):
    from types import SimpleNamespace
    import pytest
    monkeypatch.setattr(fv.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="a"*40 + "\trefs/heads/preview\n"))
    with pytest.raises(ValueError):
        fv.fetch_latest_via_git()


def test_foundation_v018_release_or_downstream_provenance():
    import json
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    meta_path = root / ".app-init.json"
    if meta_path.is_file():
        metadata = json.loads(meta_path.read_text())
        foundation = metadata["foundation"]
        assert foundation["repository"] == "layho/web-app-init-base-env"
        assert foundation["schema"] == 1
        assert len(foundation["sha"]) == 40
        assert foundation["version"]
        return

    notes = json.loads((root / "app/release_notes.json").read_text())
    releases = [entry for entry in notes if entry["version"] == "0.1.18"]
    assert len(releases) == 1
    entry = releases[0]
    assert entry["acceptance_required"] is True
    assert entry["acceptance_status"] == "pending"
    assert "Projects/app-init" in json.dumps(entry, ensure_ascii=False)
    assert "调度器" in json.dumps(entry, ensure_ascii=False)
    assert len(entry["validation_steps"]) >= 2


def test_forge_gitea_reads_through_shared_client(monkeypatch):
    from app import release_acceptance
    monkeypatch.setattr(release_acceptance, "forge_provider", lambda: "gitea")
    calls = []
    def fake(path, data=None, *, consumer="delivery"):
        calls.append(path)
        if path.endswith("/branches/main"):
            return {"commit": {"id": "e" * 40}}
        return {"content": base64.b64encode(b'[{"version":"0.8.0"}]').decode()}
    monkeypatch.setattr(release_acceptance, "github", fake)
    assert fv.fetch_latest() == {"version": "0.8.0", "sha": "e" * 40}
    assert calls[0].startswith("/repos/layho/web-app-init-base-env/branches/main")
