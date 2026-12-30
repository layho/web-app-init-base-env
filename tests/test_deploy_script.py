"""Deployment control-flow regression without starting macOS services."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "macmini" / "manage.sh"

def test_macmini_shell_syntax():
    result = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(sys.platform != "darwin", reason="uses BSD stat and macOS ACL output")
def test_dedicated_preview_toolchain_rejects_unprotected_entries(tmp_path):
    script = SCRIPT.read_text()
    helper = script[script.index("  protected_toolchain_entry() {"):script.index('  directory="$toolchain"')]
    link = tmp_path / "usr"
    link.symlink_to("/usr")

    def accepted(path):
        result = subprocess.run(
            ["/bin/bash", "-c", helper + '\nprotected_toolchain_entry "$1"', "check", str(path)],
            capture_output=True,
            text=True,
        )
        return result.returncode == 0

    assert accepted("/usr/bin")
    assert not accepted(link)
    assert not accepted(tmp_path / "missing")
    if tmp_path.stat().st_uid != 0:
        assert not accepted(tmp_path)
    tmp_path.chmod(0o777)
    assert not accepted(tmp_path)


def test_private_env_requires_owner_only_regular_file(tmp_path):
    source = SCRIPT.read_text()
    check = source[source.index("check_private_env() {"):source.index("# Dedicated foundation preview")]
    env_file = tmp_path / ".env"
    env_file.write_text("TEST=1\n")
    link = tmp_path / ".base-preview.env"
    link.symlink_to(env_file)

    def valid(path):
        return subprocess.run(["bash", "-c", check + '\ncheck_private_env "$1"', "check", str(path)]).returncode == 0

    env_file.chmod(0o600)
    assert valid(env_file)
    assert not valid(link)
    assert not valid(tmp_path)
    env_file.chmod(0o400)
    assert valid(env_file)
    env_file.chmod(0o640)
    assert not valid(env_file)

def test_dependencies_rebuilds_broken_venv_without_losing_previous(tmp_path):
    script = SCRIPT.read_text()
    function = script[script.index("replace_path_entry() {"):script.index("\ncheck_schema() {")]
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    python3 = fake_bin / "python3"
    python3.write_text("""#!/bin/bash
set -e
if test "$1" = --version; then echo 'Python 3.13.0'; exit 0; fi
if test "$1" = -c; then
  if [[ "$2" = *os.replace* && "${FAIL_SWITCH:-0}" = 1 ]]; then exit 23; fi
  exec "$REAL_PYTHON3" "$@"
fi
test "$1" = -m && test "$2" = venv
mkdir -p "$3/bin"
cat > "$3/bin/python" <<'PY'
#!/bin/bash
if [[ "${1:-}" = -m && "${2:-}" = pip && "${3:-}" = install && "${FAIL_INSTALL:-0}" = 1 ]]; then exit 19; fi
exit 0
PY
printf '#!%s/bin/python\\nexit 0\\n' "$3" > "$3/bin/uvicorn"
chmod +x "$3/bin/uvicorn"
chmod +x "$3/bin/python"
""")
    python3.chmod(0o755)
    (tmp_path / "requirements.txt").write_text("first-version\n")
    (tmp_path / "app").mkdir()
    (tmp_path / "scripts").mkdir()
    root = tmp_path.resolve()
    (tmp_path / ".venv/bin").mkdir(parents=True)
    old_python = tmp_path / ".venv/bin/python"
    old_python.write_text("#!/bin/bash\nexit 1\n")
    old_python.chmod(0o755)
    (tmp_path / ".venv/old-marker").write_text("keep")
    program = """@FUNCTION@
PATH='@FAKE_BIN@':"$PATH"
export REAL_PYTHON3='@REAL_PYTHON3@'
ROOT='@ROOT@'
set -e
if FAIL_INSTALL=1 dependencies; then exit 31; fi
test -f .venv/old-marker
if FAIL_SWITCH=1 dependencies; then exit 32; fi
test -f .venv/old-marker
test ! -e .venv.previous
dependencies
test -L .venv
first=$(readlink .venv)
test -x .venv/bin/python
test -x .venv/bin/uvicorn
test "$(head -n 1 .venv/bin/uvicorn)" = "#!$ROOT/$first/bin/python"
test -f .venv.previous/old-marker
commit_dependencies
printf 'second-version\\n' > requirements.txt
dependencies
second=$(readlink .venv)
test "$first" != "$second"
test "$(readlink .venv.previous)" = "$first"
printf 'first-version\\n' > requirements.txt
restore_dependencies
test "$(readlink .venv)" = "$first"
test ! -e .venv.previous
""".replace("@FUNCTION@", function).replace("@FAKE_BIN@", str(fake_bin)).replace("@REAL_PYTHON3@", sys.executable).replace("@ROOT@", str(root))
    result = subprocess.run(["bash", "-c", program], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr

def test_rollback_restores_legacy_environment_without_rebuilding_candidate(tmp_path):
    script = SCRIPT.read_text()
    function = script[script.index("replace_path_entry() {"):script.index("\ncheck_schema() {")]
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    python3 = fake_bin / "python3"
    python3.write_text("""#!/bin/bash
