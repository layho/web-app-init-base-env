import os
import json
from pathlib import Path
import importlib.util
from types import SimpleNamespace
import pytest
from app import manual_pr_actions as m

_installer_spec = importlib.util.spec_from_file_location(
    "manual_actions_runtime_installer",
    os.path.join(os.path.dirname(__file__), "..", "deploy", "macci", "upgrade-runtime.py"))
_installer = importlib.util.module_from_spec(_installer_spec)
_installer_spec.loader.exec_module(_installer)

HEAD = "a" * 40
BASE = "b" * 40
MERGE = "c" * 40


def test_gitea_mode_does_not_start_the_legacy_runner(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    with pytest.raises(m.ManualActionError, match="不启动旧 MacCI 测试执行器"):
        m.request_test(183, HEAD, BASE)
    with pytest.raises(m.ManualActionError, match="不使用旧 MacCI 合并判断"):
        m.request_merge(183, HEAD, BASE)


def write_runner(path, content):
    path.write_text(content)
    path.chmod(0o600)


def setup(monkeypatch, *, draft=False, base=BASE, mergeable=True, status="success", main=BASE, published=False):
    monkeypatch.setattr(m.pr_tracking, "target", lambda: (m.REPO, "preview"))
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://base.layho.com")
    # The Preview updater runs this suite as _basepreview, which can see the
    # live administrator pin. Keep the ordinary coordinator cases on that path.
    monkeypatch.setattr(m.preview_macci_target, "CONFIG", Path("/no/such/preview-macci-target.json"))
    monkeypatch.setattr(m.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_name="tester"))
    paths = []
    def github(path):
        paths.append(path)
        if path == "/branches/preview":
            return {"commit": {"sha": base}}
        if path == "/branches/main":
            return {"commit": {"sha": main}}
        if path == "/pulls/71":
            return {"state": "open", "draft": draft, "mergeable": mergeable,
                    "mergeable_state": "clean" if mergeable else "dirty",
                    "head": {"sha": HEAD, "repo": {"full_name": m.REPO}},
                    "base": {"ref": "preview"}, "merge_commit_sha": MERGE,
                    "user": {"login": "layho"}}
        if main != base and path == "/git/commits/" + main:
            return {"sha": main, "tree": {"sha": "e"*40},
                    "parents": [{"sha": "d"*40}, {"sha": base}],
                    "message": "Merge pull request #194 from layho/preview"}
        if main != base and path == "/git/commits/" + base:
            return {"sha": base, "tree": {"sha": "e"*40}}
        if path == "/pulls/194":
            return {"merged": published, "state": "closed", "merge_commit_sha": main,
                    "head": {"sha": base, "ref": "preview", "repo": {"full_name": m.REPO}},
                    "base": {"ref": "main", "repo": {"full_name": m.REPO}}}
        if path == "/git/commits/" + MERGE:
            return {"parents": [{"sha": BASE}, {"sha": HEAD}]}
        if path == "/commits/" + HEAD + "/statuses?per_page=100":
            return [{"context": m.CONTEXT, "state": status,
                     "description": f"base={BASE} merge={MERGE} passed"}]
        raise AssertionError(path)
    monkeypatch.setattr(m, "api", github)
    return paths


def test_manual_merge_kicks_only_trusted_coordinator(monkeypatch):
    setup(monkeypatch)
    commands = []
    def run(cmd, **kwargs):
        commands.append(cmd)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(m.subprocess, "run", run)
    result = m.request_merge(71, HEAD, BASE)
    assert result["accepted"] is True
    assert result["action"] == "merge-check"
    assert commands == [["/bin/launchctl", "kickstart",
                         f"gui/{os.getuid()}/com.layho.delivery.preview-merge"]]
    assert "已唤醒" in result["message"]


def test_manual_merge_rejects_failed_test_draft_and_freeze(monkeypatch):
    commands = []
    monkeypatch.setattr(m.subprocess, "run", lambda *args, **kwargs: commands.append(args))
    setup(monkeypatch, status="failure")
    with pytest.raises(m.ManualActionError, match="MacCI"):
        m.request_merge(71, HEAD, BASE)
    setup(monkeypatch, draft=True)
    with pytest.raises(m.ManualActionError, match="草稿"):
        m.request_merge(71, HEAD, BASE)
    setup(monkeypatch, main="f" * 40)
    with pytest.raises(m.ManualActionError, match="冻结"):
        m.request_merge(71, HEAD, BASE)
    assert commands == []


