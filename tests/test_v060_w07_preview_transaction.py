from dataclasses import replace
from unittest.mock import Mock

import pytest

from app.control_authz.canonical import candidate_id_for
from app.control_joint.preview_authority import DeploymentCandidate, PreviewTarget
from deploy.hostops.preview_preflight import PreviewObservation
from deploy.hostops.preview_transaction import PreviewBusy, PreviewTransaction


OLD = "a" * 40
NEW = "b" * 40


@pytest.fixture
def deployment(tmp_path):
    authority = Mock()
    authority.target = PreviewTarget("layho/base", "base", "preview")
    authority.principal.principal_id = "preview-principal"
    service = Mock()
    service.observe.return_value = PreviewObservation(True, True, OLD)
    service.checkout_sha.return_value = OLD
    authority.principal.producer_id = "producer"
    authority.principal.stream_id = "stream"
    executor = PreviewTransaction(
        tmp_path / "transactions", authority, service, clock=lambda: 100,
        approval_resolver=lambda *_: "fixture-approval",
    )
    objects = ("c" * 40, OLD, NEW, "d" * 40)
    candidate = DeploymentCandidate("task", candidate_id_for("layho/base", "task", *objects), *objects)
    run, token, generation = executor.issue(candidate)
    request = dict(run_id=run, token=token, generation=generation, candidate=candidate)
    return executor, service, request


def test_dispatch_persists_before_effect_and_duplicates_do_not_dispatch(deployment):
    executor, service, request = deployment

    def switch(sha, dispatch):
        assert sha == NEW
        assert dispatch == request["token"]
        with pytest.raises(PreviewBusy):
            executor._deploy(**request)
        service.observe.return_value = PreviewObservation(True, True, NEW)
        service.checkout_sha.return_value = NEW
        return True

    service.update.side_effect = switch
    assert executor._deploy(**request) == "COMMITTED"
    assert executor._deploy(**request) == "COMMITTED"
    service.update.assert_called_once_with(NEW, request["token"])


def test_failed_switch_requires_restored_checkout_for_rollback(deployment):
    executor, service, request = deployment
    service.update.return_value = False
    assert executor._deploy(**request) == "ROLLED_BACK"



def test_interrupt_reopens_as_unresolved_and_never_replays(deployment):
    executor, service, request = deployment
    service.update.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        executor._deploy(**request)
    recovered = PreviewTransaction(executor.directory, executor.authority, service, clock=lambda: 101,
                                   approval_resolver=executor._approval_resolver)
    assert len(recovered.unresolved()) == 1
    assert recovered.unresolved()[0][1:] == (NEW, OLD, "DISPATCHED")
    assert recovered._deploy(**request) == "DISPATCHED"
    other = replace(request["candidate"], merge="f" * 40)
    with pytest.raises(PreviewBusy):
        recovered._deploy(**{**request, "candidate": other})
    service.update.assert_called_once()


def test_denied_authorization_cannot_dispatch(deployment):
    executor, service, request = deployment
    executor.authority.verify.side_effect = ValueError("denied")
    with pytest.raises(ValueError, match="denied"):
        executor._deploy(**request)
    service.observe.assert_not_called()
    service.update.assert_not_called()


def test_issued_lease_dispatches_and_recovers_without_replay(deployment):
    from app.control_authz.canonical import candidate_id_for
    from app.control_authz.principal import Principal
    from app.control_joint.preview_authority import PreviewAuthority

    fixture, service, request = deployment
    target = fixture.authority.target
    candidate = request["candidate"]
    candidate = replace(candidate, candidate_id=candidate_id_for(
        target.repo_id, candidate.task_id,
        candidate.head, candidate.base, candidate.merge, candidate.tree,
    ))
    principal = Principal("preview-principal", "host", target.repo_id, target.app_id,
                          "producer", "stream", frozenset({"deploy", "task:task"}),
                          "host_deployer")
    executor = PreviewTransaction(
        fixture.directory.with_name("issued"), PreviewAuthority(target, principal), service,
        clock=lambda: 100, approval_resolver=lambda *_: "verified-approval",
    )
    run_id, token, generation = executor.issue(candidate)
    with pytest.raises(PreviewBusy, match="already issued"):
        executor.issue(candidate)
    service.update.side_effect = KeyboardInterrupt
    params = dict(run_id=run_id, token=token, generation=generation, candidate=candidate)
    with pytest.raises(KeyboardInterrupt):
        executor.execute(**params)
    service.observe.return_value = PreviewObservation(True, True, NEW)
    service.checkout_sha.return_value = NEW
    service.quiescent.return_value = False
    assert executor.recover() == []
    service.quiescent.return_value = True
    assert executor.execute(**params) == "COMMITTED"
    service.update.assert_called_once_with(NEW, token)


