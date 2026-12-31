"""Install the retry updater without running it, then exercise the split checkout."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from deploy.hostops.artifact_precheck import EXACT_RUNNING, EXACT_TEST_BASELINE, EXACT_TREE
from deploy.hostops.preview_transaction import LinuxPreviewService, MacOSPreviewService
from deploy.hostops.retry_install import BOUND_FILES, InstallRefused, install_retry_updater

WORK = Path(__file__).resolve().parents[1]
EXACT = "39b1b32adb3b1a8614e773f0fc3fa461cddd3a20"
EXACT_PACK = WORK / "tests" / "fixtures" / "exact-857.pack"


def _host_service():
    if sys.platform == "linux":
        return LinuxPreviewService()
    return MacOSPreviewService()
GIT = {
    "PATH": "/usr/bin:/bin",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
}


def _git(root, *args):
    subprocess.run(["/usr/bin/git", "-C", str(root), *args], check=True, env=GIT, capture_output=True)


def _write(path: Path, text: str, mode=0o600) -> None:
    path.write_text(text)
    os.chmod(path, mode)


def _evidence(folder: Path) -> None:
    folder.mkdir(mode=0o700)
    os.chmod(folder, 0o700)
    _write(folder / "version.json", json.dumps({"running_sha": EXACT_RUNNING}))
    _write(folder / "health.json", json.dumps({"status": "ok"}))
    _write(folder / "build-sha.txt", EXACT_RUNNING + "\n")
    _write(folder / "deployment.json", json.dumps({
        "context": "macmini/deployment-v1", "state": "failure", "sha": EXACT_TEST_BASELINE,
        "description": f"host_test_failed rollback={EXACT_RUNNING} at=2026-12-30T03:26:56Z",
        "creator": {"login": "layho"},
    }))


def _artifact(folder: Path, *, bind: bool = True) -> Path:
    folder.mkdir(mode=0o700)
    os.chmod(folder, 0o700)
    _git(folder, "init", "-q", "-b", "artifact")
    with EXACT_PACK.open("rb") as stream:
        subprocess.run(
            ["/usr/bin/git", "-C", str(folder), "unpack-objects", "-q"],
            stdin=stream, check=True, env=GIT, capture_output=True,
        )
    _git(folder, "update-ref", "refs/artifact/857", EXACT)
    _git(folder, "checkout", "-q", "--detach", "refs/artifact/857")
    if bind:
        for relative in BOUND_FILES:
            destination = folder / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(WORK / relative, destination)
        _git(folder, "add", "--", *BOUND_FILES)
        subprocess.run(
            ["/usr/bin/git", "-C", str(folder), "-c", "user.name=Preview tests",
             "-c", "user.email=preview-tests@example.invalid", "commit", "-q", "-m", "generation"],
            check=True, env=GIT, capture_output=True,
        )
    os.chmod(folder, 0o700)
    os.chmod(folder / ".git", 0o700)
    os.chmod(folder / ".git" / "config", 0o600)
    return folder


def _runtime(home: Path):
    runtime = home / "web-app-init-base-env-preview"
    runtime.mkdir(parents=True)
    _git(runtime, "init", "-q", "-b", "preview")
    _git(runtime, "config", "user.name", "Preview tests")
    _git(runtime, "config", "user.email", "preview-tests@example.invalid")
    _git(runtime, "remote", "add", "origin", "http://127.0.0.1:3000/layho/web-app-init-base-env.git")
    _git(runtime, "commit", "-q", "--allow-empty", "-m", "serving")
    old = subprocess.check_output(["/usr/bin/git", "-C", str(runtime), "rev-parse", "HEAD"], text=True, env=GIT).strip()
    _git(runtime, "commit", "-q", "--allow-empty", "-m", "candidate")
    new = subprocess.check_output(["/usr/bin/git", "-C", str(runtime), "rev-parse", "HEAD"], text=True, env=GIT).strip()
    _git(runtime, "update-ref", "refs/remotes/origin/preview", new)
    _git(runtime, "reset", "-q", "--hard", old)
    hold = runtime / ".webapp-failed-sha"
    _write(hold, new + "\n")
    (runtime / "frontend" / "dist").mkdir(parents=True)
    (runtime / "frontend" / "dist" / "index.html").write_text("previous")
    (runtime / "logs").mkdir()
    return runtime, old, new, hold.read_bytes()


def _install(home, source, runtime, evidence):
    return install_retry_updater(source, runtime, evidence, home=home)


def _approve(monkeypatch, source: Path):
    """Return this head's receipt for every lookup. A descendant head does not match it."""
    head = subprocess.check_output(
        ["/usr/bin/git", "-C", str(source), "rev-parse", "HEAD"], text=True, env=GIT).strip()
    tree = subprocess.check_output(
        ["/usr/bin/git", "-C", str(source), "rev-parse", "HEAD^{tree}"], text=True, env=GIT).strip()
    description = (
        f"run=1 job=exact-candidate head={head} base={EXACT_TEST_BASELINE} "
        f"merge={head} tree={tree}")
    row = {"id": 1, "context": "delivery-ci/exact-candidate", "status": "success",
           "description": description}
    monkeypatch.setattr("deploy.hostops.retry_install._status_rows", lambda _head: [row])
    return head, tree