if test "$1" = --version; then echo 'Python 3.13.0'; exit 0; fi
if test "$1" = -c; then exec "$REAL_PYTHON3" "$@"; fi
test "$1" = -m && test "$2" = venv
mkdir -p "$3/bin"
cat > "$3/bin/python" <<'PY'
#!/bin/bash
exit 0
PY
printf '#!%s/bin/python\\nexit 0\\n' "$3" > "$3/bin/uvicorn"
chmod +x "$3/bin/python" "$3/bin/uvicorn"
""")
    python3.chmod(0o755)
    (tmp_path / "requirements.txt").write_text("same-requirements\\n")
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/python").write_text("#!/bin/bash\\nexit 1\\n")
    (tmp_path / ".venv/bin/python").chmod(0o755)
    (tmp_path / ".venv/legacy-marker").write_text("preserve")
    root = tmp_path.resolve()
    program = """@FUNCTION@
PATH='@FAKE_BIN@':\"$PATH\"
export REAL_PYTHON3='@REAL_PYTHON3@'
ROOT='@ROOT@'
set -e
dependencies
test -L .venv
test -d .venv.previous
candidate=$(readlink .venv)
test -d \"$ROOT/$candidate\"
test -f .venv.previous/legacy-marker
restore_dependencies
test ! -L .venv
test -f .venv/legacy-marker
test ! -e .venv.previous
test -d \"$ROOT/$candidate\"
""".replace("@FUNCTION@", function).replace("@FAKE_BIN@", str(fake_bin)).replace("@REAL_PYTHON3@", sys.executable).replace("@ROOT@", str(root))
    result = subprocess.run(["bash", "-c", program], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr

def test_schema_gate_is_retryable_and_real_failures_are_held():
    script = SCRIPT.read_text()
    assert 'if ! check_schema; then' in script
    assert 'rollback "$old" "$new" retryable' in script
    gate = script[script.index("UPDATE_FAILURE=update_schema_failed"):script.index("UPDATE_FAILURE=update_test_build_failed")]
    clear = gate.index("\n      UPDATE_FAILURE=\n")
    assert gate.index("record_operation update_blocked") < gate.index('if rollback "$old" "$new" retryable')
    assert gate.index('if rollback "$old" "$new" retryable') < clear
    assert clear < gate.index("exit 1")
    finish = script[script.index("finish_update() {"):script.index("control_journal() {")]
    assert 'test -n "${UPDATE_FAILURE:-}"' in finish
    assert 'if test "${3:-hold}" = "hold"; then' in script
    assert 'if ! test_app; then' in script
    assert 'if ! build; then' in script
    assert 'UPDATE_DETAIL=host_test_failed' in script
    assert 'UPDATE_DETAIL=frontend_build_failed' in script
    assert 'rollback "$old" "$new"; exit 1' in script
    assert 'git merge-base --is-ancestor "$old" "$new"' in script

def test_host_pytest_archives_the_tree_and_drops_inherited_secrets(tmp_path):
    script = SCRIPT.read_text()
    body = script[script.index("test_app() {"):script.index("build() {")]
    root = tmp_path / "app"
    root.mkdir()
    (root / "logs").mkdir()
    binary = root / ".venv" / "bin"
    binary.mkdir(parents=True)
    wrapper = binary / "python"
    wrapper.write_text("""#!/bin/bash
set -e
if [[ "$1" == "-m" && "$2" == "pytest" ]]; then
  pwd > "@ROOT@/pytest-cwd"
  env | sort > "@ROOT@/pytest-env"
  test -f archived.txt
  test ! -d .git
  exit 0
fi
if [[ "$1" == "-m" && "$2" == "compileall" ]]; then
  env | sort > "@ROOT@/compile-env"
  exit 0
fi
exec /usr/bin/python3 "$@"
""".replace("@ROOT@", str(root)))
    wrapper.chmod(0o755)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "t"], check=True)
    (root / "archived.txt").write_text("tree\n")
    subprocess.run(["git", "-C", str(root), "add", "archived.txt"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "tree"], check=True)
    program = "log() { :; }\nrecord_operation() { printf '%s\\n' \"$*\" >> operations; }\n" + body + "\ntest_app\n"
    env = os.environ.copy()
    env.update(ROOT=str(root), LEAKED_SECRET="parent-secret", DATABASE_URL="postgresql://prod/secret")
    result = subprocess.run(["bash", "-c", program], cwd=root, capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    pytest_env = (root / "pytest-env").read_text()
    compile_env = (root / "compile-env").read_text()
    assert "LEAKED_SECRET" not in pytest_env
    assert "DATABASE_URL=sqlite:///:memory:" in pytest_env
    assert "postgresql://prod/secret" not in pytest_env
    assert "LEAKED_SECRET" not in compile_env
    assert (root / "pytest-cwd").read_text().strip() != str(root)


def test_host_pytest_diagnostics_use_pytest_exit_codes_and_allowlisted_identities():
    script = SCRIPT.read_text()
    body = script[script.index("test_app() {"):script.index("build() {")]
    assert '1) class=test_failure ;;' in body
    assert '4) class=usage ;;' in body
    assert '5) class=no_tests ;;' in body
    assert 'ERROR collecting (tests/[A-Za-z0-9_/]{1,120}\\.py)' in body


def test_reinstall_preserves_previous_assets_until_healthy():
    script = SCRIPT.read_text()
    install_body = script.split("install() {", 1)[1].split("\nfeedback() {", 1)[0]
    assert "if test -d frontend/dist; then mv frontend/dist frontend/dist.previous ||" in install_body
    assert "mv frontend/dist.next frontend/dist" in install_body
    assert "if ! agents || ! health" in install_body
    assert "if test -d frontend/dist.previous; then mv frontend/dist.previous frontend/dist; fi" in install_body
    assert install_body.index("mv frontend/dist.next frontend/dist") < install_body.index("if ! agents || ! health")
    assert install_body.index("if ! agents || ! health") < install_body.index("rm -rf frontend/dist.previous")
    assert 'launchctl bootstrap "gui/$(id -u)" "$AGENT_DIR/$label.plist" || return 1' in script


def test_update_stops_build_when_npm_ci_fails(tmp_path):
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "package-lock.json").write_text("{}")
    script = SCRIPT.read_text()
    build_function = script[script.index("build() {"):script.index("health_once() {")]
    program = build_function + """
