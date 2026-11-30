from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import patch

from deploy.hostops import preview_preflight as host_preflight


def test_fixed_service_and_directory_binding():
    root = Path("/srv/base-preview")
    with patch.object(host_preflight.subprocess, "run") as run:
        run.return_value = CompletedProcess(
            [], 0, "state = running\nworking directory = /srv/base-preview\n"
        )
        assert host_preflight._service_active("darwin", root)
        assert run.call_args.args[0][-1] == "system/com.layho.basepreview.web"
        run.return_value.stdout = "ActiveState=active\nWorkingDirectory=/srv/base-main\n"
        assert not host_preflight._service_active("linux", root)
        assert "basepreview-web.service" in run.call_args.args[0]
        run.return_value.stdout = "ActiveState=active\nWorkingDirectory=/srv/base-preview\n"
        assert host_preflight._service_active("linux", root)
        run.side_effect = TimeoutExpired([], 3)
        assert not host_preflight._service_active("linux", root)


def test_unbound_service_does_not_probe_listener(tmp_path):
    with patch.object(host_preflight, "_service_active", return_value=False):
        with patch.object(host_preflight, "_read_loopback_json") as read:
            assert host_preflight.observe_preview(tmp_path) == host_preflight.PreviewObservation(
                False, False, None
            )
            read.assert_not_called()


def test_probe_preserves_independent_health_and_sha(tmp_path):
    with patch.object(host_preflight, "_service_active", return_value=True):
        with patch.object(host_preflight, "_read_loopback_json") as read:
            read.side_effect = [{"running_sha": "a" * 40}, {"status": "starting"}]
            assert host_preflight.observe_preview(tmp_path) == host_preflight.PreviewObservation(
                True, False, "a" * 40
            )
            assert [call.args for call in read.call_args_list] == [
                (18000, "/api/version"), (18000, "/api/health")
            ]
            read.side_effect = [{"running_sha": "unknown"}, {"status": "ok"}]
            assert host_preflight.observe_preview(tmp_path) == host_preflight.PreviewObservation(
                True, True, None
            )


def test_macos_protected_launcher_uses_real_process_cwd():
    from types import SimpleNamespace

    root = Path("/Users/_basepreview/web-app-init-base-env-preview")
    launch = SimpleNamespace(stdout=(
        "  state = running\n  working directory = /\n  pid = 436\n"
        "  arguments = {\n  /usr/bin/python3\n  -I\n"
        "  /usr/local/libexec/basepreview/preview-observer.py\n  start-macos\n  }\n"
    ))
    for observed in (root, Path("/")):
        with patch.object(host_preflight.subprocess, "run", side_effect=[
            launch, SimpleNamespace(stdout=f"p436\nfcwd\nn{observed}\n"),
        ]):
            assert host_preflight._service_active("darwin", root) is (observed == root)