def test_install_preserves_sha_and_hold_until_an_authorized_retry(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    source = _artifact(tmp_path / "artifact")
    runtime, old, new, hold = _runtime(home)
    evidence = tmp_path / "evidence"
    _evidence(evidence)
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: home))
    head, tree = _approve(monkeypatch, source)
    enabled = _install(home, source, runtime, evidence)
    assert enabled["candidate"] == EXACT
    assert enabled["tree"] == EXACT_TREE
    assert enabled["generation"] == head
    assert enabled["receipt_head"] == head
    assert enabled["receipt_tree"] == tree
    assert enabled["generation_tree"] == tree
    blob = subprocess.check_output(
        ["/usr/bin/git", "-C", str(source), "cat-file", "blob", f"{tree}:deploy/macmini/manage.sh"], env=GIT,
    )
    assert Path(enabled["script"]).read_bytes() == blob
    assert subprocess.check_output(["/usr/bin/git", "-C", str(runtime), "rev-parse", "HEAD"], text=True, env=GIT).strip() == old
    assert (runtime / ".webapp-failed-sha").read_bytes() == hold
    assert not (runtime / ".webapp-deploy.lock").exists()
    assert not (source / ".webapp-deploy.lock").exists()
    with pytest.raises(InstallRefused, match="already-enabled"):
        _install(home, source, runtime, evidence)
    assert (runtime / ".webapp-failed-sha").read_bytes() == hold
    shutil.move(str(source), tmp_path / "moved-source")

    script = Path(enabled["script"]).read_text()
    functions = script[script.index("record_operation() {"):script.index('case "$1" in')]
    (tmp_path / "functions.sh").write_text(functions)
    program = r'''
set -euo pipefail
cd "$PREVIEW_RUNTIME"
source "$FUNCTIONS"
ROOT="$SOURCE"
LOCK="$PREVIEW_RUNTIME/.webapp-deploy.lock"
TRACK_BRANCH=preview
PREVIEW_EVIDENCE_LOG=""
WEB=com.layho.basepreview.web
APP_BASE_PREVIEW=1
assert_main() { :; }
load_env() {
  if [[ "$OSTYPE" == linux* ]]; then
    DATABASE_URL="postgresql+psycopg://app_owner@/postgres?host=%2Frun%2Fbasepreview-postgres"
  else
    DATABASE_URL="postgresql+psycopg://app_owner@/postgres?host=%2Fprivate%2Ftmp%2Fcom.layho.basepreview"
  fi
}
log() { :; }
fetch_with_retry() { return 0; }
dependencies() {
  printf '%s\n' dependencies >> gates
  test -d "$LOCK"
  test "$LOCK" = "$PREVIEW_RUNTIME/.webapp-deploy.lock"
  test ! -d "$ROOT/.webapp-deploy.lock"
}
check_schema() { printf '%s\n' schema >> gates; }
test_app() { printf '%s\n' test >> gates; }
build() { printf '%s\n' build >> gates; mkdir -p frontend/dist.next; printf candidate > frontend/dist.next/index.html; }
restart_web() { printf '%s\n' restart >> gates; }
health() { printf '%s\n' health >> gates; return 1; }
health_once() { printf '%s\n' health_once >> gates; return 0; }
commit_dependencies() { :; }
restore_dependencies() { return 0; }
secret=dispatch-token-for-this-update
python3() {
  test "$1" = -m && test "$2" = deploy.hostops.preview_execute && test "$3" = verify-retry && test "$4" = "$NEW"
  test "${PREVIEW_RETRY_DISPATCH:-}" = "$secret"
}
: > gates
set +e
(set -e; update "$NEW")
ordinary=$?
set -e
test "$ordinary" = 0
test "$(git rev-parse HEAD)" = "$OLD"
test "$(cat .webapp-failed-sha)" = "$NEW"
grep -q "$(printf '\tupdate_held\t%s' "$NEW")" logs/operations.tsv
test ! -s gates
rm -f logs/operations.tsv
set +e
(set -e; PREVIEW_RETRY_DISPATCH=$secret update "$NEW")
authorized=$?
set -e
test "$authorized" = 1
test "$(cat gates)" = "$(printf '%s\n' dependencies schema test build restart health health_once)"
test "$(git rev-parse HEAD)" = "$OLD"
test "$(cat .webapp-failed-sha)" = "$NEW"
test ! -d .webapp-deploy.lock
test ! -d "$ROOT/.webapp-deploy.lock"
'''
    env = {
        **GIT,
        "HOME": str(home),
        "PREVIEW_RUNTIME": str(runtime.resolve()),
        "SOURCE": str(Path(enabled["script"]).parents[2]),
        "FUNCTIONS": str(tmp_path / "functions.sh"),
        "OLD": old,
        "NEW": new,
    }
    result = subprocess.run(["/bin/bash", "-c", program], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (runtime / ".webapp-failed-sha").read_bytes() == hold

    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["cwd"] = kwargs.get("cwd")
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("deploy.hostops.preview_transaction.subprocess.run", fake_run)
    service = _host_service()
    service.root = runtime.resolve()
    assert service.update(new, "dispatch-token-for-this-update") is True
    assert captured["command"][:4] == ["/bin/bash", enabled["script"], "update-preview-exact", new]
    assert captured["env"]["PREVIEW_RUNTIME"] == str(runtime.resolve())
    assert "PREVIEW_CODE" not in captured["env"]
    assert captured["env"]["PREVIEW_RETRY_DISPATCH"] == "dispatch-token-for-this-update"
    assert Path(captured["cwd"]) == Path(enabled["script"]).parents[2]
    pointer = (runtime / ".git" / "HEAD").read_text().strip()
    if pointer.startswith("ref: "):
        pointer = (runtime / ".git" / pointer.split(" ", 1)[1]).read_text().strip()
    assert pointer == old


def test_wrong_artifact_path_and_failed_install_leave_the_checkout(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    runtime, old, _new, hold = _runtime(home)
    evidence = tmp_path / "evidence"
    _evidence(evidence)
    source = _artifact(tmp_path / "artifact")
    other = home / "other-checkout"
    other.mkdir()
    with pytest.raises(InstallRefused, match="runtime-not-dedicated"):
        _install(home, source, other, evidence)
    with pytest.raises(InstallRefused, match="path-coupled"):
        _install(home, runtime, runtime, evidence)
    bare = tmp_path / "bare"
    bare.mkdir(mode=0o700)
    os.chmod(bare, 0o700)
    _git(bare, "init", "-q", "-b", "artifact")
    (bare / "deploy/macmini").mkdir(parents=True)
    shutil.copyfile(WORK / "deploy/macmini/manage.sh", bare / "deploy/macmini/manage.sh")
    os.chmod(bare / ".git", 0o700)
    os.chmod(bare / ".git" / "config", 0o600)
    with pytest.raises(InstallRefused, match="candidate-invalid"):
        _install(home, bare, runtime, evidence)
    assert not (home / ".local/share/basepreview-retry-updater/enablement.json").exists()

    def fail_replace(*_args, **_kwargs):
        raise OSError("disk")

    _approve(monkeypatch, source)
    monkeypatch.setattr("deploy.hostops.retry_install.os.replace", fail_replace)
    with pytest.raises(InstallRefused, match="install-failed"):
        _install(home, source, runtime, evidence)
    state = home / ".local/share/basepreview-retry-updater"
    assert not (state / "enablement.json").exists()
    assert not (state / ".enablement.json.partial").exists()
    installed = home / ".hostops" / "retry-updater"
    assert not installed.exists() or list(installed.iterdir()) == []
    assert subprocess.check_output(["/usr/bin/git", "-C", str(runtime), "rev-parse", "HEAD"], text=True, env=GIT).strip() == old
    assert (runtime / ".webapp-failed-sha").read_bytes() == hold
    assert not (runtime / ".webapp-deploy.lock").exists()


def test_untested_descendant_and_moved_source_stay_on_the_receipt_tree(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    runtime, old, new, hold = _runtime(home)
    evidence = tmp_path / "evidence"
    _evidence(evidence)
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: home))
    monkeypatch.setattr("deploy.hostops.retry_install._status_rows", lambda _head: [])
    plain = _artifact(tmp_path / "plain", bind=False)
    with pytest.raises(InstallRefused, match="receipt-missing"):
        _install(home, plain, runtime, evidence)

    source = _artifact(tmp_path / "generation")
    parent = subprocess.check_output(
        ["/usr/bin/git", "-C", str(source), "rev-parse", "HEAD"], text=True, env=GIT).strip()
    tree = subprocess.check_output(
        ["/usr/bin/git", "-C", str(source), "rev-parse", "HEAD^{tree}"], text=True, env=GIT).strip()
    subprocess.run(
        ["/usr/bin/git", "-C", str(source), "-c", "user.name=Preview tests",
         "-c", "user.email=preview-tests@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "untested"],
        check=True, env=GIT, capture_output=True)
    description = (
        f"run=1 job=exact-candidate head={parent} base={EXACT_TEST_BASELINE} "
        f"merge={parent} tree={tree}")
    monkeypatch.setattr(
        "deploy.hostops.retry_install._status_rows",
        lambda _head: [{"id": 1, "context": "delivery-ci/exact-candidate", "status": "success",
                        "description": description}])
    with pytest.raises(InstallRefused, match="receipt-missing"):
        _install(home, source, runtime, evidence)
    assert not (home / ".local/share/basepreview-retry-updater/enablement.json").exists()
    _git(source, "reset", "-q", "--hard", parent)
    script = source / "deploy/macmini/manage.sh"
    script.write_bytes(script.read_bytes() + b"\n# drift\n")
    os.chmod(source, 0o700)
    os.chmod(source / ".git", 0o700)
    os.chmod(source / ".git" / "config", 0o600)
    enabled = _install(home, source, runtime, evidence)
    trusted = Path(enabled["script"])
    assert b"# drift" not in trusted.read_bytes()
    assert trusted.read_bytes() == subprocess.check_output(
        ["/usr/bin/git", "-C", str(source), "cat-file", "blob", f"{tree}:deploy/macmini/manage.sh"], env=GIT)
    shutil.move(str(source), tmp_path / "moved-source")

    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("deploy.hostops.preview_transaction.subprocess.run", fake_run)
    service = _host_service()
    service.root = runtime.resolve()
    assert service.update(new, "dispatch-token-for-this-update") is True
    assert captured["command"][1] == str(trusted)
    assert "PREVIEW_CODE" not in captured["env"]
    original = trusted.read_bytes()
    trusted.write_bytes(original + b"\n# changed\n")
    os.chmod(trusted, 0o600)

    def boom(*_args, **_kwargs):
        raise AssertionError("changed artifact was executed")

    monkeypatch.setattr("deploy.hostops.preview_transaction.subprocess.run", boom)
    with pytest.raises(ValueError, match="does not match the enabled generation") as caught:
        service.update(new, "dispatch-token-for-this-update")
    assert caught.value.__cause__.reason == "artifact-changed"
    (home / ".local/share/basepreview-retry-updater/enablement.json").unlink()
    with pytest.raises(ValueError, match="not enabled") as caught:
        service.update(new, "dispatch-token-for-this-update")
    assert caught.value.__cause__.reason == "not-enabled"
    pointer = (runtime / ".git" / "HEAD").read_text().strip()
    if pointer.startswith("ref: "):
        pointer = (runtime / ".git" / pointer.split(" ", 1)[1]).read_text().strip()
    assert pointer == old
    assert (runtime / ".webapp-failed-sha").read_bytes() == hold
    assert not (runtime / ".webapp-deploy.lock").exists()


def test_admin_command_installs_the_receipt_tree_and_restore_keeps_sha(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    runtime, old, _new, hold = _runtime(home)
    evidence = tmp_path / "evidence"
    _evidence(evidence)
    source = _artifact(tmp_path / "generation")
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: home))
    head, tree = _approve(monkeypatch, source)
    from deploy.hostops.preview_execute import main
    assert main(["install-retry", "--source", str(source), "--runtime", str(runtime),
                 "--evidence", str(evidence)]) == 0
    enabled = json.loads(capsys.readouterr().out)
    assert enabled["generation"] == head
    assert enabled["receipt_tree"] == tree
    assert enabled["receipt_head"] == head
    trusted = Path(enabled["script"]).resolve().parents[2]
    assert subprocess.check_output(
        ["/usr/bin/git", "-C", str(runtime), "rev-parse", "HEAD"], text=True, env=GIT).strip() == old
    assert (runtime / ".webapp-failed-sha").read_bytes() == hold
    assert not (runtime / ".webapp-deploy.lock").exists()
    loaded = subprocess.run(
        [sys.executable, "-c",
         "import inspect, os\n"
         "from pathlib import Path\n"
         "import deploy.hostops.preview_execute as execute\n"
         "import deploy.hostops.preview_transaction as transaction\n"
         "root = Path(os.environ['TRUSTED']).resolve()\n"
         "Path(execute.__file__).resolve().relative_to(root)\n"
         "Path(transaction.__file__).resolve().relative_to(root)\n"
         "source = inspect.getsource(transaction.PreviewUpdater.update)\n"
         "assert 'verified_updater' in source\n"
         "assert 'PREVIEW_CODE' not in source\n"
         "print(Path(execute.__file__).resolve())\n"],
        cwd=trusted,
        env={"PATH": "/usr/bin:/bin", "HOME": str(home), "TRUSTED": str(trusted),
             "PYTHONPATH": str(trusted), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True,
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.strip() == str((trusted / "deploy/hostops/preview_execute.py").resolve())
    shutil.move(str(source), tmp_path / "moved-source")
    assert main(["restore-retry"]) == 0
    assert not (home / ".local/share/basepreview-retry-updater/enablement.json").exists()
    assert not trusted.exists()
    assert subprocess.check_output(
        ["/usr/bin/git", "-C", str(runtime), "rev-parse", "HEAD"], text=True, env=GIT).strip() == old
    assert (runtime / ".webapp-failed-sha").read_bytes() == hold
    assert not (runtime / ".webapp-deploy.lock").exists()
    with pytest.raises(OSError):
        main([])
    assert subprocess.check_output(
        ["/usr/bin/git", "-C", str(runtime), "rev-parse", "HEAD"], text=True, env=GIT).strip() == old