def test_local_entry_uses_server_manifest_and_never_accepts_request_principal(tmp_path, monkeypatch):
    from app.control_authz.canonical import candidate_id_for
    from deploy.hostops import preview_execute

    task, head, base, merge, tree = "task", "c" * 40, OLD, NEW, "d" * 40
    candidate = dict(task_id=task, head=head, base=base, merge=merge, tree=tree,
                     candidate_id=candidate_id_for(preview_execute.REPOSITORY, task, head, base, merge, tree))
    approval = dict(executor_uid=1001, environment="preview", repository=preview_execute.REPOSITORY,
                    host_id="host", expires_at=120, candidate=candidate)
    monkeypatch.setattr(preview_execute, "read_approval", lambda: (approval, "digest"))
    monkeypatch.setattr(preview_execute, "read_host_id", lambda: "host")
    monkeypatch.setattr(preview_execute.os, "getuid", lambda: 1001)
    monkeypatch.setattr(preview_execute.time, "time", lambda: 100)
    monkeypatch.setattr(preview_execute.Path, "home", lambda: tmp_path)
    service = Mock()
    service.observe.side_effect = [PreviewObservation(True, True, OLD), PreviewObservation(True, True, NEW)]
    service.checkout_sha.side_effect = [OLD, NEW]
    service.update.return_value = True
    monkeypatch.setattr(preview_execute, "LinuxPreviewService", lambda: service)
    monkeypatch.setattr(preview_execute, "MacOSPreviewService", lambda: service)
    # Fail closed on a different environment before creating a ledger.
    approval["environment"] = "main"
    with pytest.raises(PermissionError):
        preview_execute.main([])
    service.update.assert_not_called()


def test_revoked_approval_and_expiry_during_probe_cannot_dispatch(deployment):
    executor, service, request = deployment
    executor._approval_resolver = lambda *_: None
    with pytest.raises(PermissionError, match="revoked"):
        executor.execute(**request)
    executor._approval_resolver = lambda *_: "fixture-approval"
    times = iter((100, 160))
    executor.clock = lambda: next(times)
    with pytest.raises(PermissionError, match="expired"):
        executor.execute(**request)
    service.update.assert_not_called()
    assert executor.unresolved() == []


def test_fault_manifest_requires_exact_preview_candidate_and_unprivileged_uid(monkeypatch):
    from types import SimpleNamespace
    from deploy.hostops import preview_execute

    monkeypatch.setattr(preview_execute.os, "getuid", lambda: 1001)
    monkeypatch.setattr(preview_execute.os, "getgid", lambda: 1001)
    monkeypatch.setattr(preview_execute.os, "getgroups", lambda: [1001])
    monkeypatch.setattr(preview_execute, "read_host_id", lambda: "host-a")
    monkeypatch.setattr(preview_execute.grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=80))
    approval = dict(executor_uid=1001, environment="preview", repository=preview_execute.REPOSITORY,
                    host_id="host-a", fault="reject_healthy_switch", expires_at=101,
                    candidate={"merge": NEW})
    assert preview_execute.verify_fault(approval, NEW, 100)
    assert not preview_execute.verify_fault(approval, OLD, 100)
    assert not preview_execute.verify_fault(approval, NEW, 101)
    assert not preview_execute.verify_fault({**approval, "host_id": "host-b"}, NEW, 100)
    assert not preview_execute.verify_fault({**approval, "environment": "main"}, NEW, 100)
    assert not preview_execute.verify_fault({**approval, "fault": None}, NEW, 100)
    monkeypatch.setattr(preview_execute.os, "getgroups", lambda: [80, 1001])
    assert not preview_execute.verify_fault(approval, NEW, 100)


