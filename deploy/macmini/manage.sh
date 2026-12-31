#!/bin/bash
# Application deployment and maintenance on macOS.
set -euo pipefail
umask 077
if [[ "$OSTYPE" == darwin* && "$(/usr/bin/id -un)" == _basepreview ]]; then
  # The dedicated Web identity carries a Controller credential. Resolve tools
  # only from the administrator's Preview installation and macOS system paths.
  toolchain=/private/etc/basepreview/toolchain/bin
  protected_toolchain_entry() {
    local entry="$1" ownership owner mode details
    [[ ! -L "$entry" ]] &&
      ownership="$(/usr/bin/stat -f '%u %Lp' "$entry")" &&
      read -r owner mode <<<"$ownership" &&
      [[ "$owner" == 0 && "$mode" =~ ^[0-7]{3,4}$ ]] &&
      (( (8#$mode & 022) == 0 )) &&
      details="$(/bin/ls -lde "$entry")" &&
      [[ "$details" != *$'\n'* ]]
  }
  directory="$toolchain"
  while :; do
    if [[ ! -d "$directory" ]] || ! protected_toolchain_entry "$directory"; then
      echo 'Unsafe dedicated Preview toolchain directory' >&2
      exit 2
    fi
    [[ "$directory" == / ]] && break
    directory="${directory%/*}"
    directory="${directory:-/}"
  done
  for tool in python3 node npm; do
    if [[ ! -f "$toolchain/$tool" || ! -x "$toolchain/$tool" ]] ||
       ! protected_toolchain_entry "$toolchain/$tool"; then
      echo "Missing or unsafe dedicated Preview tool: $tool" >&2
      exit 2
    fi
  done
  export PATH="$toolchain:/usr/bin:/bin:/usr/sbin:/sbin"
  export PIP_REQUIRE_HASHES=1
  readonly PATH PIP_REQUIRE_HASHES
else
  export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
fi
if test -n "${PREVIEW_CODE:-}"; then
  case "$PREVIEW_CODE" in
    /*) test ! -L "$PREVIEW_CODE" || exit 2 ;;
    *) exit 2 ;;
  esac
  ROOT="$(cd "$PREVIEW_CODE" && pwd -P)" || exit 2
else
  ROOT="$(cd "$(dirname "$0")/../.." && pwd -P)"
fi
cd "$ROOT"
LABEL_PREFIX="com.example.webapp"
PORT=18080
TRACK_BRANCH="${TRACK_BRANCH:-main}"
EXPECTED_ORIGIN="https://app.example.com"
check_private_env() {
  local file="$1" mode
  test ! -L "$file" && test -f "$file" && test -O "$file" || return 1
  if [[ "$OSTYPE" == darwin* ]]; then
    mode="$(stat -f '%Lp' "$file")" || return 1
  else
    mode="$(stat -c '%a' "$file")" || return 1
  fi
  test "$mode" = 600 || test "$mode" = 400
}
# Dedicated foundation preview configuration is local, never committed.
if test -e "$ROOT/.base-preview.env" || test -L "$ROOT/.base-preview.env"; then
  check_private_env "$ROOT/.base-preview.env" || { echo 'Unsafe private .base-preview.env' >&2; exit 2; }
  source "$ROOT/.base-preview.env"
  [[ "${BASE_PREVIEW_PORT:-}" =~ ^[0-9]{5}$ ]] &&
    test "$BASE_PREVIEW_PORT" -ge 18000 && test "$BASE_PREVIEW_PORT" -lt 29000 || exit 2
  LABEL_PREFIX="com.layho.basepreview"
  PORT="$BASE_PREVIEW_PORT"
  TRACK_BRANCH=preview
  export APP_BASE_PREVIEW=1
  EXPECTED_ORIGIN="https://base.layho.com"
  export VITE_BASE_PREVIEW=1
fi
if test -n "${APP_INIT_PORT:-}"; then
  test "${TRACK_BRANCH:-main}" = preview && test "${APP_BASE_PREVIEW:-0}" != 1 &&
    [[ "$APP_INIT_PORT" =~ ^[0-9]{5}$ ]] &&
    test "$APP_INIT_PORT" -ge 18000 && test "$APP_INIT_PORT" -lt 29000 || {
      echo 'Unsafe application Preview port' >&2
      exit 2
    }
  PORT="$APP_INIT_PORT"
  LABEL_PREFIX="$LABEL_PREFIX.preview"
fi
expected_origin="$EXPECTED_ORIGIN"
if test "$TRACK_BRANCH" = preview && test "${APP_BASE_PREVIEW:-0}" != 1; then
  expected_origin="https://pre-app.example.com"
fi
AGENT_DIR="$HOME/Library/LaunchAgents"
if test -n "${APP_ACCEPTANCE_ID:-}"; then
  [[ "$APP_ACCEPTANCE_ID" =~ ^[a-zA-Z0-9_]+$ ]] || exit 2
  [[ "${APP_ACCEPTANCE_PORT:-}" =~ ^[0-9]{5}$ ]] &&
    test "$APP_ACCEPTANCE_PORT" -ge 18000 &&
    test "$APP_ACCEPTANCE_PORT" -le 18999 || exit 2
  LABEL_PREFIX="$LABEL_PREFIX.acceptance.$APP_ACCEPTANCE_ID"
  PORT="$APP_ACCEPTANCE_PORT"
  AGENT_DIR="$ROOT/.webapp-acceptance-agents"
fi
WEB="$LABEL_PREFIX.web"
UPDATER="$LABEL_PREFIX.updater"
FEEDBACK="$LABEL_PREFIX.feedback"
LOCK="$ROOT/.webapp-deploy.lock"
mkdir -p "$ROOT/logs"
PREVIEW_EVIDENCE_LOG=""
if test "${TRACK_BRANCH:-}" = preview; then
  PREVIEW_EVIDENCE_LOG="$(python3 "$ROOT/app/preview_macci_target.py" --print-evidence-log "$ROOT" 2>/dev/null || true)"
  if test -z "$PREVIEW_EVIDENCE_LOG"; then
    echo "$(date '+%F %T') [web-app] trusted MacCI evidence channel is not configured; cross-UID receipts are unavailable" >&2
  fi
fi
record_operation() {
  local code="$1" sha="$2" stamp detail="${3:-}" line
  [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || return 0
  stamp="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  if test -n "$detail"; then
    line="$(printf '%s\t%s\t%s\t%s' "$stamp" "$code" "$sha" "$detail")"
  else
    line="$(printf '%s\t%s\t%s' "$stamp" "$code" "$sha")"
  fi
  printf '%s\n' "$line" >> logs/operations.tsv || log "Could not write operation record: $code"
  if test "${TRACK_BRANCH:-}" = preview && test -n "$PREVIEW_EVIDENCE_LOG"; then
    printf '%s\n' "$line" >> "$PREVIEW_EVIDENCE_LOG" ||
      log "Could not write trusted MacCI evidence event: $code"
  fi
}
log() { echo "$(date '+%F %T') [web-app] $*"; }
load_env() {
  local env_root="$ROOT"
  if test -n "${PREVIEW_RUNTIME:-}"; then
    env_root="$PREVIEW_RUNTIME"
  fi
  check_private_env "$env_root/.env" || { log 'Missing or unsafe private .env'; exit 1; }
  set -a; source "$env_root/.env"; set +a
  # Only the foundation host opts into the shared privileged credential.
  # Downstream application web services retain their repository-scoped tokens.
  if test "${APP_BASE_PREVIEW:-}" = 1 && test -e "$HOME/.local/share/macmini-github"; then
    local shared_dir="$HOME/.local/share/macmini-github"
    local shared="$shared_dir/github-token"
    if test -e "$shared" || test -L "$shared"; then
      test ! -L "$shared_dir" && test -d "$shared_dir" &&
        test "$(stat -f '%u:%Lp' "$shared_dir")" = "$(id -u):700" &&
        test ! -L "$shared" && test -f "$shared" &&
        test "$(stat -f '%u:%Lp' "$shared")" = "$(id -u):600" ||
        { log 'Unsafe shared GitHub credential'; exit 1; }
      APP_GITHUB_TOKEN="$(cat "$shared")"
      [[ "$APP_GITHUB_TOKEN" =~ ^[A-Za-z0-9_-]{20,300}$ ]] ||
        { log 'Invalid shared GitHub credential'; exit 1; }
      export APP_GITHUB_TOKEN
    fi
  fi
  # Single-token mode is opt-in and overrides legacy names in the process
  # environment. No credentials are printed, copied into plists, or committed.
  if test -n "${APP_GITHUB_TOKEN:-}"; then
    export APP_GITHUB_PR_TOKEN="$APP_GITHUB_TOKEN"
    export APP_GITHUB_FEEDBACK_TOKEN="$APP_GITHUB_TOKEN"
  fi
  local proxy
  proxy="$(git config --local --get http.proxy || true)"
  if test -n "$proxy"; then
    export BASE_GITHUB_PROXY="${BASE_GITHUB_PROXY:-$proxy}"
    export https_proxy="$proxy" HTTPS_PROXY="$proxy" http_proxy="$proxy" HTTP_PROXY="$proxy"
    export no_proxy="localhost,127.0.0.1,::1" NO_PROXY="localhost,127.0.0.1,::1"
  fi
  # python.org framework builds look for a CA file they do not ship. Point them
  # at the system bundle. Refuse a symlink so this cannot redirect trust.
  if test -z "${SSL_CERT_FILE:-}" && test ! -L /etc/ssl/cert.pem && test -f /etc/ssl/cert.pem; then
    export SSL_CERT_FILE=/etc/ssl/cert.pem
  fi
  APP_ALLOW_BOOTSTRAP_LOCK="${APP_ALLOW_BOOTSTRAP_LOCK:-false}"
  APP_GITHUB_FEEDBACK_TOKEN="${APP_GITHUB_FEEDBACK_TOKEN:-}"
  test "$APP_PUBLIC_ORIGIN" = "$expected_origin" || { log 'Wrong origin'; exit 1; }
  test "$APP_COOKIE_SECURE" = "true" || { log 'Secure cookie required'; exit 1; }
  test "$APP_ALLOW_LOCAL_DEV" = "false" || { log 'Dev mode forbidden'; exit 1; }
  test -n "$APP_ADMIN_PASSWORD_HASH" || { log 'Password hash missing'; exit 1; }
  case "$DATABASE_URL" in postgresql+psycopg://*) ;; *) log 'PostgreSQL required'; exit 1;; esac
}
assert_main() {
  test "$(git branch --show-current)" = "${TRACK_BRANCH:-main}" || { log "Required branch: ${TRACK_BRANCH:-main}"; exit 1; }
  test -z "$(git status --porcelain --untracked-files=no)" || { log 'Tracked file modifications'; exit 1; }
}
replace_path_entry() {
  python3 -c 'import os,sys; os.replace(sys.argv[1],sys.argv[2])' "$1" "$2"
}
dependencies() {
  local python_version fingerprint env_root candidate relative python current_target link
  python_version="$(python3 --version 2>&1 | awk '{print $2}')" || return 1
  fingerprint="$(shasum -a 256 requirements.txt | awk '{print $1}')" || return 1
  fingerprint="${python_version}-${fingerprint}"
  env_root="$ROOT/.venvs"
  mkdir -p "$env_root" || return 1
  if test -x .venv/bin/python &&
     test "$(cat .venv/.requirements-fingerprint 2>/dev/null || true)" = "$fingerprint" &&
     .venv/bin/python -c 'import PIL, fastapi, sqlalchemy, uvicorn; from app import main' >/dev/null 2>&1 &&
     test -x .venv/bin/uvicorn; then
    return 0
  fi
  test ! -e .venv.previous && test ! -L .venv.previous || {
    log 'Previous Python environment backup exists; inspect before rebuilding'; return 1;
  }
  candidate="$env_root/$fingerprint-$$"
  relative=".venvs/${fingerprint}-$$"
  test ! -e "$candidate" || { log 'Incomplete Python environment path already exists'; return 1; }
  python3 -m venv "$candidate" || { rm -rf "$candidate"; return 1; }
  python="$candidate/bin/python"
  if ! "$python" -m pip install --disable-pip-version-check -r requirements.txt ||
     ! "$python" -c 'import PIL, fastapi, sqlalchemy, uvicorn; from app import main' ||
     ! "$python" -m scripts.apply_migrations --help >/dev/null 2>&1 ||
     ! test -x "$candidate/bin/uvicorn"; then
    rm -rf "$candidate"
    return 1
  fi
  printf '%s\n' "$fingerprint" > "$candidate/.requirements-fingerprint" || {
    rm -rf "$candidate"; return 1;
  }
  if test -L .venv; then
    current_target="$(readlink .venv)" || { rm -rf "$candidate"; return 1; }
    ln -s "$current_target" .venv.previous || { rm -rf "$candidate"; return 1; }
  elif test -e .venv; then
    mv .venv .venv.previous || { rm -rf "$candidate"; return 1; }
  fi
  link=".venv.next.$$"
  ln -s "$relative" "$link" || {
    if test -L .venv && test -L .venv.previous; then rm -f .venv.previous || return 1
    elif test ! -e .venv && { test -e .venv.previous || test -L .venv.previous; }; then mv .venv.previous .venv || return 1
    fi
    rm -rf "$candidate"
    return 1
  }
  if test -L .venv; then
    replace_path_entry "$link" .venv || {
      rm -f "$link"
      rm -f .venv.previous || return 1
      rm -rf "$candidate"
      return 1
    }
  elif ! replace_path_entry "$link" .venv; then
    rm -f "$link"
    if test -e .venv.previous || test -L .venv.previous; then mv .venv.previous .venv || return 1; fi
    rm -rf "$candidate"
    return 1
  fi
}
restore_dependencies() {
  if test -e .venv.previous || test -L .venv.previous; then
    if test -L .venv && test -L .venv.previous; then
      replace_path_entry .venv.previous .venv || return 1
    else
      if test -L .venv || test -e .venv; then rm -rf .venv || return 1; fi
      mv .venv.previous .venv || return 1
    fi
    # Rollback must restore the exact prior environment, including legacy
    # directories without a fingerprint. Re-running dependencies here may try
    # to recreate the just-built candidate at the same fingerprint path.
    return 0
  fi
  dependencies
}
commit_dependencies() {
  if test -L .venv.previous; then
    rm -f .venv.previous || return 1
  elif test -e .venv.previous; then
    mv .venv.previous ".venvs/legacy-$$" || return 1
  fi
}
check_schema() { .venv/bin/python -m scripts.apply_migrations --check; }
test_app() {
  # Never inherit application secrets or production database settings into tests.
  local sha output rc=0
  sha="$(git rev-parse HEAD)" || return 1
  output="$(mktemp "$ROOT/logs/.test-output.XXXXXX")" || return 1
  chmod 600 "$output" || { rm -f "$output"; return 1; }
  # Test the immutable Git tree outside the live checkout and deployment lock.
  # Darwin's /tmp symlink and the live checkout's lock invalidate isolation tests.
  local temp_base test_root
  if [[ "$OSTYPE" == darwin* ]]; then
    temp_base="$(getconf DARWIN_USER_TEMP_DIR)" || { rm -f "$output"; return 1; }
  else
    temp_base="${TMPDIR:-/tmp}"
  fi
  temp_base="$(cd "$temp_base" && pwd -P)" || { rm -f "$output"; return 1; }
  test_root="$(mktemp -d "$temp_base/webapp-test.XXXXXX")" || { rm -f "$output"; return 1; }
  if ! git archive "$sha" | tar -xf - -C "$test_root"; then
    rm -rf "$test_root"; rm -f "$output"; return 1
  fi
  (cd "$test_root" && env -i PATH="$PATH" HOME="$HOME" LANG=C.UTF-8 TMPDIR="$temp_base" DATABASE_URL=sqlite:///:memory: PYTHONDONTWRITEBYTECODE=1 \
    "$ROOT/.venv/bin/python" -m pytest -q --tb=no) >"$output" 2>&1 || rc=$?
  rm -rf "$test_root" || { rm -f "$output"; return 1; }
  # Export only fixed-schema test identities, not traceback, assertion values or raw output.
  .venv/bin/python -I -c '
import re,sys
from pathlib import Path
raw=Path(sys.argv[1]).read_text(errors="replace")
for line in raw.splitlines():
    m=re.match(r"(?:FAILED|ERROR) (tests/[A-Za-z0-9_/]{1,120}\.py)::([A-Za-z_][A-Za-z0-9_]{0,79})(?:::(?P<method>[A-Za-z_][A-Za-z0-9_]{0,79}))?(?:\[.*)?",line)
    if m:
        print(m[1]+"::"+m[2]+("::"+m["method"] if m["method"] else ""))
        continue
    m=re.fullmatch(r"ERROR collecting (tests/[A-Za-z0-9_/]{1,120}\.py)",line)
    if m:
        print(m[1]+"::collection")
' "$output" > "$output.safe" || { rm -f "$output" "$output.safe"; return 1; }
  if test "$rc" != 0; then
    local identity
    local -i identities=0
    while IFS= read -r identity; do
      record_operation host_test_case_failed "$sha" "$identity"
      identities+=1
    done < "$output.safe"
    if test "$identities" = 0; then
      # A run that dies without a parseable test identity (killed, OOM,
      # usage/internal error) must still yield a diagnosable reason instead of
      # an empty failures list. The class is derived from the exit status only.
      local class=unknown
      case "$rc" in
        1) class=test_failure ;;
        2) class=interrupt ;;
        3) class=internal ;;
        4) class=usage ;;
        5) class=no_tests ;;
        124|125) class=timeout ;;
        126|127) class=launch ;;
        137) class=killed ;;
        *) test "$rc" -gt 128 && class=signal || true ;;
      esac
      record_operation host_test_runner_failed "$sha" "$class"
      log "Host pytest runner failed (exit $rc, class $class); no test identity was produced"
    else
      log "Host pytest failed (exit $rc); see structured test identities"
    fi
  fi
  rm -f "$output" "$output.safe"
  test "$rc" = 0 || return "$rc"
  env -i PATH="$PATH" HOME="$HOME" LANG=C.UTF-8 .venv/bin/python -m compileall -q app
}
build() {
  command -v npm >/dev/null || return 1
  node -e 'let [a,b]=process.versions.node.split(".").map(Number);process.exit(((a===20&&b>=19)||(a===22&&b>=12)||a>=24)?0:1)' || return 1
  if test -s frontend/package-lock.json; then
    npm --prefix frontend ci --no-audit --no-fund || return 1
  elif test "$APP_ALLOW_BOOTSTRAP_LOCK" = "true"; then
    npm --prefix frontend install --no-audit --no-fund || return 1
  else
    log 'Reviewed frontend/package-lock.json required'; return 1
  fi
  rm -rf frontend/dist.next || return 1
  local build_output build_rc=0 sha
  sha="$(git rev-parse HEAD)" || return 1
  build_output="$(mktemp "$ROOT/logs/.build-output.XXXXXX")" || return 1
  chmod 600 "$build_output" || { rm -f "$build_output"; return 1; }
  (cd frontend && VITE_BUILD_SHA="$sha" npm run build -- --outDir dist.next) >"$build_output" 2>&1 || build_rc=$?
  if test "$build_rc" != 0; then
    local location
    while IFS= read -r location; do
      record_operation frontend_compile_failed "$sha" "$location"
    done < <(.venv/bin/python -I -c '
import re,sys
from pathlib import Path
for line in Path(sys.argv[1]).read_text(errors="replace").splitlines():
    m=re.match(r"((?:frontend/)?(?:src|tests)/[A-Za-z0-9_./-]{1,180}\.(?:tsx?|jsx?|mjs|css)\([0-9]{1,7},[0-9]{1,7}\): TS[0-9]{4,5})(?:\s|:|$)",line)
    if m:
        print(m[1])
' "$build_output")
  fi
  rm -f "$build_output"
  test "$build_rc" = 0 || return "$build_rc"
  printf "%s\\n" "$(git rev-parse HEAD)" > frontend/dist.next/build-sha.txt || return 1
  test -s frontend/dist.next/index.html
}
health_once() {
  local expected="$1"
  curl --noproxy '*' -fsS --max-time 3 "http://127.0.0.1:$PORT/api/version" |
  .venv/bin/python -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get("running_sha")==sys.argv[1] else 1)' "$expected" 2>/dev/null &&
  curl --noproxy '*' -fsS --max-time 3 "http://127.0.0.1:$PORT/api/health" |
  .venv/bin/python -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get("status")=="ok" else 1)' 2>/dev/null &&
  curl --noproxy '*' -fsS --max-time 3 "http://127.0.0.1:$PORT/" | grep -q '/assets/' &&
  { if git show "$expected:deploy/macmini/manage.sh" | grep -q VITE_BUILD_SHA; then
      test "$(curl --noproxy '*' -fsS --max-time 3 "http://127.0.0.1:$PORT/build-sha.txt")" = "$expected"
    else
      test ! -f frontend/dist/build-sha.txt || test "$(curl --noproxy '*' -fsS --max-time 3 "http://127.0.0.1:$PORT/build-sha.txt")" = "$expected"
    fi; } &&
  test "$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:$PORT/api/v1/feedback")" = "401" &&
  test "$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:$PORT/api/session")" = "401"
}
health() {
  local expected="$1" i
  for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    if health_once "$expected"; then return 0; fi
    sleep 2
  done
  log "Health check failed for $expected on port $PORT"
  return 1
}
serve() {
  load_env
  export APP_RUNNING_SHA="$(git rev-parse HEAD)"
  if test "${APP_INIT_SYSTEM_SERVICE:-}" = "1"; then
    export APP_INIT_UPDATE_SIGNAL=1
  else
    export APP_UPDATER_TARGET="gui/$(id -u)/$UPDATER"
  fi
  check_schema || { local rc=$?; record_operation schema_check_failed "$APP_RUNNING_SHA"; return "$rc"; }
  if ! test -s frontend/dist/index.html; then
    record_operation frontend_missing "$APP_RUNNING_SHA"
    log 'Missing built frontend'
    return 1
  fi
  if test "${TRACK_BRANCH:-main}" = preview; then
    if ! .venv/bin/python -c 'import socket,sys; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(("127.0.0.1",int(sys.argv[1]))); s.close()' "$PORT"; then
      record_operation port_conflict "$APP_RUNNING_SHA"
      log "Port $PORT unavailable; refusing preview startup"
      return 1
    fi
  fi
  record_operation startup_ok "$APP_RUNNING_SHA"
  log "Startup checks passed for $APP_RUNNING_SHA"
  if test "${APP_INIT_SYSTEM_SERVICE:-}" = "1"; then
    printf '%s\n' "$$" > logs/web.pid
  fi
  exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "$PORT" --workers 1 --timeout-graceful-shutdown 5 --forwarded-allow-ips 127.0.0.1
}
agents() {
  export APP_AGENT_ROOT="$ROOT" APP_AGENT_DIR="$AGENT_DIR" APP_AGENT_PREFIX="$LABEL_PREFIX"
  .venv/bin/python - <<'PY'
import os, plistlib
from pathlib import Path
root=Path(os.environ["APP_AGENT_ROOT"])
dest=Path(os.environ["APP_AGENT_DIR"])
prefix=os.environ["APP_AGENT_PREFIX"]
acceptance=os.environ.get("APP_ACCEPTANCE_ID")
dest.mkdir(parents=True,exist_ok=True)
for label,cmd,extra in (
    (prefix+".web","serve",{"KeepAlive":{"SuccessfulExit":False}}),
    (prefix+".updater","update",{"StartInterval":300}),
    (prefix+".feedback","feedback",{"StartInterval":60})):
    p=dest/(label+".plist")
    spec={"Label":label,"RunAtLoad":True,"WorkingDirectory":str(root),
          "ProgramArguments":["/bin/bash",str(root/"deploy/macmini/manage.sh"),cmd],
          "StandardOutPath":str(root/"logs"/(cmd+".out.log")),
          "StandardErrorPath":str(root/"logs"/(cmd+".err.log")),**extra}
    if acceptance:
        spec["EnvironmentVariables"] = {
            "APP_ACCEPTANCE_ID": acceptance,
            "APP_ACCEPTANCE_PORT": os.environ["APP_ACCEPTANCE_PORT"],
        }
        if cmd != "serve":
            spec.pop("StartInterval")
            spec["RunAtLoad"] = False
    with p.open("wb") as f: plistlib.dump(spec,f)
    p.chmod(0o600)
PY
  local label
  for label in "$WEB" "$UPDATER" "$FEEDBACK"; do
    launchctl bootout "gui/$(id -u)/$label" >/dev/null 2>&1 || true
    launchctl bootstrap "gui/$(id -u)" "$AGENT_DIR/$label.plist" || return 1
  done
}
install() {
  assert_main; load_env
  if test -d frontend/dist.previous; then
    log 'Previous asset backup exists; inspect before reinstall'; exit 1
  fi
  test ! -e .venv.previous && test ! -L .venv.previous || {
    log 'Previous Python environment backup exists; inspect before reinstall'; exit 1;
  }
  if ! dependencies || ! check_schema || ! test_app || ! build; then
    restore_dependencies || log 'Python environment restore failed after install preflight'
    exit 1
  fi
  # Reinstall must not nest dist.next inside an existing dist directory.
  # Preserve previous assets until the replacement has passed health checks.
  if test -d frontend/dist; then mv frontend/dist frontend/dist.previous || { restore_dependencies || true; exit 1; }; fi
  mv frontend/dist.next frontend/dist || {
    if test -d frontend/dist.previous; then mv frontend/dist.previous frontend/dist || true; fi
    restore_dependencies || true
    exit 1
  }
  if ! agents || ! health "$(git rev-parse HEAD)"; then
    record_operation install_failed "$(git rev-parse HEAD)"
    log 'Install health failed; restoring previous frontend assets'
    rm -rf frontend/dist
    if test -d frontend/dist.previous; then mv frontend/dist.previous frontend/dist; fi
    restore_dependencies || log 'Python environment restore failed after install health check'
    launchctl kickstart -k "gui/$(id -u)/$WEB" || true
    exit 1
  fi
  commit_dependencies || { log 'Could not finalize Python environment backup'; exit 1; }
  rm -rf frontend/dist.previous
  record_operation install_ok "$(git rev-parse HEAD)"
  log "Installed $(git rev-parse HEAD)"
}
feedback() {
  load_env
  local result rc=0 tasks_rc=0
  if test -n "$APP_GITHUB_FEEDBACK_TOKEN"; then
    .venv/bin/python -m scripts.sync_development_tasks --active || log "Active PR sync failed"
  fi
  # Task refresh must run even if feedback submission fails. Both use the
  # server-only GitHub token; without it, retain the previous task snapshot.
  if test -n "$APP_GITHUB_FEEDBACK_TOKEN"; then
    result="$(.venv/bin/python -m scripts.sync_feedback)" || rc=$?
    if test -n "$result"; then printf '%s\n' "$result"; fi
    if test "$rc" -ne 0; then
      record_operation feedback_failed "$(git rev-parse HEAD)"
    elif [[ "$result" == *"Synced feedback "* ]]; then
      record_operation feedback_ok "$(git rev-parse HEAD)"
    fi
  fi
  if test -n "$APP_GITHUB_FEEDBACK_TOKEN"; then
    .venv/bin/python -m scripts.sync_development_tasks || tasks_rc=$?
  else
    log 'GitHub token absent; task snapshot remains stale'
  fi
  if test "$tasks_rc" -ne 0; then
    log 'Development task sync did not complete'
  fi
  if test "$rc" -ne 0; then return "$rc"; fi
  return "$tasks_rc"
}
restart_web() {
  if [[ "$OSTYPE" == linux* ]] && test "${TRACK_BRANCH:-}" = preview; then
    test "$WEB" = com.layho.basepreview.web &&
      test "$( /usr/bin/systemctl show basepreview-web.service --property=WorkingDirectory --value)" = "$ROOT" ||
      return 1
    /usr/bin/systemctl --no-ask-password restart basepreview-web.service
    return
  fi
  if test "${APP_INIT_SYSTEM_SERVICE:-}" != "1"; then
    launchctl kickstart -k "gui/$(id -u)/$WEB"
    return
  fi
  # Use the exact launchd job, never the stale web.pid file. Capture the
  # original process identity so escalation cannot target a replacement.
  local job pid process cwd started owner attempt observed
  job="$(launchctl print "system/$WEB" 2>/dev/null)" || {
    log "Web job is not accessible: system/$WEB"; return 1;
  }
  pid="$(printf '%s\n' "$job" | awk '$1 == "pid" && $2 == "=" {print $3; exit}')"
  if test -z "$pid"; then
    log "Web job has no PID; waiting for launchd KeepAlive"
    return 0
  fi
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
  process="$(ps -p "$pid" -o command=)" || {
    log 'Web process exited during restart; waiting for launchd'; return 0;
  }
  [[ "$process" == *"uvicorn app.main:app --host 127.0.0.1 --port $PORT --workers 1"* ]] || {
    log 'Web job is starting or process identity differs; no signal sent'; return 1;
  }
  cwd="$(lsof -nP -a -p "$pid" -d cwd -Fn | sed -n 's/^n//p')" || return 1
  test "$cwd" = "$ROOT" || {
    log 'Web PID working directory mismatch; refusing signal'; return 1;
  }
  started="$(ps -p "$pid" -o lstart=)" || return 1
  owner="$(ps -p "$pid" -o uid= | tr -d '[:space:]')" || return 1
  test -n "$started" && test "$owner" = "$(id -u)" || return 1
  kill -TERM "$pid" || { log 'Web signal failed; checking health'; return 1; }
  # Existing versions may lack Uvicorn's graceful shutdown deadline. Give
  # them a bounded grace period, then revalidate every identity attribute.
  for attempt in 1 2 3 4 5 6 7 8 9 10; do
    sleep 1
    job="$(launchctl print "system/$WEB" 2>/dev/null)" || return 1
    observed="$(printf '%s\n' "$job" | awk '$1 == "pid" && $2 == "=" {print $3; exit}')"
    test "$observed" = "$pid" || return 0
    kill -0 "$pid" 2>/dev/null || return 0
  done
  test "$(ps -p "$pid" -o lstart=)" = "$started" || return 0
  test "$(ps -p "$pid" -o uid= | tr -d '[:space:]')" = "$owner" || return 1
  test "$(ps -p "$pid" -o command=)" = "$process" || return 1
  test "$(lsof -nP -a -p "$pid" -d cwd -Fn | sed -n 's/^n//p')" = "$ROOT" || return 1
  job="$(launchctl print "system/$WEB" 2>/dev/null)" || return 1
  observed="$(printf '%s\n' "$job" | awk '$1 == "pid" && $2 == "=" {print $3; exit}')"
  test "$observed" = "$pid" || return 0
  log "Graceful shutdown exceeded 10 seconds for verified $WEB; escalating to SIGKILL"
  kill -KILL "$pid" || { log 'Escalation failed; checking health'; return 1; }
}
rollback() {
  local old="$1" bad="$2" restored=1
  if test "${3:-hold}" = "hold"; then
    printf '%s\n' "$bad" > .webapp-failed-sha
  fi
  if test -d frontend/dist.previous; then
    rm -rf frontend/dist || restored=0
    mv frontend/dist.previous frontend/dist || restored=0
  fi
  rm -rf frontend/dist.next || restored=0
  git reset --hard "$old" || restored=0
  restore_dependencies || restored=0
  if test "${3:-hold}" = "hold"; then record_operation rollback "$bad"; fi
  # A failure before restart may leave the previous service healthy.
  # Do not stop that process unnecessarily. Otherwise wait for launchd.
  if test "$restored" = 1 && { health_once "$old" || { restart_web || log 'Rollback restart request failed'; health "$old"; }; }; then
    record_operation rollback_ok "$old"
    log "ROLLBACK_OK $old; held candidate $bad"
    return 0
  fi
  printf '%s\n' "$bad" > .webapp-failed-sha
  record_operation rollback_failed "$bad"
  log "ROLLBACK_FAILED $old; inspect system/$WEB and health; manual recovery required"
  return 1
}
# Classify the captured error without ever writing raw Git stderr to the UI.
fetch_reason() {
  local message
  message="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  case "$message" in
    *"proxy"*|*"connect tunnel"*) echo proxy;;
    *"permission denied"*|*"authentication failed"*|*"could not read username"*|*"host key verification failed"*) echo authentication;;
    *"repository not found"*|*"access denied"*|*"403"*|*"401"*) echo repository_access;;
    *"could not resolve"*|*"name or service not known"*) echo dns;;
    *"timed out"*|*"timeout"*) echo timeout;;
    *"connection reset"*|*"connection refused"*|*"failed to connect"*|*"network is unreachable"*|*"remote end hung up"*|*"early eof"*|*"502"*|*"503"*|*"504"*) echo network;;
    *) echo unknown;;
  esac
}
# Askpass reads the dedicated UID's token file. The token never enters argv or this script.
prepare_gitea_fetch() {
  local token_file="$HOME/.config/v080-gitea/token" mode
  test ! -L "$HOME/.config" && test -d "$HOME/.config" &&
    test ! -L "$HOME/.config/v080-gitea" && test -d "$HOME/.config/v080-gitea" &&
    test ! -L "$token_file" && test -f "$token_file" && test -O "$token_file" || return 1
  if [[ "$OSTYPE" == darwin* ]]; then
    mode="$(stat -f '%Lp' "$token_file")" || return 1
  else
    mode="$(stat -c '%a' "$token_file")" || return 1
  fi
  case "$mode" in 600|400) ;; *) return 1 ;; esac
  awk 'NR==1 && length($0)<=300 && $0 ~ /^[A-Za-z0-9_-]+$/ { good=1; next } { bad=1 } END { exit (good && !bad) ? 0 : 1 }' \
    "$token_file" || return 1
  askpass_dir="$(mktemp -d "${TMPDIR:-/tmp}/webapp-askpass.XXXXXX")" || return 1
  chmod 700 "$askpass_dir" || return 1
  askpass="$askpass_dir/askpass"
  cat > "$askpass" << 'EOF'
#!/bin/sh
case ${1-} in
*[Uu]sername*) printf '%s\n' layho ;;
*) /bin/cat "$WEBAPP_GITEA_TOKEN" ;;
esac
EOF
  chmod 700 "$askpass" || return 1
  WEBAPP_GITEA_TOKEN="$token_file"
}
clear_gitea_askpass() {
  if test -n "${askpass_dir:-}"; then
    rm -rf "$askpass_dir"
    askpass_dir=
  fi
}
fetch_with_retry() {
  local attempt=1 err reason rc=1 origin proxy ssh_command bypass="${no_proxy:-${NO_PROXY:-}}"
  local askpass="" askpass_dir="" WEBAPP_GITEA_TOKEN=""
  origin="$(git config --local --get remote.origin.url)"
  ssh_command='ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=10 -o ServerAliveCountMax=2'
  local transport=(-c http.lowSpeedLimit=1 -c http.lowSpeedTime=20)
  # Generated apps use their own repository and existing path-scoped credentials.
  local app_repo="example/web-app" app_base="${APP_FORGE_BASE_URL:-}"
  if test "${TRACK_BRANCH:-}" = preview && test "${APP_BASE_PREVIEW:-0}" != 1; then
    case "${APP_FORGE_PROVIDER:-github}" in
      gitea)
        if [[ ! "$app_base" =~ ^http://127[.]0[.]0[.]1:[0-9]{1,5}/api/v1$ ]] ||
           test "$origin" != "${app_base%/api/v1}/$app_repo.git"; then
          UPDATE_DETAIL=repository_access
          log 'Application Preview origin mismatch'
          return 1
        fi
        transport+=(-c http.proxy= -c http.followRedirects=false -c credential.useHttpPath=true)
        bypass='localhost,127.0.0.1,::1'
        ;;
      github)
        if test "$origin" != "https://github.com/$app_repo.git" &&
           test "$origin" != "git@github.com:$app_repo.git"; then
          UPDATE_DETAIL=repository_access
          log 'Application Preview origin mismatch'
          return 1
        fi
        ;;
      *) UPDATE_DETAIL=repository_access; return 1 ;;
    esac
  elif test "${TRACK_BRANCH:-}" = preview; then
    case "$origin" in
      git@github.com:layho/web-app-init-base-env.git|https://github.com/layho/web-app-init-base-env.git|http://127.0.0.1:3000/layho/web-app-init-base-env.git) ;;
      *)
        UPDATE_DETAIL=repository_access
        log 'Preview origin is not the canonical repository'
        return 1
        ;;
    esac
  fi
  case "$origin" in
    https://github.com/*|git@github.com:*)
      proxy="$(git config --local --get http.proxy || true)"
      proxy="${BASE_GITHUB_PROXY-${proxy:-http://127.0.0.1:7897}}"
      if [[ ! "$proxy" =~ ^http://([A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\]):[0-9]{1,5}$ ]]; then
        UPDATE_DETAIL=proxy
        log 'GitHub proxy configuration is invalid'
        return 1
      fi
      transport+=(-c "http.proxy=$proxy" -c http.version=HTTP/1.1)
      bypass='localhost,127.0.0.1,::1'
      ssh_command="$ssh_command -o HostName=ssh.github.com -o Port=443 -o 'ProxyCommand=/usr/bin/nc -X connect -x ${proxy#http://} %h %p'"
      ;;
    http://127.0.0.1:3000/layho/web-app-init-base-env.git)
      prepare_gitea_fetch || {
        clear_gitea_askpass
        UPDATE_DETAIL=authentication
        log 'Gitea credential is missing or unsafe'
        return 1
      }
      transport+=(-c http.proxy= -c http.followRedirects=false -c credential.helper=)
      bypass='localhost,127.0.0.1,::1'
      ;;
  esac
  while test "$attempt" -le 3; do
    if test -n "$askpass"; then
      if err="$(GIT_TERMINAL_PROMPT=0 GIT_ASKPASS="$askpass" WEBAPP_GITEA_TOKEN="$WEBAPP_GITEA_TOKEN" \
          http_proxy= https_proxy= HTTP_PROXY= HTTPS_PROXY= ALL_PROXY= all_proxy= \
          no_proxy="$bypass" NO_PROXY="$bypass" \
          git "${transport[@]}" fetch --quiet origin "${TRACK_BRANCH:-main}" 2>&1)"; then
        clear_gitea_askpass
        return 0
      else
        rc=$?
      fi
    elif err="$(GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="$ssh_command" no_proxy="$bypass" NO_PROXY="$bypass" git "${transport[@]}" fetch --quiet origin "${TRACK_BRANCH:-main}" 2>&1)"; then
      return 0
    else
      rc=$?
    fi
    reason="$(fetch_reason "$err")"
    UPDATE_DETAIL="$reason"
    log "Git fetch attempt $attempt/3 failed: $reason"
    case "$reason" in authentication|repository_access) clear_gitea_askpass; return "$rc";; esac
    if test "$attempt" -lt 3; then
      record_operation update_fetch_retry "$UPDATE_SHA" "$reason"
      sleep "$((attempt * 2))"
    fi
    attempt=$((attempt + 1))
  done
  clear_gitea_askpass
  return "$rc"
}
finish_update() {
  local rc="$1"
  # An empty failure name means the branch already recorded its own outcome.
  if test "$rc" != 0 && test -n "${UPDATE_FAILURE:-}"; then
    record_operation "$UPDATE_FAILURE" "$UPDATE_SHA" "${UPDATE_DETAIL:-}"
  fi
  rmdir "$LOCK" 2>/dev/null || true
}
control_journal() {
  local adapter="$ROOT/deploy/macmini/control_journal_adapter.sh"
  test -x "$adapter" || { echo "BLOCKED: control journal adapter is missing" >&2; return 2; }
  V060_JOINT_CALLER=manage.sh "$adapter" "${1:-status}"
}
# Only the child that received this approval's dispatch token can consume the
# lease. Any other update leaves the held SHA in place.
preview_module() {
  if test -n "${PREVIEW_RUNTIME:-}"; then
    (cd "$ROOT" && python3 -m deploy.hostops.preview_execute "$@")
  else
    python3 -m deploy.hostops.preview_execute "$@"
  fi
}
retry_authorized() {
  test -n "${PREVIEW_RETRY_DISPATCH:-}" || return 1
  preview_module verify-retry "$1"
}
preview_exact_target() {
  local expected="$1" origin checkout="$ROOT"
  if test -n "${PREVIEW_RUNTIME:-}"; then
    checkout="$PREVIEW_RUNTIME"
    test "$ROOT" != "$checkout" || return 1
  fi
  [[ "$expected" =~ ^[0-9a-f]{40}$ ]] &&
    test "${TRACK_BRANCH:-}" = preview &&
    test "${WEB:-}" = com.layho.basepreview.web &&
    test "${APP_BASE_PREVIEW:-}" = 1 &&
    test "$checkout" = "$HOME/web-app-init-base-env-preview" &&
    test ! -L "$HOME/web-app-init-base-env-preview" || return 1
  origin="$(git -C "$checkout" config --local --get-all remote.origin.url)" || return 1
  case "$origin" in
    git@github.com:layho/web-app-init-base-env.git|https://github.com/layho/web-app-init-base-env.git|http://127.0.0.1:3000/layho/web-app-init-base-env.git)
      test "$(git -C "$checkout" remote get-url origin)" = "$origin"
      ;;
    *) return 1 ;;
  esac
}
update() {
  local old new expected="${1:-}" fault="${2:-}"
  if [ "${V060_JOINT_EXECUTE:-}" = "isolated" ]; then
    test -z "$expected$fault" || return 2
    control_journal record
    log "isolated control journal recorded; refusing host service switch"
    exit 0
  fi
  if test -n "$fault"; then
    test "$fault" = --reject-healthy-switch &&
      preview_exact_target "$expected" &&
      preview_module verify-fault "$expected" ||
      { log 'Preview fault approval is missing or invalid'; return 2; }
  fi
  if [[ "$OSTYPE" == linux* ]] && test "${TRACK_BRANCH:-}" = preview && test -z "$expected"; then
    log 'Linux Preview writes require an exact deployment target'
    return 2
  fi
  if test -n "$expected" && ! preview_exact_target "$expected"; then
    log 'Exact update requires the dedicated Preview checkout and service'
    return 2
  fi
  if [ -x "$ROOT/deploy/macmini/control_journal_adapter.sh" ]; then
    control_journal status >/dev/null 2>&1 || log "control journal adapter denied; existing update path is unchanged"
  fi
  old="$(git rev-parse HEAD)"
  if ! mkdir "$LOCK" 2>/dev/null; then
    record_operation update_locked "$old"
    log 'Update locked'
    test -z "$expected" || exit 75
    exit 0
  fi
  UPDATE_SHA="$old"
  UPDATE_FAILURE=update_preflight_failed
  UPDATE_DETAIL=""
  trap 'finish_update "$?"' EXIT
  record_operation update_started "$old"
  assert_main; load_env
  if test -n "$expected"; then
    local preview_socket='%2Fprivate%2Ftmp%2Fcom.layho.basepreview'
    if [[ "$OSTYPE" == linux* ]]; then
      preview_socket='%2Frun%2Fbasepreview-postgres'
    fi
    preview_exact_target "$expected" &&
      test "${DATABASE_URL:-}" = "postgresql+psycopg://app_owner@/postgres?host=$preview_socket" ||
      { log 'Exact update requires the dedicated Preview database socket'; exit 1; }
  fi
  UPDATE_FAILURE=update_fetch_failed
  fetch_with_retry || exit $?
  UPDATE_DETAIL=""
  new="$(git rev-parse "origin/${TRACK_BRANCH:-main}")"
  if test -n "$expected" && test "$expected" != "$new"; then
    UPDATE_FAILURE=update_preflight_failed
    log 'Fetched Preview SHA differs from the exact authorized target'
    exit 1
  fi
  UPDATE_SHA="$new"
  if test "$old" = "$new"; then
    if test -n "$fault"; then
      UPDATE_FAILURE=update_preflight_failed
      log 'Preview fault test requires an actual candidate switch'
      exit 1
    fi
    if test -n "$expected" && ! health "$new"; then
      UPDATE_FAILURE=update_preflight_failed
      log 'Exact Preview target is checked out but not healthy'
      exit 1
    fi
    record_operation update_no_change "$new"
    log "Already at tracked branch SHA $new"; exit 0
  fi
  if test -f .webapp-failed-sha && test "$(cat .webapp-failed-sha)" = "$new"; then
    if ! retry_authorized "$new"; then
      record_operation update_held "$new"
      log "Failed SHA held: $new"; exit 0
    fi
  fi
  UPDATE_FAILURE=update_preflight_failed
  git merge-base --is-ancestor "$old" "$new" || { log 'Non-fast-forward blocked'; exit 1; }
  # Leave recoverable assets intact before any step can enter rollback.
  if test -e frontend/dist.previous; then
    log "Previous frontend backup exists; manual recovery required"
    exit 1
  fi
  if test -e .venv.previous || test -L .venv.previous; then
    log "Previous Python environment backup exists; manual recovery required"
    exit 1
  fi
  record_operation update_candidate "$new"
  git merge --ff-only "$new"
  # Never auto-migrate or pretend DB rollback is transactional.
  # Dependencies must be installed before importing the new migration checker.
  UPDATE_FAILURE=update_dependencies_failed
  record_operation update_dependencies "$new"
  if ! dependencies; then
    rollback "$old" "$new"; exit 1
  fi
  # Pending migration is an operational prerequisite, not a defective release.
  # Do not blacklist the SHA: after a reviewed manual migration the same SHA
  # must be eligible on the next update tick.
  UPDATE_FAILURE=update_schema_failed
  if ! check_schema; then
    record_operation update_blocked "$new"
    log "Schema gate blocked $new; back up DB and apply reviewed migration manually"
    # A completed rollback is a migration wait, not a deployment failure.
    # A failed rollback keeps the terminal code so one receipt is filed.
    if rollback "$old" "$new" retryable; then
      UPDATE_FAILURE=
    fi
    exit 1
  fi
  UPDATE_FAILURE=update_test_build_failed
  record_operation update_test_build "$new"
  if ! test_app; then
    UPDATE_DETAIL=host_test_failed
    rollback "$old" "$new"; exit 1
  fi
  if ! build; then
    UPDATE_DETAIL=frontend_build_failed
    rollback "$old" "$new"; exit 1
  fi
  UPDATE_FAILURE=update_restart_failed
  if test -d frontend/dist; then
    if ! mv frontend/dist frontend/dist.previous; then rollback "$old" "$new"; exit 1; fi
  fi
  if ! mv frontend/dist.next frontend/dist; then rollback "$old" "$new"; exit 1; fi
  record_operation update_restarting "$new"
  restart_web || log "Restart request failed; checking candidate service"
  if ! health "$new"; then
    rollback "$old" "$new"; exit 1
  fi
  if test "$fault" = --reject-healthy-switch; then
    UPDATE_DETAIL=preview_approved_health_rejection
    record_operation preview_fault_injected "$new"
    rollback "$old" "$new"
    exit 1
  fi
  commit_dependencies || { rollback "$old" "$new"; exit 1; }
  rm -rf frontend/dist.previous .webapp-failed-sha
  record_operation update_ok "$new"
  log "DEPLOY_OK $new (verify public HTTPS separately)"
}
prepare() {
  assert_main; load_env
  if ! dependencies || ! .venv/bin/python -m scripts.apply_migrations ||
     ! check_schema || ! test_app || ! build; then
    restore_dependencies || log 'Python environment restore failed during prepare'
    return 1
  fi
  mv frontend/dist.next frontend/dist
  commit_dependencies
}
case "$1" in
  prepare) prepare;;
  verify)
    health "$(git rev-parse HEAD)"
    record_operation install_ok "$(git rev-parse HEAD)"
    ;;
  serve) serve;;
  install) install;;
  update) update;;
  update-preview-exact)
    { test "$#" = 2 || { test "$#" = 3 && test "$3" = --reject-healthy-switch; }; } &&
      [[ "$2" =~ ^[0-9a-f]{40}$ ]] || exit 2
    test -n "${PREVIEW_RUNTIME:-}" || exit 2
    test ! -L "$PREVIEW_RUNTIME" || exit 2
    PREVIEW_RUNTIME="$(cd "$PREVIEW_RUNTIME" && pwd -P)"
    test "$PREVIEW_RUNTIME" != "$ROOT" || exit 2
    test "$PREVIEW_RUNTIME" = "$(cd "$HOME/web-app-init-base-env-preview" && pwd -P)" || exit 2
    LOCK="$PREVIEW_RUNTIME/.webapp-deploy.lock"
    mkdir -p "$PREVIEW_RUNTIME/logs"
    cd "$PREVIEW_RUNTIME"
    update "$2" "${3:-}"
    ;;
  control-journal) control_journal "${2:-status}";;
  feedback) feedback;;
  status) launchctl print "gui/$(id -u)/$WEB" | head -n 30;;
  *) echo 'Usage: manage.sh {install|serve|update|update-preview-exact SHA|control-journal|feedback|status}' >&2; exit 2;;
esac