def test_manual_actions_fail_closed_on_stale_refs_and_other_apps(monkeypatch):
    setup(monkeypatch)
    with pytest.raises(m.ManualActionError, match="变化"):
        m.current_pr(71, "f" * 40, BASE)
    with pytest.raises(m.ManualActionError, match="变化"):
        m.current_pr(71, HEAD, "f" * 40)
    with pytest.raises(m.ManualActionError, match="无效"):
        m.current_pr(71, "../", BASE)
    monkeypatch.setattr(m.pr_tracking, "target", lambda: ("layho/panel", "main"))
    with pytest.raises(m.ManualActionError, match="未授权"):
        m.current_pr(71, HEAD, BASE)


def test_manual_test_targets_exact_pr_without_force_merging(monkeypatch, tmp_path):
    setup(monkeypatch)
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "TEST_RUNNER", tmp_path / "runner.py")
    write_runner(tmp_path / "runner.py", "LOCK_HANDOFF_PROTOCOL = 1\n")
    monkeypatch.setattr(m, "trusted_runner", lambda path: None)
    launched = []
    def launch(args, **kwargs):
        launched.append((args, kwargs))
        return SimpleNamespace(pid=313)
    monkeypatch.setattr(m.subprocess, "Popen", launch)
    result = m.request_test(71, HEAD, BASE)
    assert result["accepted"] is True
    assert result["candidate"] == MERGE
    args, options = launched[0]
    assert args[2:7] == ["--repo", m.REPO, "--pr", "71", "--force"]
    assert args[-2] == "--lock-fd"
    assert options["pass_fds"] == (int(args[-1]),)
    assert options["start_new_session"] is True


def test_manual_test_refuses_busy_worker(monkeypatch, tmp_path):
    setup(monkeypatch)
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "TEST_RUNNER", tmp_path / "runner.py")
    write_runner(tmp_path / "runner.py", "x")
    monkeypatch.setattr(m, "trusted_runner", lambda path: None)
    import fcntl
    original = m.fcntl.flock
    def busy(file, flags):
        raise BlockingIOError()
    monkeypatch.setattr(m.fcntl, "flock", busy)
    with pytest.raises(m.ManualActionError, match="已有测试"):
        m.request_test(71, HEAD, BASE)


def test_manual_worker_lock_remains_held_through_spawn(monkeypatch, tmp_path):
    """No second worker may acquire the file while Popen is being called."""
    import fcntl
    setup(monkeypatch)
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "TEST_RUNNER", tmp_path / "runner.py")
    write_runner(tmp_path / "runner.py", "LOCK_HANDOFF_PROTOCOL = 1\n")
    monkeypatch.setattr(m, "trusted_runner", lambda path: None)
    observed = []

    def detect_protocol(path):
        with (tmp_path / "worker.lock").open("a") as competing:
            with pytest.raises(BlockingIOError):
                fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True

    monkeypatch.setattr(m, "runner_supports_lock_handoff", detect_protocol)

    def launch(args, **kwargs):
        fd = kwargs["pass_fds"][0]
        assert int(args[-1]) == fd
        with (tmp_path / "worker.lock").open("a") as second:
            with pytest.raises(BlockingIOError):
                fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
        observed.append(fd)
        return SimpleNamespace(pid=313)

    monkeypatch.setattr(m.subprocess, "Popen", launch)
    assert m.request_test(71, HEAD, BASE)["accepted"]
    assert observed


