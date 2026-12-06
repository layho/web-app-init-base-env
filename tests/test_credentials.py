"""W09-B1 credential vault tests: CAS generations, consumers, rollback, revocation."""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "app-init"))
import credentials as c

TOKEN = "github_pat_" + "A" * 82  # matches the fine-grained PAT format


@pytest.fixture(autouse=True)
def test_vault(monkeypatch, tmp_path):
    monkeypatch.setenv("CREDENTIAL_TEST", "1")
    monkeypatch.setattr(c, "SLOT_ROOT", tmp_path / "vault")
    c.initialize({})
    yield tmp_path
    monkeypatch.undo()


def test_initialize_and_status_projection(test_vault):
    for slot in c.EXTERNAL_SLOTS:
        assert c.status(slot)[slot]["generation"] == 0
        assert c.status(slot)[slot]["verified"] == "unknown"
    assert set(c.status()) == set(c.EXTERNAL_SLOTS)
    assert "value" not in str(c.status())


def test_store_first_generation_and_unchanged_digest(test_vault):
    result = c.store("web_pat", TOKEN, None, "trusted-entry")
    assert result["status"] == "stored" and result["generation"] == 1
    assert c.status("web_pat")["web_pat"]["generation"] == 1
    same = c.store("web_pat", TOKEN, 1, "trusted-entry")
    assert same["status"] == "unchanged"
    with pytest.raises(c.CredentialError, match="generation mismatch"):
        c.store("web_pat", TOKEN, 0, "trusted-entry")
    with pytest.raises(c.CredentialError, match="format"):
        c.store("forge_pat", "not-a-token", None, "trusted-entry")


def test_store_deploys_consumers_and_rolls_back_on_failure(test_vault, monkeypatch):
    first = test_vault / "consumer1.token"
    broken = test_vault / "consumer2.token"
    entry = c.read_registry()
    entry["slots"]["macci_pat"]["consumers"] = [
        {"path": str(first), "owner_uid": os.getuid(), "kind": "token_file", "activate": "atomic_replace"},
        {"path": str(broken), "owner_uid": os.getuid(), "kind": "token_file", "activate": "atomic_replace"},
    ]
    c.write_registry(entry)
    # Make the second consumer path un-deployable: it is a directory.
    broken.mkdir()
    with pytest.raises(c.CredentialError, match="activation failed"):
        c.store("macci_pat", TOKEN, None, "trusted-entry")
    assert not first.exists()  # first store failure removes partial deployments
    assert c.status("macci_pat")["macci_pat"]["generation"] == 0


def test_store_second_generation_keeps_previous_and_replaces_consumer(test_vault):
    consumer = test_vault / "web.token"
    entry = c.read_registry()
    entry["slots"]["web_pat"]["consumers"] = [
        {"path": str(consumer), "owner_uid": os.getuid(), "kind": "token_file", "activate": "atomic_replace"}]
    c.write_registry(entry)
    assert c.store("web_pat", TOKEN, None, "trusted-entry")["status"] == "stored"
    assert consumer.read_text() == TOKEN
    second = "github_pat_" + "B" * 82
    assert c.store("web_pat", second, 1, "trusted-entry")["generation"] == 2
    assert consumer.read_text() == second
    assert c.status("web_pat")["web_pat"]["generation"] == 2


def test_disable_removes_consumers_and_blocks_store(test_vault):
    consumer = test_vault / "forge.token"
    entry = c.read_registry()
    entry["slots"]["forge_pat"]["consumers"] = [
        {"path": str(consumer), "owner_uid": os.getuid(), "kind": "token_file", "activate": "atomic_replace"}]
    c.write_registry(entry)
    c.store("forge_pat", TOKEN, None, "trusted-entry")
    assert consumer.exists()
    result = c.disable("forge_pat", "operator revocation")
    assert result["status"] == "disabled" and not consumer.exists()
    assert c.status("forge_pat")["forge_pat"]["disabled"] is True
    with pytest.raises(c.CredentialError, match="disabled"):
        c.store("forge_pat", "github_pat_" + "C" * 82, None, "trusted-entry")
    assert c.disable("forge_pat", "again")["status"] == "already_disabled"


def test_tampered_registry_is_rejected(test_vault):
    path = c.registry_path()
    data = path.read_text().replace('"generation": 0', '"generation": "zero"')
    path.write_text(data)
    with pytest.raises(c.CredentialError, match="invalid credential"):
        c.read_registry()


def test_verify_without_stored_credential_refuses(test_vault):
    with pytest.raises(c.CredentialError, match="no stored credential"):
        c.verify("web_pat", [])


def test_notification_slots_are_not_probed_against_github(test_vault):
    c.store("notify_wecom", "wecom-key-value-123", 0, "test")
    import json
    calls = []
    class Recorder:
        def open(self, request, timeout):
            calls.append(request.full_url)
            raise AssertionError("network probe must not run for notification slots")
    import urllib.request
    original = urllib.request.build_opener
    urllib.request.build_opener = lambda *a, **k: Recorder()
    try:
        result = c.verify("notify_wecom", [])
    finally:
        urllib.request.build_opener = original
    assert result["verified"] == "stored"
    assert calls == []


<<<<<<< HEAD
def test_gitea_provider_accepts_a_40_hex_token(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    c.store("web_pat", "a" * 40, 0, "test")
    status = c.status("web_pat")["web_pat"]
    assert status["generation"] == 1
    with pytest.raises(c.CredentialError):
        c.store("forge_pat", "ghp_not_a_gitea_token", 0, "test")


def test_gitea_verify_probes_the_configured_forge(monkeypatch, test_vault):
    import json as json_module
    import urllib.request
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    c.store("macci_pat", "b" * 40, 0, "test")
    seen = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, limit):
            return json_module.dumps({"login": "layho"}).encode()

    class FakeOpener:
        def open(self, request, timeout):
            seen["url"] = request.full_url
            seen["auth"] = request.headers.get("Authorization")
            return FakeResponse()

    original = c.build_opener
    c.build_opener = lambda *a, **k: FakeOpener()
    try:
        result = c.verify("macci_pat", [])
    finally:
        c.build_opener = original
    assert result["verified"] == "authenticated"
    assert seen["url"] == "http://127.0.0.1:3000/api/v1/user"
    assert seen["auth"] == "token " + "b" * 40
=======
def test_public_status_is_redacted_and_web_readable(test_vault, tmp_path):
    c.store("web_pat", TOKEN, 0, "admin")
    projection = c.public_status()
    slot = next(item for item in projection["slots"] if item["slot"] == "web_pat")
    assert slot["generation"] == 1 and slot["configured"] is True
    assert "digest" not in json.dumps(projection)
    assert TOKEN not in json.dumps(projection)
    target = tmp_path / "status.json"
    c.write_public_status(target)
    assert oct(target.stat().st_mode & 0o777) == "0o644"
    assert "digest" not in target.read_text()
>>>>>>> 1404ae1 ([V0.8.0][W09/W08][A1] trusted credential metadata reaches the settings page redacted)