node() { return 0; }
npm() {
    if test "$1" = "--prefix"; then return 42; fi
    echo 'build attempted after npm ci failed'
    mkdir -p dist.next
    printf test > dist.next/index.html
}
set -e
if ! build; then exit 42; fi
"""
    result = subprocess.run(["bash", "-c", program], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 42, result.stdout + result.stderr
    assert "build attempted" not in result.stdout


def test_update_restores_git_and_assets_when_health_fails(tmp_path):
    program = r'''
set -euo pipefail
# This fixture simulates LaunchAgent restarts with the launchctl stub below.
unset APP_INIT_SYSTEM_SERVICE
git init -q -b main remote
git -C remote config user.name 'App tests'
git -C remote config user.email webapp-tests@example.invalid
git -C remote commit -qm previous --allow-empty
git clone -q remote local
git -C remote commit -qm candidate --allow-empty
cd local
old=$(git rev-parse HEAD)
new=$(git -C ../remote rev-parse HEAD)
mkdir -p frontend/dist logs
printf previous > frontend/dist/index.html

# Run the real updater and rollback with fake app gates and process supervision.
source ../functions.sh
load_env() {
    local preview_socket='%2Fprivate%2Ftmp%2Fcom.layho.basepreview'
    if [[ "$OSTYPE" == linux* ]]; then preview_socket='%2Frun%2Fbasepreview-postgres'; fi
    DATABASE_URL=${test_database_url:-postgresql+psycopg://app_owner@/postgres?host=$preview_socket}
}
dependencies() {
    if ! test -e switched-environment; then
      ln -s "$(readlink .venv)" .venv.previous
      ln -s .venvs/candidate .venv.next
      python3 -c 'import os,sys; os.replace(sys.argv[1],sys.argv[2])' .venv.next .venv
      touch switched-environment
    fi
}
check_schema() { :; }
test_app() { :; }
build() {
    mkdir -p frontend/dist.next
    printf candidate > frontend/dist.next/index.html
}
launchctl() { printf '%s\n' "$(git rev-parse HEAD)" >> restarts; }
health_once() { return 1; }
health() {
    if test "$1" = "$old"; then
      test "$(git rev-parse HEAD)" = "$old" && test "$(cat frontend/dist/index.html)" = previous
      return
    fi
    test "$1" = "$new" || return 2
    test "$(git rev-parse HEAD)" = "$new" || return 2
    test "$(cat frontend/dist/index.html)" = candidate || return 2
    touch health-checked
    return 1
}
mkdir -p .venvs/old/bin .venvs/candidate/bin
printf '#!/bin/bash\nexit 0\n' > .venvs/old/bin/python
printf '#!/bin/bash\nexit 0\n' > .venvs/candidate/bin/python
chmod +x .venvs/old/bin/python .venvs/candidate/bin/python
ln -s .venvs/old .venv
ROOT=$PWD
LOCK=$ROOT/.webapp-deploy.lock
WEB=local-test
# Exact mode must refuse a moved remote before build, restart or checkout change.
preview_exact_target() { return 0; }
set +e
(set -e; update "$old")
rc=$?
set -e
test "$rc" = 1
test "$(git rev-parse HEAD)" = "$old"
test ! -e restarts
test ! -d "$LOCK"
# A non-Preview database configuration blocks all deployment effects.
set +e
(test_database_url=postgresql+psycopg://app_owner@main/postgres; set -e; update "$new")
rc=$?
set -e
test "$rc" = 1
test "$(git rev-parse HEAD)" = "$old"
test ! -e restarts
# Busy exact deployments report contention rather than a successful no-op.
mkdir "$LOCK"
set +e
(set -e; update "$new")
rc=$?
set -e
test "$rc" = 75
rmdir "$LOCK"
set +e
(set -e; update)
rc=$?
set -e
test "$rc" = 1
test -f health-checked
grep -q $'\trollback\t' logs/operations.tsv
grep -q "$(printf '\trollback_ok\t%s' "$old")" logs/operations.tsv
if grep -q $'\tupdate_ok\t' logs/operations.tsv; then exit 2; fi
test "$(git rev-parse HEAD)" = "$old"
test "$(cat frontend/dist/index.html)" = previous
test "$(readlink .venv)" = .venvs/old
test ! -e .venv.previous
test "$(cat .webapp-failed-sha)" = "$new"
test "$(cat restarts)" = "$(printf '%s\n%s' "$new" "$old")"
test ! -d frontend/dist.previous
test ! -d "$LOCK"
(set -e; update)
test "$(wc -l < restarts)" -eq 2
rm .webapp-failed-sha
mkdir frontend/dist.previous
printf recoverable > frontend/dist.previous/index.html
set +e
(set -e; update)
rc=$?
set -e
test "$rc" = 1
test "$(git rev-parse HEAD)" = "$old"
test "$(cat frontend/dist/index.html)" = previous
test "$(cat frontend/dist.previous/index.html)" = recoverable
test "$(wc -l < restarts)" -eq 2
test ! -d "$LOCK"
rm -r frontend/dist.previous
# Only a permitted exact fault request may reject a proven candidate health check.
health() { return 0; }
approved_fault_sha="$new"
python3() {
    if test "$1" = -m && test "$2" = deploy.hostops.preview_execute; then
      test "${fault_approval:-denied}" = approved &&
        test "$3" = verify-fault && test "$4" = "$approved_fault_sha"
      return
    fi
    command python3 "$@"
}
set +e
(set -e; update "$new" --reject-healthy-switch)
rc=$?
set -e
test "$rc" = 2
test "$(wc -l < restarts)" -eq 2
rm switched-environment
set +e
(fault_approval=approved; set -e; update "$new" --reject-healthy-switch)
rc=$?
set -e
test "$rc" = 1
test "$(git rev-parse HEAD)" = "$old"
test "$(cat frontend/dist/index.html)" = previous
test "$(readlink .venv)" = .venvs/old
test "$(wc -l < restarts)" -eq 4
grep -q "$(printf '\tpreview_fault_injected\t%s' "$new")" logs/operations.tsv
rm .webapp-failed-sha
health() { test "$1" = "$new"; }
(set -e; update)
grep -q "$(printf '\tupdate_ok\t%s' "$new")" logs/operations.tsv
'''
    script = SCRIPT.read_text()
    functions = script[script.index("record_operation() {"):script.index('case "$1" in')]
    (tmp_path / "functions.sh").write_text(functions)
    result = subprocess.run(["bash", "-c", program], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_web_startup_checks_schema_and_assets_before_running_uvicorn(tmp_path):
    script = SCRIPT.read_text()
    serve_function = script[script.index("serve() {"):script.index("agents() {")]
    commands = serve_function + """