def test_failed_spawn_releases_worker_lock(monkeypatch, tmp_path):
    import fcntl
    setup(monkeypatch)
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "TEST_RUNNER", tmp_path / "runner.py")
    write_runner(tmp_path / "runner.py", "# trusted fixture")
    monkeypatch.setattr(m, "trusted_runner", lambda path: None)

    def fail_launch(args, **kwargs):
        raise OSError("failed to spawn")

    monkeypatch.setattr(m.subprocess, "Popen", fail_launch)
    with pytest.raises(m.ManualActionError, match="启动失败"):
        m.request_test(71, HEAD, BASE)
    with (tmp_path / "worker.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_old_worker_still_receives_compatible_arguments(monkeypatch, tmp_path):
    setup(monkeypatch)
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "TEST_RUNNER", tmp_path / "runner.py")
    write_runner(tmp_path / "runner.py", "# legacy runner")
    monkeypatch.setattr(m, "trusted_runner", lambda path: None)
    launched = []
    monkeypatch.setattr(m.subprocess, "Popen",
                        lambda args, **kwargs: launched.append((args, kwargs)) or SimpleNamespace(pid=314))
    result = m.request_test(71, HEAD, BASE)
    assert result["accepted"] is True
    assert result["lock_handoff"] is False
    assert "兼容模式" in result["message"]
    assert launched[0][0][-5:] == ["--repo", m.REPO, "--pr", "71", "--force"]
    assert "pass_fds" not in launched[0][1]


def test_stale_github_merge_candidate_reports_actual_old_and_new_base(monkeypatch):
    """Panel #85: after #83 merges, old GH synthetic merge must not run MacCI."""
    setup(monkeypatch)
    original = m.api
    old_base = "d" * 40
    def stale(path):
        if path == "/git/commits/" + MERGE:
            return {"parents": [{"sha": old_base}, {"sha": HEAD}]}
        return original(path)
    monkeypatch.setattr(m, "api", stale)
    launched = []
    monkeypatch.setattr(m.subprocess, "Popen", lambda *args, **kw: launched.append(args))
    with pytest.raises(m.ManualActionError, match="仍基于旧 preview") as error:
        m.request_test(71, HEAD, BASE)
    assert old_base[:12] in str(error.value)
    assert BASE[:12] in str(error.value)
    assert "旧测试结果不得复用" in str(error.value)
    assert launched == []


def test_protocol_comment_cannot_impersonate_upgraded_runner(tmp_path):
    script = tmp_path / "runner.py"
    write_runner(script, "# LOCK_HANDOFF_PROTOCOL = 1\n# legacy mode\n")
    assert m.runner_supports_lock_handoff(script) is False
    write_runner(script, "LOCK_HANDOFF_PROTOCOL = 1  # trusted runner capability\n")
    assert m.runner_supports_lock_handoff(script) is True
    write_runner(script, "LOCK_HANDOFF_PROTOCOL = 0\n")
    assert m.runner_supports_lock_handoff(script) is False


def test_preview_web_queues_exact_manual_request_without_runner_or_token(monkeypatch, tmp_path):
    setup(monkeypatch)
    config = tmp_path / "macci-target.json"
    config.touch()
    monkeypatch.setattr(m.preview_macci_target, "CONFIG", config)
    evidence = tmp_path / "evidence"
    evidence.mkdir(mode=0o700)
    evidence.chmod(0o700)
    queue = evidence / "manual-requests"
    queue.mkdir(mode=0o700)
    queue.chmod(0o700)
    results_dir = tmp_path / "macci-results"
    results_dir.mkdir(mode=0o700)
    results_dir.chmod(0o700)
    target = {"schema": 1, "repository": m.REPO, "environment": "preview",
              "host_id": "test-preview", "service_uid": os.getuid(),
              "reader_uid": 501, "checkout": str(Path(m.__file__).resolve().parents[1]),
              "evidence_dir": str(evidence), "result_dir": str(results_dir)}
    monkeypatch.setattr(m.preview_macci_target, "read_target", lambda **_: target)
    monkeypatch.setattr(m.preview_macci_target, "checked_evidence_dir", lambda _: evidence)
    monkeypatch.setattr(m.preview_macci_target, "checked_result_dir", lambda _: results_dir)
    monkeypatch.setattr(m, "api", lambda *_: pytest.fail("Preview must not use a GitHub credential"))
    monkeypatch.setattr(m.subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("Preview must not spawn the MacCI Runner"))

    result = m.request_test(71, HEAD, BASE)
    assert result["accepted"] is True
    assert result["action"] == "manual-test-queued"
    assert result["lock_handoff"] is None
    repeated = m.request_test(71, HEAD, BASE)
    assert repeated["request_id"] == result["request_id"]
    claimed = results_dir / (result["request_id"] + ".json")
    claimed.write_text(json.dumps({"schema": 1, "request_id": result["request_id"],
                                   "candidate": [HEAD, BASE, MERGE], "state": "started"}))
    claimed.chmod(0o600)
    retry = m.request_test(71, HEAD, BASE)
    assert retry["request_id"] != result["request_id"]
    files = list(queue.iterdir())
    request_files = [path for path in files if path.name.endswith(".json")]
    assert len(request_files) == 2
    first_request = queue / (result["request_id"] + ".json")
    assert first_request.stat().st_mode & 0o777 == 0o600
    payload = json.loads(first_request.read_text())
    assert payload == {
        "schema": 1, "request_id": result["request_id"],
        "repository": m.REPO, "environment": "preview", "host_id": "test-preview",
        "pr": 71, "head": HEAD, "base": BASE,
        "created_at": payload["created_at"], "expires_at": payload["created_at"] + 900,
    }