def test_root_approval_cannot_be_replayed_on_another_host(monkeypatch):
    from deploy.hostops import preview_execute

    monkeypatch.setattr(preview_execute, "read_approval", lambda: ({
        "executor_uid": 1001, "environment": "preview",
        "repository": preview_execute.REPOSITORY, "host_id": "host-a",
        "expires_at": 120, "candidate": {},
    }, "digest"))
    monkeypatch.setattr(preview_execute, "read_host_id", lambda: "host-b")
    monkeypatch.setattr(preview_execute.os, "getuid", lambda: 1001)
    monkeypatch.setattr(preview_execute.os, "getgid", lambda: 1001)
    monkeypatch.setattr(preview_execute.os, "getgroups", lambda: [1001])
    with pytest.raises(PermissionError, match="different host"):
        preview_execute.main(["status"])


def test_local_host_identity_requires_root_owned_readonly_file(tmp_path, monkeypatch):
    from deploy.hostops import preview_execute
    path = tmp_path / "host-id"
    path.write_text("host-a\n", encoding="ascii")
    path.chmod(0o444)
    monkeypatch.setattr(preview_execute, "HOST_ID_FILE", path)
    real_stat = preview_execute.Path.stat

    def root_owned_stat(directory, *args, **kwargs):
        info = real_stat(directory, *args, **kwargs)
        if directory == path.parent or directory in path.parents:
            values = list(info)
            values[0] = info.st_mode & ~0o022
            values[4] = 0
            return preview_execute.os.stat_result(values)
        return info

    real_fstat = preview_execute.os.fstat

    def root_owned_fstat(fd):
        info = real_fstat(fd)
        values = list(info)
        values[4] = 0
        return preview_execute.os.stat_result(values)

    monkeypatch.setattr(preview_execute.Path, "stat", root_owned_stat)
    monkeypatch.setattr(preview_execute.os, "fstat", root_owned_fstat)
    assert preview_execute.read_host_id() == "host-a"
    path.chmod(0o644)
    with pytest.raises(PermissionError, match="read-only administrator file"):
        preview_execute.read_host_id()