git() { printf 'test-sha\n'; }
record_operation() { :; }
load_env() { :; }
check_schema() { printf '%s\n' schema-checked; return 8; }
set -e
serve
"""
    blocked = subprocess.run(["bash", "-c", commands], cwd=tmp_path, capture_output=True, text=True)
    assert blocked.returncode == 8
    assert blocked.stdout.strip() == "schema-checked"

    missing = serve_function + """
git() { printf 'test-sha\n'; }
record_operation() { :; }
load_env() { :; }
check_schema() { :; }
log() { printf '%s\n' "$1"; }
set -e
serve
"""
    result = subprocess.run(["bash", "-c", missing], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    assert result.stdout.strip() == "Missing built frontend"


def test_task_sync_runs_after_feedback_failure_and_without_token(tmp_path):
    script = SCRIPT.read_text()
    feedback_function = script[script.index("feedback() {"):script.index("restart_web() {")]
    # Run the actual function with mocked Python invocations, never GitHub.
    program = feedback_function + r'''
load_env() { :; }
git() { printf 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n'; }
record_operation() { :; }
log() { :; }
ROOT="$PWD"
mkdir -p .venv/bin
cat > .venv/bin/python <<'SH'
#!/bin/bash
case "$*" in
  *sync_feedback*) echo "feedback failed" >> calls; exit 7;;
  *sync_development_tasks*) echo "tasks synced" >> calls; exit 0;;
esac
SH
chmod +x .venv/bin/python
APP_GITHUB_FEEDBACK_TOKEN=dummy
set +e
feedback
rc=$?
set -e
test "$rc" = 7
grep -q "tasks synced" calls
: > calls
APP_GITHUB_FEEDBACK_TOKEN=
feedback
test ! -s calls
'''
    result = subprocess.run(["bash", "-c", program], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_system_restart_uses_authoritative_job_and_bounded_shutdown(tmp_path):
    script = SCRIPT.read_text()
    restart = script[script.index("restart_web() {"):script.index("rollback() {")]
    program = restart + r'''
set -euo pipefail
APP_INIT_SYSTEM_SERVICE=1
ROOT=$PWD
WEB=test.web
PORT=25936
mkdir logs
printf '99999\n' > logs/web.pid
log() { :; }
sleep() { :; }
launchctl() {
    test "$*" = "print system/test.web" || return 71
    case "$mode" in
        waiting) printf 'state = waiting\n';;
        replaced) if test -s signals; then printf 'pid = 43\n'; else printf 'pid = 42\n'; fi;;
        *) printf 'state = running\n\tpid = 42\n';;
    esac
}
ps() {
    test "$2" = 42 || return 72
    case "$4" in
        uid=) id -u;;
        lstart=) if test "$mode" = reused && test -s signals; then echo later; else echo original; fi;;
        command=) if test "$mode" = unrelated; then echo unrelated; else echo 'uvicorn app.main:app --host 127.0.0.1 --port 25936 --workers 1'; fi;;
        *) return 72;;
    esac
}
lsof() { if test "$mode" = other_cwd; then printf 'n/tmp/other-app\n'; else printf 'n%s\n' "$ROOT"; fi; }
kill() {
    case "$*" in
        "-TERM 42"|"-KILL 42") echo "$*" >> signals;;
        "-0 42") return 0;;
        *) return 73;;
    esac
}
mode=stuck
restart_web
test "$(cat signals)" = "$(printf '%s\n%s' '-TERM 42' '-KILL 42')"
: > signals
mode=replaced
restart_web
test "$(cat signals)" = "-TERM 42"
: > signals
mode=reused
restart_web
test "$(cat signals)" = "-TERM 42"
: > signals
mode=waiting
restart_web
test ! -s signals
mode=unrelated
if restart_web; then exit 74; fi
test ! -s signals
mode=other_cwd
if restart_web; then exit 75; fi
test ! -s signals
'''
    result = subprocess.run(["bash", "-c", program], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_rollback_reports_unhealthy_previous_service(tmp_path):
    script = SCRIPT.read_text()
    rollback = script[script.index("rollback() {"):script.index("update() {")]
    program = rollback + r'''
set -euo pipefail
WEB=test.web
mkdir -p .venv/bin logs frontend/dist frontend/dist.previous
printf previous > frontend/dist.previous/index.html
printf candidate > frontend/dist/index.html
printf '#!/bin/bash\nexit 0\n' > .venv/bin/python
chmod +x .venv/bin/python
git() { :; }
log() { echo "$*"; }
record_operation() { printf '%s %s\n' "$1" "$2" >> events; }
health_once() { return 1; }
restart_web() { return 1; }
health() { return 1; }
if rollback old bad; then exit 73; fi
test "$(cat .webapp-failed-sha)" = bad
test "$(cat frontend/dist/index.html)" = previous
grep -q '^rollback_failed bad$' events
! grep -q '^rollback_ok ' events
'''
    result = subprocess.run(["bash", "-c", program], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_schema_gate_does_not_record_a_terminal_failure(tmp_path):
    script = SCRIPT.read_text()
    functions = script[script.index("record_operation() {"):script.index('case "$1" in')]
    old = "a" * 40
    new = "b" * 40
    program = functions + f'''
set -euo pipefail
ROOT=$PWD
LOCK=$ROOT/.webapp-deploy.lock
mkdir logs
current={old}
target={new}
assert_main() {{ :; }}
load_env() {{ :; }}
sleep() {{ :; }}
dependencies() {{ return 0; }}
check_schema() {{ return 1; }}
rollback() {{ printf '%s\\n' "$*" > rollback-args; return 0; }}
git() {{
    while test "$1" = -c; do shift 2; done
    if test "$1" = rev-parse && test "$2" = HEAD; then echo "$current"; return 0; fi
    if test "$1" = rev-parse; then echo "$target"; return 0; fi
    if test "$1" = merge-base; then return 0; fi
    if test "$1" = merge; then return 0; fi
    if test "$1" = fetch; then return 0; fi
    return 99
}}
set +e
(set -e; update)
rc=$?
set -e
test "$rc" = 1
test "$(cat rollback-args)" = "{old} {new} retryable"
grep -q "$(printf '\\tupdate_blocked\\t%s' "$target")" logs/operations.tsv
if grep -q $'\\tupdate_schema_failed\\t' logs/operations.tsv; then exit 3; fi
test ! -d "$LOCK"
: > logs/operations.tsv
rollback() {{ printf '%s\\n' "$*" > rollback-args; return 1; }}
set +e
(set -e; update)
rc=$?
set -e
test "$rc" = 1
grep -q "$(printf '\\tupdate_schema_failed\\t%s' "$target")" logs/operations.tsv
grep -q "$(printf '\\tupdate_blocked\\t%s' "$target")" logs/operations.tsv
test ! -d "$LOCK"
'''
    result = subprocess.run(["bash", "-c", program], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_update_reports_no_change_and_fetch_failure(tmp_path):
    script = SCRIPT.read_text()
    functions = script[script.index("record_operation() {"):script.index('case "$1" in')]
    program = functions + r'''
set -euo pipefail
ROOT=$PWD
LOCK=$ROOT/.webapp-deploy.lock
mkdir logs
sha=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
assert_main() { :; }
load_env() { :; }
sleep() { :; }
git() {
    while test "$1" = -c; do shift 2; done
    if test "$1" = rev-parse; then echo "$sha"; return 0; fi
    if test "$1" = fetch; then
        test "$2" = --quiet && test "$3" = origin && test "$4" = "${TRACK_BRANCH:-main}" || return 98
        echo attempt >> fetch-attempts
        return "$fetch_rc"
    fi
    return 99
}
fetch_rc=0
(update)
grep -q "$(printf '\tupdate_no_change\t%s' "$sha")" logs/operations.tsv
test ! -d "$LOCK"
test "$(wc -l < fetch-attempts | tr -d ' ')" = 1
fetch_rc=7
set +e
(set -e; update)
rc=$?
set -e
test "$rc" = 7
test "$(wc -l < fetch-attempts | tr -d ' ')" = 4
grep -q "$(printf '\tupdate_fetch_failed\t%s' "$sha")" logs/operations.tsv
test ! -d "$LOCK"
'''
    result = subprocess.run(["bash","-c",program],cwd=tmp_path,capture_output=True,text=True)
    assert result.returncode == 0, result.stdout + result.stderr

def test_read_only_update_check_does_not_deploy(monkeypatch):
    from app import operations
    from types import SimpleNamespace
    calls = []
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    def fake_run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(stdout="b" * 40 + "\trefs/heads/preview\n")
    monkeypatch.setattr(operations.subprocess, "run", fake_run)
    result = operations.check_available_update("a" * 40)
    assert result["state"] == "available"
    assert result["remote_sha"] == "b" * 40
    assert len(calls) == 1
    assert "ls-remote" in calls[0]
    assert not any(word in calls[0] for word in ("fetch", "kickstart", "push"))


def test_read_only_update_check_unavailable_on_bad_git_response(monkeypatch):
    from app import operations
    from types import SimpleNamespace
    monkeypatch.delenv("APP_BASE_PREVIEW", raising=False)
    monkeypatch.setattr(operations.subprocess, "run", lambda *a, **k:
                        SimpleNamespace(stdout="bad-sha\trefs/heads/main\n"))
    assert operations.check_available_update("a" * 40)["state"] == "unavailable"
    assert operations.check_available_update("unknown")["state"] == "unavailable"


def test_fetch_error_classification_and_retry_without_secret_leak(tmp_path):
    script = SCRIPT.read_text()
    funcs = script[script.index("fetch_reason() {"):script.index("finish_update() {")]
    program = funcs + r'''
set -euo pipefail
UPDATE_SHA=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
UPDATE_DETAIL=
log() { echo "$*"; }
record_operation() { echo "$*"; }
sleep() { :; }
git() {
  if test "$1" = config; then
    case "${*: -1}" in
      remote.origin.url) echo https://github.com/layho/web-app-init-base-env.git; return 0;;
      http.proxy) echo http://127.0.0.1:7897; return 0;;
    esac
  fi
  [[ " $* " == *' http.version=HTTP/1.1 '* && " $* " == *' http.proxy=http://127.0.0.1:7897 '* ]] || return 7
  if ! test -e attempted; then
    touch attempted
    echo 'Connection reset secret-example-token' >&2
    return 1
  fi
  return 0
}
fetch_with_retry
test "$(fetch_reason 'Permission denied (publickey)')" = authentication
test "$(fetch_reason 'Could not resolve host')" = dns
test "$(fetch_reason 'Could not resolve proxy')" = proxy
'''
    result = subprocess.run(["bash","-c",program],cwd=tmp_path,capture_output=True,text=True)
    assert result.returncode == 0, result.stderr
    assert "update_fetch_retry" in result.stdout
    assert "secret-example-token" not in result.stdout + result.stderr


def test_preview_fetch_accepts_loopback_gitea_and_keeps_github_proxy(tmp_path):
    script = SCRIPT.read_text()
    funcs = script[script.index("fetch_reason() {"):script.index("finish_update() {")]
    home = tmp_path / "home"
    token = home / ".config" / "v080-gitea" / "token"
    token.parent.mkdir(parents=True)
    token.write_text("unit-test-token\n")
    token.chmod(0o600)
    program = funcs + r'''
set -euo pipefail
UPDATE_SHA=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
UPDATE_DETAIL=
APP_BASE_PREVIEW=1
TRACK_BRANCH=preview
log() { echo "$*"; }
record_operation() { echo "$*"; }
sleep() { :; }
git() {
  if test "$1" = config; then
    case "${*: -1}" in
      remote.origin.url) cat origin-url; return 0;;
      http.proxy) echo http://127.0.0.1:7897; return 0;;
    esac
    return 1
  fi
  printf '%s\n' "$*" > git-args
  printf 'proxy=%s\n' "${http_proxy-UNSET}" > proxy-env
  if test -n "${GIT_ASKPASS:-}"; then
    cp "$GIT_ASKPASS" askpass-body
    if grep -q unit-test-token askpass-body; then
      return 9
    fi
  else
    rm -f askpass-body
  fi
  return 0
}
printf '%s\n' 'https://git.layho.com/layho/web-app-init-base-env.git' > origin-url
if fetch_with_retry; then exit 1; fi
test ! -e git-args
printf '%s\n' 'http://127.0.0.1:3000/layho/v080-gitea-contract-test.git' > origin-url
if fetch_with_retry; then exit 1; fi
test ! -e git-args
printf '%s\n' 'https://127.0.0.1:3000/layho/web-app-init-base-env.git' > origin-url
if fetch_with_retry; then exit 1; fi
test ! -e git-args
printf '%s\n' 'http://127.0.0.1:3000/layho/web-app-init-base-env.git' > origin-url
rm -f "$HOME/.config/v080-gitea/token"
if fetch_with_retry; then exit 1; fi
test ! -e git-args
printf '%s\n' 'unit-test-token' > "$HOME/.config/v080-gitea/token"
chmod 644 "$HOME/.config/v080-gitea/token"
if fetch_with_retry; then exit 1; fi
test ! -e git-args
chmod 600 "$HOME/.config/v080-gitea/token"
fetch_with_retry
grep -q ' http.proxy= ' git-args
grep -q 'http.followRedirects=false' git-args
grep -q 'credential.helper=' git-args
if grep -q 7897 git-args; then exit 1; fi
if grep -q ssh.github.com git-args; then exit 1; fi
test "$(cat proxy-env)" = "proxy="
test -s askpass-body
password="$(WEBAPP_GITEA_TOKEN="$HOME/.config/v080-gitea/token" /bin/sh askpass-body Password)"
test "$password" = "$(cat "$HOME/.config/v080-gitea/token")"
rm -f git-args askpass-body proxy-env
printf '%s\n' 'https://github.com/layho/web-app-init-base-env.git' > origin-url
fetch_with_retry
grep -q 'http.proxy=http://127.0.0.1:7897' git-args
grep -q 'http.version=HTTP/1.1' git-args
test ! -e askpass-body
APP_BASE_PREVIEW=0
APP_FORGE_PROVIDER=gitea
APP_FORGE_BASE_URL=http://127.0.0.1:3999/api/v1
if fetch_with_retry; then exit 1; fi
printf '%s\n' 'http://127.0.0.1:3999/example/web-app.git' > origin-url
fetch_with_retry
grep -q 'credential.useHttpPath=true' git-args
grep -q 'http.followRedirects=false' git-args
test ! -e askpass-body
APP_FORGE_PROVIDER=github
if fetch_with_retry; then exit 1; fi
printf '%s\n' 'https://github.com/example/web-app.git' > origin-url
fetch_with_retry
grep -q 'http.proxy=http://127.0.0.1:7897' git-args
'''
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(tmp_path)}
    result = subprocess.run(["bash", "-c", program], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Preview origin is not the canonical repository" in result.stdout
    assert "Gitea credential is missing or unsafe" in result.stdout
    assert "unit-test-token" not in result.stdout + result.stderr


def test_host_test_failure_detail_is_allowlisted(tmp_path):
    from app import operations
    path=tmp_path/"operations.tsv"
    sha="a"*40
    path.write_text("2026-11-24T22:55:18Z\thost_test_case_failed\t"+sha+"\ttests/test_pr_draft_controls.py::test_mark_ready_uses_dedicated_pull_request_token\n"+"2026-11-24T22:55:19Z\thost_test_case_failed\t"+sha+"\tBearer secret-example\n")
    rows=operations.recent_operations(path)
    assert "detail" not in rows[0]
    assert rows[1]["detail"].startswith("tests/test_pr_draft_controls.py::")
    assert "secret-example" not in str(rows)


def test_frontend_compiler_diagnostic_location_is_allowlisted(tmp_path):
    from app import operations
    sha = "a" * 40
    path = tmp_path / "operations.tsv"
    path.write_text(
        "2026-12-01T00:00:00Z\tfrontend_compile_failed\t" + sha + "\tsrc/main.tsx(492,26): TS2657\n"
        "2026-12-01T00:00:01Z\tfrontend_compile_failed\t" + sha + "\tsrc/main.tsx(492,26): TS2657 secret-example\n"
    )
    rows = operations.recent_operations(path)
    assert "detail" not in rows[0]
    assert rows[1]["detail"] == "src/main.tsx(492,26): TS2657"


def test_host_regression_runs_in_export_without_live_deployment_lock(tmp_path):
    root = tmp_path / "live"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "tracked.txt").write_text("reviewed")
    subprocess.run(["git", "-C", str(root), "add", "tracked.txt"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=Fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "-qm", "fixture"], check=True)
    (root / ".webapp-deploy.lock").mkdir()
    (root / "logs").mkdir()
    python = root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("""#!/bin/bash