def test_preview_cross_uid_queue_fails_closed_on_invalid_target(monkeypatch, tmp_path):
    setup(monkeypatch)
    config = tmp_path / "macci-target.json"
    config.touch()
    monkeypatch.setattr(m.preview_macci_target, "CONFIG", config)
    monkeypatch.setattr(m.preview_macci_target, "read_target",
                        lambda **_: (_ for _ in ()).throw(m.preview_macci_target.PreviewTargetError("bad")))
    monkeypatch.setattr(m, "api", lambda *_: pytest.fail("must not fall back to web GitHub credentials"))
    with pytest.raises(m.ManualActionError, match="管理员目标配置无效"):
        m.request_test(71, HEAD, BASE)


def test_generation_dispatcher_tracks_active_protocol_and_rollback(tmp_path):
    legacy = {name: b"# legacy generation\n" for name in _installer.REQUIRED_EXISTING}
    for name, body in legacy.items():
        _installer.replace_file(tmp_path / name, body)
    candidate = {
        "runner.py": b"LOCK_HANDOFF_PROTOCOL = 1\n",
        "merge_preview.py": b"# reviewed merged worker\n",
        "preview_journal.py": b"# reviewed journal\n",
    }
    active = _installer.activate_generation(tmp_path, candidate)
    dispatcher = tmp_path / "runner.py"
    assert dispatcher.read_bytes() == _installer.DISPATCH
    assert m.runner_supports_lock_handoff(dispatcher) is True

    previous = _installer.rollback_generation(tmp_path, active)
    assert previous == _installer.generation_id(legacy)
    assert m.runner_supports_lock_handoff(dispatcher) is False


def test_generation_dispatcher_rejects_untrusted_or_invalid_pointer(tmp_path):
    legacy = {name: b"# legacy generation\n" for name in _installer.REQUIRED_EXISTING}
    for name, body in legacy.items():
        _installer.replace_file(tmp_path / name, body)
    candidate = {
        "runner.py": b"LOCK_HANDOFF_PROTOCOL = 1\n",
        "merge_preview.py": b"# worker\n",
        "preview_journal.py": b"# journal\n",
    }
    _installer.activate_generation(tmp_path, candidate)
    dispatcher = tmp_path / "runner.py"
    pointer = tmp_path / "runtime-active.json"
    pointer.write_text('{"active":"not-a-generation","previous":null}')
    assert m.runner_supports_lock_handoff(dispatcher) is False
    pointer.write_text('{"active":"' + "0" * 64 + '","previous":null}')
    assert m.runner_supports_lock_handoff(dispatcher) is False


