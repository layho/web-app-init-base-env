"""Check the migration inventory against the real isolated Agent IPC and journals."""

from contextlib import closing
import json
import sqlite3

import pytest

from deploy.agent_service.client import request as ipc
from deploy.macci import runner
from deploy.macci.preview_journal import PreviewJournal
from scripts import forge_runtime_audit as tool
from tests.test_agent_service import service  # noqa: F401


def make_snapshot(source, target):
    target.touch(mode=0o600)
    with (closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as old,
          closing(sqlite3.connect(target)) as new):
        old.backup(new)
        new.execute("PRAGMA journal_mode=DELETE")
    return target


def test_audit_real_agent_lease_and_undelivered_candidates(service, tmp_path, monkeypatch, capsys):
    call, provision, _, _, socket, _ = service
    repository = "fixture/gitea"
    app = provision("fixture", "preview", repository)
    provision("fixture", "main", repository)
    call("source", project="fixture", source="issues", kind="github", location=repository,
         scope="ready", environment="preview")
    call("execution/automatic", project="fixture", environment="preview", enabled=True)
    call("execution/handoff", project="fixture", environment="preview", expected=None, owner="source")
    event = call("events", token=app, source="issues", external_id="1", event_id="opened", payload={})
    call("resources", account="shared", concurrency=1)
    call("resources", agent="codex", vendor="codex", account="shared", model=None, effort=None, enabled=True)
    worker = call("execution/credential", agent="codex", enabled=True)["token"]
    call("execution/grant", project="fixture", environment="preview", agent="codex", enabled=True)
    job = ipc(socket, "/v1/execution/claim", token=worker, data={})["assignment"]
    exact = dict(pr=12, head="1"*40, base="2"*40, merge="3"*40, tree="4"*40)
    binding = dict(**exact, repository=repository, project="fixture", environment="preview", task=event["task"])
    call("macci/candidate", **binding)
    receipt = call("macci/credential", project="fixture", environment="preview", enabled=True)["token"]
    report = dict(**binding, run_id="a"*32, state="success", phase="passed",
                  started_at=1, finished_at=2, failures=[])
    call("macci/results", token=receipt, **report)
    agent_db = make_snapshot(socket.parent / "state/state.sqlite3", tmp_path / "agent.sqlite3")

    monkeypatch.setattr(runner, "ROOT", tmp_path)
    with runner.ManagedReceipts().database() as db:
        db.execute("INSERT INTO terminal(repository,pr,head,base,merge,tree,run_id,local,direct)"
                   " VALUES(?,?,?,?,?,?,?,?,1)", (repository, *exact.values(), "a"*32, "{}"))
        db.execute("INSERT INTO terminal(repository,pr,head,base,merge,tree,run_id,local)"
                   " VALUES(?,?,?,?,?,?,?,?)", ("other/repo", *exact.values(), "b"*32, "{}"))
    journal_dir = tmp_path / "preview"
    journal_dir.mkdir(mode=0o700)
    journal = PreviewJournal(journal_dir / "journal.sqlite3")
    journal.prepare(exact["pr"], exact["head"], exact["base"], exact["merge"])
    outbox = tmp_path / "report-outbox"
    outbox.mkdir(mode=0o700)
    file = outbox / "result.json"
    file.touch(mode=0o600)
    file.write_text(json.dumps(dict(**exact, repository=repository, schema=1,
                                   terminal_pending=True, failures=["private log fragment"])))
    argv = [str(agent_db), str(tmp_path / "agent-service-receipts.sqlite3"),
            str(outbox), str(journal.path), repository, "fixture", "preview"]
    before = [p.read_bytes() for p in (agent_db, tmp_path / "agent-service-receipts.sqlite3", journal.path, file)]
    assert tool.main(argv) == 1
    output = capsys.readouterr().out
    state = json.loads(output)["pending"]
    assert state["executions"][0]["id"] == job["id"]
    assert state["executions"][0]["state"] == "leased"
    assert state["unacknowledged_results"] == 1
    assert state["direct_receipts"] == [dict(**exact, agent_pending=False, forge_pending=True)]
    assert state["macci_files"] == [exact]
    assert state["unresolved_preview_pushes"] == [dict(exact, tree=None)]
    assert "other/repo" not in output and "private log fragment" not in output and job["lease"] not in output
    assert before == [p.read_bytes() for p in (agent_db, tmp_path / "agent-service-receipts.sqlite3", journal.path, file)]
    assert tool.main([*argv[:-1], "main"]) == 1
    main = json.loads(capsys.readouterr().out)["pending"]
    assert main["executions"] == [] and main["unacknowledged_results"] == 0
    # Pending repository-level receipts are retained even when auditing Main.
    assert main["direct_receipts"] == state["direct_receipts"]


def test_unsafe_snapshot_is_not_mistaken_for_empty_inventory(tmp_path):
    database = tmp_path / "state.sqlite3"
    database.touch(mode=0o600)
    database.with_name(database.name + "-wal").touch(mode=0o600)
    with pytest.raises(ValueError, match="sidecar"):
        with tool.snapshot(database):
            pytest.fail("read incomplete SQLite snapshot")
