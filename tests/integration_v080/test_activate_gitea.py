"""Exercise the cutover transaction without stopping any real services."""

from contextlib import nullcontext
import json
import pytest

from scripts import activate_gitea as switch


@pytest.mark.parametrize("drift", [None, "missing", "extra", "duplicate", "label", "offline", "disabled", "paged"])
def test_repository_actions_roster_is_exact(drift):
    expected = [
        {"id": 4, "labels": [{"id": 0, "name": "v080-ci-container", "type": "custom"}]},
        {"id": 6, "labels": [{"id": 0, "name": "v080-ci-offline", "type": "custom"}]},
    ]
    entries = [dict(row, status="online", disabled=False) for row in reversed(expected)]
    if drift == "missing":
        entries.pop()
    elif drift == "extra":
        entries.append(dict(entries[0], id=7))
    elif drift == "duplicate":
        entries[0]["id"] = 4
    elif drift == "label":
        entries[0]["labels"] = [{"name": "host"}]
    elif drift == "offline":
        entries[0]["status"] = "offline"
    elif drift == "disabled":
        entries[0]["disabled"] = True
    response = {"runners": entries, "total_count": len(entries) + (drift == "paged")}
    runners = switch.approved_runners({"actions_runners": expected})
    if drift is None:
        switch.verify_runners(runners, response)
    else:
        with pytest.raises(switch.Refused):
            switch.verify_runners(runners, response)


class Host:
    def __init__(self, files, fail):
        self.files = files
        self.fail = fail
        self.jobs = set(switch.GUI + switch.SYSTEM)
        self.events = []

    def runtimes(self, _plan):
        self.events.append("runtime")

    def checkout(self, _sha):
        self.events.append("checkout")

    def web_health(self, _sha):
        assert switch.WEB_JOB in self.jobs
        self.events.append("health")
        if self.fail == "health" and self.files["preview_env"].read_bytes() == b"new":
            raise switch.Refused("health failure")

    def verify_origin(self, _plan, *, gitea):
        assert self.files["preview_env"].read_bytes() == (b"new" if gitea else b"old")
        if self.fail == "origin" and gitea:
            raise switch.Refused("origin failure")

    def validate_transfer(self, _plan):
        self.events.append("validated")

    def actions(self, _plan, enabled=None):
        self.events.append(("actions", enabled))

    def transfer(self, _plan, _directory):
        assert not self.jobs
        assert self.events[-1] == ("actions", False)
        self.events.append("transfer")

    def macci_idle(self):
        return nullcontext()

    def agent_idle(self, *, allow_pending):
        self.events.append(("agent idle", allow_pending))

    def stop(self, label):
        if self.fail == "drain" and label == switch.GUI[2]:
            raise switch.Refused("drain failure")
        self.jobs.discard(label)

    def start(self, label):
        if self.fail == "writer" and label == switch.GUI[2]:
            raise switch.Refused("writer bootstrap failure")
        self.jobs.add(label)

    def job(self, label):
        return 0 if label in self.jobs else None

    def replace(self, key, payload):
        self.files[key].write_bytes(payload)


@pytest.mark.parametrize("fail", [None, "drain", "origin", "health", "writer"])
def test_activation_restores_only_before_target_writers_can_run(tmp_path, monkeypatch, fail):
    files = {"preview_env": tmp_path / "env"}
    files["preview_env"].write_bytes(b"old")
    files["preview_env"].chmod(0o600)
    monkeypatch.setattr(switch, "FILES", files)
    checked = switch.checked_file
    monkeypatch.setattr(switch, "checked_file", lambda path, sha, **_: checked(path, sha))
    plan = {"preview_sha": "a"*40, "files": {"preview_env": {
        "before": switch.digest(b"old"), "after": switch.digest(b"new")}}}
    directory = tmp_path / "transaction"
    host = Host(files, fail)
    if fail:
        with pytest.raises(switch.Refused, match="failure"):
            switch.activate(host, plan, {"preview_env": b"new"}, directory)
    else:
        switch.activate(host, plan, {"preview_env": b"new"}, directory)
    record = json.loads((directory / "state.json").read_bytes())
    if fail == "drain":
        assert record["phase"] == "restored" and "transfer" not in host.events
        assert switch.GUI[0] in host.jobs and switch.WEB_JOB in host.jobs
        assert not any(event == ("actions", False) for event in host.events)
        assert files["preview_env"].read_bytes() == b"old"
        return
    assert host.events.index("validated") < host.events.index("transfer")
    if fail == "origin":
        assert record["phase"] == "restored" and files["preview_env"].read_bytes() == b"old"
        assert ("actions", True) not in host.events
    elif fail in {"health", "writer"}:
        assert record["phase"] == "target_writers_possible" and not host.jobs
        assert host.events[-3:] == [("actions", False), ("agent idle", True), ("agent idle", True)]
        assert files["preview_env"].read_bytes() == b"new"
    else:
        assert record["phase"] == "activated" and files["preview_env"].read_bytes() == b"new"
        assert not switch.HELD & host.jobs


def test_configuration_replacement_preserves_private_mode(tmp_path):
    import stat
    import subprocess
    import sys

    path = tmp_path / "private.env"
    path.write_bytes(b"old")
    path.chmod(0o600)
    subprocess.run((sys.executable, "-I", "-c", switch.REPLACE_CONFIG, str(path)),
                   input=b"new", check=True, timeout=30)
    assert path.read_bytes() == b"new"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert list(tmp_path.iterdir()) == [path]