def _setup_panel(monkeypatch, *, draft=False, status="success"):
    repo = "layho/macmini-office-app-panel"
    monkeypatch.delenv("APP_BASE_PREVIEW", raising=False)
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://office-panel.layho.com")
    monkeypatch.setattr(m.pr_tracking, "target", lambda: (repo, "main"))
    calls = []
    def github(path):
        calls.append(path)
        if path == "/repos/" + repo + "/branches/main":
            return {"commit": {"sha": BASE}}
        if path == "/repos/" + repo + "/pulls/71":
            return {"state": "open", "draft": draft, "mergeable": True,
                    "mergeable_state": "clean",
                    "head": {"sha": HEAD, "repo": {"full_name": repo}},
                    "base": {"ref": "main"}, "merge_commit_sha": MERGE,
                    "user": {"login": "layho"}}
        if path == "/repos/" + repo + "/git/commits/" + MERGE:
            return {"parents": [{"sha": BASE}, {"sha": HEAD}]}
        if path == "/repos/" + repo + "/commits/" + HEAD + "/statuses?per_page=100":
            return [{"context": m.CONTEXT, "state": status,
                     "description": f"base={BASE} merge={MERGE} passed"}]
        raise AssertionError(path)
    monkeypatch.setattr(m.release_acceptance, "github", github)
    return calls


def test_panel_app_scoped_manual_test_preserves_exact_repo_and_head(monkeypatch, tmp_path):
    calls = _setup_panel(monkeypatch)
    assert m.configured()
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "TEST_RUNNER", tmp_path / "runner.py")
    write_runner(tmp_path / "runner.py", "LOCK_HANDOFF_PROTOCOL = 1\n")
    monkeypatch.setattr(m, "trusted_runner", lambda path: None)
    launched = []
    monkeypatch.setattr(m.subprocess, "Popen",
                        lambda args, **kw: launched.append(args) or SimpleNamespace(pid=1))
    result = m.request_test(71, HEAD, BASE)
    assert result["accepted"] is True
    assert launched[0][3] == "layho/macmini-office-app-panel"
    assert launched[0][4:7] == ["--pr", "71", "--force"]
    assert all(x.startswith("/repos/layho/macmini-office-app-panel/") for x in calls)


def test_panel_manual_merge_only_wakes_app_host_coordinator(monkeypatch):
    calls = _setup_panel(monkeypatch)
    commands = []
    monkeypatch.setattr(m.subprocess, "run",
                        lambda args, **kw: commands.append(args) or SimpleNamespace(returncode=0))
    result = m.request_merge(71, HEAD, BASE)
    assert result["accepted"] is True
    assert commands == [["/bin/launchctl", "kickstart",
                         f"gui/{os.getuid()}/{m.APP_MERGE_LABEL}"]]
    assert all(x.startswith("/repos/layho/macmini-office-app-panel/") for x in calls)


def test_panel_manual_merge_rejects_draft_or_unverified_macci(monkeypatch):
    _setup_panel(monkeypatch, draft=True)
    with pytest.raises(m.ManualActionError, match="草稿"):
        m.request_merge(71, HEAD, BASE)
    _setup_panel(monkeypatch, status="failure")
    with pytest.raises(m.ManualActionError, match="MacCI"):
        m.request_merge(71, HEAD, BASE)


def test_other_app_and_untrusted_origin_never_access_github(monkeypatch):
    monkeypatch.delenv("APP_BASE_PREVIEW", raising=False)
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://office-panel.layho.com")
    monkeypatch.setattr(m.pr_tracking, "target",
                        lambda: ("layho/other-application", "main"))
    assert not m.configured()
    with pytest.raises(m.ManualActionError, match="授权"):
        m.current_pr(71, HEAD, BASE)
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    monkeypatch.setattr(m.pr_tracking, "target",
                        lambda: ("layho/macmini-office-app-panel", "main"))
    assert not m.configured()
    with pytest.raises(m.ManualActionError, match="授权"):
        m.current_pr(71, HEAD, BASE)


def test_manual_merge_recognizes_exact_published_preview(monkeypatch):
    setup(monkeypatch, main="f"*40, published=True)
    commands = []
    monkeypatch.setattr(m.subprocess, "run", lambda args, **kw: commands.append(args))
    assert m.request_merge(71, HEAD, BASE)["accepted"] is True
    assert len(commands) == 1


