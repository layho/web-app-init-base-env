"""The active record transfer reconciles unknown, duplicate and drifted writes."""

import json
from types import SimpleNamespace

import pytest

from app.forge_provider import ForgeError
from scripts import forge_active_import as tool


class Fixture:
    def __init__(self, *, written):
        self.written = written
        self.rows = []
        self.calls = 0

    def repository(self):
        return None

    def archive_page(self, resource, page, *, subject=None):
        assert resource == "issues" and page == 1
        return self.rows, False

    def create_issue_once(self, title, body):
        self.calls += 1
        if self.written:
            self.rows.append({"number": 21, "title": title, "body": body, "id": 21, "state": "open",
                              "pull_request": None})
            return SimpleNamespace(identity=("local", "fixture/target", "issue", 21))
        raise ForgeError("transport", outcome="unknown")


def plan():
    return {"source": "fixture/source", "target": "fixture/target", "items": [
        {"kind": "issue", "number": 10, "title": "Active", "body": "Source task"},
    ]}


def test_pending_write_never_replays_when_marker_is_missing(tmp_path):
    provider = Fixture(written=False)
    pending, output = tmp_path / "pending", tmp_path / "mapping"
    with pytest.raises(ForgeError, match="transport"):
        tool.execute(plan(), provider, output, "a"*64, pending)
    assert pending.exists() and not output.exists()
    with pytest.raises(tool.MigrationError, match="result is unknown"):
        tool.execute(plan(), provider, output, "a"*64, pending)
    assert provider.calls == 1

    provider.rows.append({"number": 21, "id": 21, "state": "open", "title": "Active",
                          "body": "Source task\n\n<!-- c4-import: github/fixture/source/issue/10 -->"})
    result = tool.execute(plan(), provider, output, "a"*64, pending)
    assert not pending.exists()
    assert result["issues"] == 1 and provider.calls == 1
    assert json.loads(output.read_text())["issues"] == {"10": 21}


def test_readback_is_idempotent_and_untrusted_marker_is_rejected(tmp_path):
    provider = Fixture(written=True)
    pending = tmp_path / "pending"
    result = tool.execute(plan(), provider, tmp_path / "first", "b"*64, pending)
    assert tool.execute(plan(), provider, tmp_path / "second", "b"*64, pending) == result
    assert provider.calls == 1
    provider.rows[0]["title"] = "Changed independently"
    with pytest.raises(tool.MigrationError, match="does not match"):
        tool.execute(plan(), provider, tmp_path / "third", "b"*64, pending)
    assert provider.calls == 1