set -eu
if test "${1:-}" = -m && test "${2:-}" = pytest; then
    test "$PWD" != "$(cd "$(dirname "$0")/../.." && pwd -P)"
    test -f tracked.txt
    test ! -e .webapp-deploy.lock
    test "$TMPDIR" = "$(cd "$TMPDIR" && pwd -P)"
    test "$DATABASE_URL" = sqlite:///:memory:
    printf '%s' "$PWD" > "$(dirname "$0")/../../tested-tree"
fi
""")
    python.chmod(0o700)
    source = SCRIPT.read_text()
    function = source[source.index("test_app() {"):source.index("\nbuild() {")]
    result = subprocess.run(
        ["bash", "-c", 'set -euo pipefail\nROOT="$PWD"\nlog() { :; }\nrecord_operation() { :; }\n'
         + function + "\ntest_app"], cwd=root, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    exported = Path((root / "tested-tree").read_text())
    assert not exported.exists()
    assert (root / ".webapp-deploy.lock").is_dir()


def test_held_sha_reruns_gates_only_for_the_open_retry(tmp_path):
    script = SCRIPT.read_text()
    functions = script[script.index("record_operation() {"):script.index('case "$1" in')]
    (tmp_path / "functions.sh").write_text(functions)
    program = r'''
set -euo pipefail
git init -q -b main remote
git -C remote config user.name 'App tests'
git -C remote config user.email webapp-tests@example.invalid
git -C remote commit -qm previous --allow-empty
git clone -q remote local
git -C remote commit -qm candidate --allow-empty
cd local
old=$(git rev-parse HEAD)
new=$(git -C ../remote rev-parse HEAD)
mkdir -p frontend/dist logs
printf previous > frontend/dist/index.html
printf '%s\n' "$new" > .webapp-failed-sha
source ../functions.sh
ROOT=$PWD
LOCK=$ROOT/.webapp-deploy.lock
TRACK_BRANCH=main
assert_main() { :; }
load_env() {
  local preview_socket='%2Fprivate%2Ftmp%2Fcom.layho.basepreview'
  if [[ "$OSTYPE" == linux* ]]; then preview_socket='%2Frun%2Fbasepreview-postgres'; fi
  DATABASE_URL="postgresql+psycopg://app_owner@/postgres?host=$preview_socket"
}
preview_exact_target() { return 0; }
log() { :; }
dependencies() { printf '%s\n' dependencies >> gates; }
check_schema() { printf '%s\n' schema >> gates; }
test_app() {
  printf '%s\n' test >> gates
  if test "${block_test:-0}" = 1; then
    touch authorized-in-gate
    while test ! -e release-gate; do sleep 0.05; done
  fi
  test "${fail_test:-0}" = 0
}
build() {
  printf '%s\n' build >> gates
  mkdir -p frontend/dist.next
  printf candidate > frontend/dist.next/index.html
}
restart_web() { printf '%s\n' restart >> gates; }
health() { printf '%s\n' health >> gates; }
health_once() { return 0; }
commit_dependencies() { :; }
restore_dependencies() { return 0; }
secret=dispatch-token-for-this-update
fail_test=0
block_test=0
python3() {
  printf '%s\n' "${PREVIEW_RETRY_DISPATCH:-unset} $*" >> python-calls
  test "$1" = -m && test "$2" = deploy.hostops.preview_execute && test "$3" = verify-retry && test "$4" = "$new" || return 1
  test "${PREVIEW_RETRY_DISPATCH:-}" = "$secret" || return 1
  test ! -e dispatch-used || return 1
  : > dispatch-used
}
mkdir "$LOCK"
set +e
(set -e; update)
rc=$?
set -e
test "$rc" = 0
test "$(cat .webapp-failed-sha)" = "$new"
test ! -e python-calls
test ! -s gates
rmdir "$LOCK"
set +e
(set -e; update)
rc=$?
set -e
test "$rc" = 0
test "$(git rev-parse HEAD)" = "$old"
test ! -e python-calls
test ! -s gates
test "$(cat .webapp-failed-sha)" = "$new"
grep -q "$(printf '\tupdate_held\t%s' "$new")" logs/operations.tsv
set +e
(set -e; PREVIEW_RETRY_DISPATCH=wrong-exact update "$new")
rc=$?
set -e
test "$rc" = 0
test "$(git rev-parse HEAD)" = "$old"
grep -q -- "wrong-exact -m deploy.hostops.preview_execute verify-retry $new" python-calls
test ! -e dispatch-used
test ! -s gates
test "$(cat .webapp-failed-sha)" = "$new"
rm -f python-calls
fail_test=1
: > gates
set +e
(set -e; PREVIEW_RETRY_DISPATCH=$secret update)
rc=$?
set -e
test "$rc" = 1
test -e dispatch-used
test "$(cat gates)" = "$(printf '%s\n' dependencies schema test)"
test "$(cat .webapp-failed-sha)" = "$new"
test "$(git rev-parse HEAD)" = "$old"
: > gates
set +e
(set -e; PREVIEW_RETRY_DISPATCH=$secret update)
rc=$?
set -e
test "$rc" = 0
test ! -s gates
test "$(cat .webapp-failed-sha)" = "$new"
test "$(git rev-parse HEAD)" = "$old"
rm -f dispatch-used gates python-calls authorized-in-gate release-gate
fail_test=1
block_test=1
set +e
PREVIEW_RETRY_DISPATCH=$secret fail_test=1 block_test=1 update >auth.out 2>&1 &
auth_pid=$!
ready=0
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30; do
  if test -e authorized-in-gate; then ready=1; break; fi
  sleep 0.05
done
test "$ready" = 1 || exit 1
(unset PREVIEW_RETRY_DISPATCH; set -e; update >ordinary.out 2>&1) &
ordinary_pid=$!
(set -e; PREVIEW_RETRY_DISPATCH=other-exact update "$new" >other.out 2>&1) &
other_pid=$!
wait "$ordinary_pid"
ordinary_rc=$?
wait "$other_pid"
other_rc=$?
test "$ordinary_rc" = 0 || exit 1
test "$other_rc" = 75 || exit 1
test "$(cat .webapp-failed-sha)" = "$new" || exit 1
test "$(cat gates)" = "$(printf '%s\n' dependencies schema test)" || exit 1
touch release-gate
wait "$auth_pid"
auth_rc=$?
set -e
test "$auth_rc" = 1
test "$(cat .webapp-failed-sha)" = "$new"
test "$(git rev-parse HEAD)" = "$old"
: > gates
set +e
(set -e; PREVIEW_RETRY_DISPATCH=$secret update)
rc=$?
set -e
test "$rc" = 0
test ! -s gates
test "$(cat .webapp-failed-sha)" = "$new"
if grep -q $'\tupdate_ok\t' logs/operations.tsv; then exit 2; fi
'''
    result = subprocess.run(["bash", "-c", program], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_exact_preview_target_accepts_only_canonical_repository_origins(tmp_path):
    text = SCRIPT.read_text()
    function = text[text.index("preview_exact_target() {"):text.index("\nupdate() {")]
    home = tmp_path.resolve()
    checkout = home / "web-app-init-base-env-preview"
    checkout.mkdir()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q"], cwd=checkout, env=env, check=True)
    command = [
        "/bin/bash", "-c",
        function + '\nROOT="$PWD" TRACK_BRANCH=preview WEB=com.layho.basepreview.web '
        'APP_BASE_PREVIEW=1 preview_exact_target "$1"',
        "check", "a" * 40,
    ]

    def configure(*args):
        subprocess.run(["git", "config", "--local", *args], cwd=checkout, env=env, check=True)

    def accepted():
        return subprocess.run(command, cwd=checkout, env=env).returncode == 0

    for origin in ("git@github.com:layho/web-app-init-base-env.git",
                   "https://github.com/layho/web-app-init-base-env.git"):
        configure("remote.origin.url", origin)
        assert accepted()
    configure("remote.origin.url", "http://127.0.0.1:3000/layho/web-app-init-base-env.git")
    assert accepted()
    configure("remote.origin.url", origin)
    configure("--add", "remote.origin.url", origin)
    assert not accepted()
    configure("--unset-all", "remote.origin.url")
    for unsafe in ("https://other.example/layho/web-app-init-base-env.git",
                   "https://github.com/layho/other.git",
                   "https://username@github.com/layho/web-app-init-base-env.git",
                   "https://git.layho.com/layho/web-app-init-base-env.git",
                   "http://127.0.0.1:3000/layho/v080-gitea-contract-test.git",
                   "https://127.0.0.1:3000/layho/web-app-init-base-env.git",
                   "http://127.0.0.1:3000/layho/web-app-init-base-env.git/",
                   "http://layho@127.0.0.1:3000/layho/web-app-init-base-env.git"):
        configure("remote.origin.url", unsafe)
        assert not accepted()
    configure("remote.origin.url", origin)
    configure("url.https://other.example/.insteadOf", "https://github.com/")
    assert not accepted()