def test_dedicated_preview_without_target_does_not_read_github(monkeypatch, tmp_path):
    setup(monkeypatch)
    monkeypatch.setattr(m.preview_macci_target, "CONFIG", tmp_path / "missing.json")
    monkeypatch.setattr(m.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="_basepreview"))
    monkeypatch.setattr(m, "api", lambda *_: pytest.fail("missing pin must stop before GitHub"))
    with pytest.raises(m.ManualActionError, match="请求通道尚未配置"):
        m.request_test(71, HEAD, BASE)


def test_dedicated_preview_merge_signals_preprovisioned_file(monkeypatch, tmp_path):
    setup(monkeypatch)
    marker = tmp_path / "merge-request"
    marker.touch(mode=0o600)
    target = {"checkout": str(Path(m.__file__).resolve().parents[1]), "service_uid": os.getuid()}
    monkeypatch.setattr(m.preview_macci_target, "read_target", lambda *, role: target)
    monkeypatch.setattr(m.preview_macci_target, "checked_evidence_dir", lambda _: tmp_path)
    monkeypatch.setattr(m.pwd, "getpwuid", lambda _: SimpleNamespace(pw_name="_basepreview"))
    monkeypatch.setattr(m.subprocess, "run", lambda *args, **kw: pytest.fail("cross-UID launchctl"))
    for _ in range(2):
        response = m.request_merge(71, HEAD, BASE)
        assert response["accepted"] and "已提交" in response["message"]
        assert marker.read_bytes() == b"1"
    setup(monkeypatch, status="failure")
    marker.write_bytes(b"")
    with pytest.raises(m.ManualActionError, match="MacCI"):
        m.request_merge(71, HEAD, BASE)
    assert marker.read_bytes() == b""


def test_dedicated_preview_merge_rejects_missing_or_linked_marker(monkeypatch, tmp_path):
    target = {"checkout": str(Path(m.__file__).resolve().parents[1]), "service_uid": os.getuid()}
    monkeypatch.setattr(m.preview_macci_target, "read_target", lambda *, role: target)
    monkeypatch.setattr(m.preview_macci_target, "checked_evidence_dir", lambda _: tmp_path)
    marker = tmp_path / "merge-request"
    with pytest.raises(m.ManualActionError, match="不可用"):
        m.signal_preview_merge()
    assert not marker.exists()
    protected = tmp_path / "other"
    protected.write_bytes(b"keep")
    marker.symlink_to(protected)
    with pytest.raises(m.ManualActionError, match="不可用"):
        m.signal_preview_merge()
    assert protected.read_bytes() == b"keep"


def test_host_service_account_ordinary_merge_stays_on_launchctl(monkeypatch):
    monkeypatch.setattr(m.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_name="_basepreview"))
    monkeypatch.setattr(m.os, "getuid", lambda: 487)
    setup(monkeypatch)
    commands = []
    monkeypatch.setattr(
        m.subprocess, "run",
        lambda cmd, **_kwargs: commands.append(cmd) or SimpleNamespace(returncode=0),
    )
    result = m.request_merge(71, HEAD, BASE)
    assert result["accepted"] is True
    assert commands == [["/bin/launchctl", "kickstart", "gui/487/com.layho.delivery.preview-merge"]]
    assert "已唤醒" in result["message"]


def test_host_service_account_ordinary_test_stays_on_runner(monkeypatch, tmp_path):
    monkeypatch.setattr(m.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_name="_basepreview"))
    monkeypatch.setattr(m.os, "getuid", lambda: 487)
    setup(monkeypatch)
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "TEST_RUNNER", tmp_path / "runner.py")
    write_runner(tmp_path / "runner.py", "LOCK_HANDOFF_PROTOCOL = 1\n")
    monkeypatch.setattr(m, "trusted_runner", lambda path: None)
    launched = []
    monkeypatch.setattr(
        m.subprocess, "Popen",
        lambda args, **_kwargs: launched.append(args) or SimpleNamespace(pid=1),
    )
    result = m.request_test(71, HEAD, BASE)
    assert result["accepted"] is True
    assert launched[0][2:7] == ["--repo", m.REPO, "--pr", "71", "--force"]