def test_preview_execute_retry_uses_one_lease_and_a_failed_dispatch_closes(tmp_path, monkeypatch):
    import os
    from app.control_authz.canonical import candidate_id_for
    from deploy.hostops import preview_execute
    from deploy.hostops.preview_preflight import PreviewObservation
    from deploy.hostops.preview_transaction import PreviewBusy

    os.umask(0o077)
    task, head, base, merge, tree = "task", "c" * 40, OLD, NEW, "d" * 40
    candidate = {
        "task_id": task, "head": head, "base": base, "merge": merge, "tree": tree,
        "candidate_id": candidate_id_for(preview_execute.REPOSITORY, task, head, base, merge, tree),
    }
    operation = "ab" * 16
    approval = {
        "executor_uid": os.getuid(), "environment": "preview",
        "repository": preview_execute.REPOSITORY, "host_id": "host-a", "expires_at": 10**12,
        "candidate": candidate,
        "retry": {"schema": 1, "failed_sha": NEW, "operation_id": operation, "decision": "approved"},
        "author_association": "OWNER", "user": {"login": "layho"},
    }
    digest = {"value": "digest-1"}
    monkeypatch.setattr(preview_execute, "read_approval", lambda: (approval, digest["value"]))
    monkeypatch.setattr(preview_execute, "read_host_id", lambda: "host-a")
    monkeypatch.setattr(preview_execute, "designated_account", lambda current: current.get("executor_uid") == os.getuid())
    monkeypatch.setattr(preview_execute.time, "time", lambda: 100)
    monkeypatch.setattr(preview_execute.Path, "home", classmethod(lambda cls: tmp_path))
    captured = {}
    real = preview_execute.PreviewTransaction

    class Capture(real):
        def __init__(self, directory, authority, service, **kwargs):
            captured["principal"] = authority.principal.principal_id
            super().__init__(directory, authority, service, **kwargs)

    monkeypatch.setattr(preview_execute, "PreviewTransaction", Capture)
    service = Mock()
    service.quiescent.return_value = True
    service.observe.return_value = PreviewObservation(True, True, OLD)
    service.checkout_sha.return_value = OLD

    def update(sha, dispatch):
        from threading import Thread
        captured["dispatch"] = dispatch
        captured["during"] = preview_execute.retry_is_authorized(sha, dispatch)
        captured["ordinary"] = preview_execute.retry_is_authorized(sha, "")
        captured["other"] = preview_execute.retry_is_authorized(sha, "other-exact-update")
        captured["wrong_sha"] = preview_execute.retry_is_authorized("f" * 40, dispatch)
        found = []

        def check(label, presented):
            found.append((label, preview_execute.retry_is_authorized(sha, presented)))

        threads = [
            Thread(target=check, args=("ordinary", "")),
            Thread(target=check, args=("other", "other-exact-update")),
            Thread(target=check, args=("dispatched", dispatch)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        captured["concurrent"] = found
        return False

    service.update.side_effect = update
    monkeypatch.setattr(preview_execute, "LinuxPreviewService", lambda **kwargs: service)
    monkeypatch.setattr(preview_execute, "MacOSPreviewService", lambda **kwargs: service)
    assert preview_execute.retry_is_authorized(NEW, "not-dispatched") is False
    assert preview_execute.main([]) == 1
    assert captured["principal"] == f"preview-operator:{os.getuid()}"
    assert captured["during"] is True
    assert captured["ordinary"] is False
    assert captured["other"] is False
    assert captured["wrong_sha"] is False
    assert sorted(captured["concurrent"]) == [
        ("dispatched", True), ("ordinary", False), ("other", False),
    ]
    assert preview_execute.retry_is_authorized(NEW, captured["dispatch"]) is False
    service.update.assert_called_once_with(NEW, captured["dispatch"])
    with pytest.raises(PreviewBusy, match="already issued"):
        preview_execute.main([])
    digest["value"] = "digest-2"
    with pytest.raises(PreviewBusy, match="already consumed"):
        preview_execute.main([])


def test_ordinary_dispatch_does_not_authorize_a_held_sha(tmp_path, monkeypatch):
    import os
    from app.control_authz.canonical import candidate_id_for
    from deploy.hostops import preview_execute
    from deploy.hostops.preview_preflight import PreviewObservation

    os.umask(0o077)
    task, head, base, merge, tree = "task", "c" * 40, OLD, NEW, "d" * 40
    approval = {
        "executor_uid": os.getuid(), "environment": "preview",
        "repository": preview_execute.REPOSITORY, "host_id": "host-a", "expires_at": 10**12,
        "candidate": {
            "task_id": task, "head": head, "base": base, "merge": merge, "tree": tree,
            "candidate_id": candidate_id_for(preview_execute.REPOSITORY, task, head, base, merge, tree),
        },
        "author_association": "OWNER",
    }
    monkeypatch.setattr(preview_execute, "read_approval", lambda: (approval, "plain-digest"))
    monkeypatch.setattr(preview_execute, "read_host_id", lambda: "host-a")
    monkeypatch.setattr(preview_execute, "designated_account", lambda current: current.get("executor_uid") == os.getuid())
    monkeypatch.setattr(preview_execute.time, "time", lambda: 100)
    monkeypatch.setattr(preview_execute.Path, "home", classmethod(lambda cls: tmp_path))
    service = Mock()
    service.quiescent.return_value = True
    service.observe.side_effect = [PreviewObservation(True, True, OLD), PreviewObservation(True, True, NEW)]
    service.checkout_sha.side_effect = [OLD, NEW]
    seen = []
    service.update.side_effect = lambda sha, dispatch: seen.append(
        preview_execute.retry_is_authorized(sha, dispatch)) or True
    monkeypatch.setattr(preview_execute, "LinuxPreviewService", lambda **kwargs: service)
    monkeypatch.setattr(preview_execute, "MacOSPreviewService", lambda **kwargs: service)
    assert preview_execute.main([]) == 0
    assert seen == [False]
