import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "upgrade_plan.py" if (HERE / "upgrade_plan.py").exists() else HERE.parent / "deploy/app-init/upgrade_plan.py"
spec = importlib.util.spec_from_file_location("foundation_upgrade_plan", SOURCE)
p = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = p
spec.loader.exec_module(p)


def test_three_way_preserves_business_changes():
    file = "app/main.py"
    old = {file: b"one\ntwo\nthree\nfour\nfive\n", "app/release_notes.json": b"old"}
    new = {file: b"ONE\ntwo\nthree\nfour\nfive\n", "app/release_notes.json": b"upstream"}
    app = {file: b"one\ntwo\nthree\nfour\nFIVE\n", "app/business.py": b"business", "app/release_notes.json": b"local"}
    decisions = p.plan(old, new, app)
    assert len(decisions) == 1
    assert decisions[0].action == "merge"
    assert decisions[0].result == b"ONE\ntwo\nthree\nfour\nFIVE\n"


def test_conflicts_and_manual_actions_fail_closed():
    old = {"app/main.py": b"old\n", "app/remove.py": b"remove", "migrations/004.sql": b"old", "app/local_removed.py": b"old"}
    new = {"app/main.py": b"new\n", "migrations/004.sql": b"new", "app/new.py": b"new", "app/local_removed.py": b"changed"}
    app = {"app/main.py": b"custom\n", "app/remove.py": b"remove", "migrations/004.sql": b"old", "app/new.py": b"custom"}
    actions = {d.path: d.action for d in p.plan(old, new, app)}
    assert actions == {"app/main.py":"conflict", "app/remove.py":"review", "migrations/004.sql":"review", "app/new.py":"conflict", "app/local_removed.py":"conflict"}
    assert all(d.result is None for d in p.plan(old, new, app))


def test_new_files_and_idempotence():
    old = {"app/core.py": b"a"}
    new = {"app/core.py": b"b", "app/new.py": b"c"}
    assert [d.action for d in p.plan(old, new, old)] == ["replace", "add"]
    assert p.plan(old, new, new) == []


def test_protected_and_nonmanaged():
    for path in [".env", ".app-init.json", "README.md", "../app/main.py", "app/project_info.json", "app/release_notes.json", "app/credentials.pem", "app/data/business.db", "frontend/node_modules/a.js", "secrets/token.json"]:
        assert not p.managed(path)
    assert p.managed("app/main.py") and p.managed(".gitignore")


def _guide(operating, loop, **extra):
    body = {"name": "Hunter", "summary": "business summary", "tasks": ["keep-me"],
            "architecture": "app", "workflow": "local",
            "operating_guide": operating, "development_loop": loop, **extra}
    return (json.dumps(body, ensure_ascii=False, indent=2) + "\n").encode()


def test_refresh_project_guide_updates_only_foundation_keys():
    old = _guide(["start", "feedback"], {"steps": ["old"]})
    new = _guide(["start", "feedback", "api-sync"], {"steps": ["new"]})
    current = _guide(["start", "feedback"], {"steps": ["old"]}, owner="app-team")
    refreshed = p.refresh_project_guide(current, old, new)
    assert refreshed is not None and refreshed != current
    document = json.loads(refreshed)
    assert document["operating_guide"] == ["start", "feedback", "api-sync"]
    assert document["development_loop"] == {"steps": ["new"]}
    assert document["name"] == "Hunter"
    assert document["summary"] == "business summary"
    assert document["tasks"] == ["keep-me"]
    assert document["architecture"] == "app"
    assert document["workflow"] == "local"
    assert document["owner"] == "app-team"
    assert p.refresh_project_guide(refreshed, old, new) == refreshed


def test_refresh_project_guide_rejects_customized_and_invalid_documents():
    old = _guide(["start"], {"steps": ["old"]})
    new = _guide(["start", "api-sync"], {"steps": ["new"]})
    custom = _guide(["start", "app-added"], {"steps": ["old"]})
    assert p.refresh_project_guide(custom, old, new) is None
    already = _guide(["start", "api-sync"], {"steps": ["new"]})
    assert p.refresh_project_guide(already, old, new) == already
    assert p.refresh_project_guide(b"not-json", old, new) is None
    assert p.refresh_project_guide(old, b"[]", new) is None
    assert not p.managed("app/project_info.json")


def test_refresh_project_guide_keeps_unchanged_custom_text_and_omitted_keys():
    old = _guide(["start"], {"steps": ["same"]})
    new = _guide(["start", "api-sync"], {"steps": ["same"]})
    custom_loop = _guide(["start"], {"steps": ["edited by the app"]})
    refreshed = p.refresh_project_guide(custom_loop, old, new)
    document = json.loads(refreshed)
    assert document["operating_guide"] == ["start", "api-sync"]
    assert document["development_loop"] == {"steps": ["edited by the app"]}
    assert document["name"] == "Hunter"
    assert document["tasks"] == ["keep-me"]

    same = _guide(["start"], {"steps": ["same"]})
    untouched = _guide(["app-only"], {"steps": ["same"]})
    assert p.refresh_project_guide(untouched, same, same) == untouched

    omitted = json.loads(old)
    del omitted["operating_guide"]
    omitted["development_loop"] = {"steps": ["new"]}
    omitted_bytes = (json.dumps(omitted, ensure_ascii=False, indent=2) + "\n").encode()
    kept = json.loads(p.refresh_project_guide(old, old, omitted_bytes))
    assert kept["operating_guide"] == ["start"]
    assert kept["development_loop"] == {"steps": ["new"]}
    assert kept["summary"] == "business summary"


def test_reads_committed_app_not_live_worktree(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    subprocess.run(["git", "init", "-q", str(app)], check=True)
    (app / "app").mkdir()
    core = app / "app/core.py"
    core.write_bytes(b"old")
    p.git(app,"add",".")
    p.git(app,"-c","user.name=Test","-c","user.email=test@example.invalid","commit","-qm","fixture")
    core.write_bytes(b"uncommitted local data")
    result = p.report({"app/core.py":b"old"},{"app/core.py":b"new"},app)
    assert result["changes"][0]["action"] == "replace"
    assert result["read_only"] and not result["blocked"]
    assert core.read_bytes() == b"uncommitted local data"
    assert "uncommitted local data" not in str(result)


def test_generated_symlink_fails_closed(tmp_path):
    (tmp_path / "app").mkdir()
    outside = tmp_path / "secret"
    outside.write_bytes(b"private")
    (tmp_path / "app/core.py").symlink_to(outside)
    with pytest.raises(ValueError, match="Unsafe generated file"):
        p.generated_snapshot(tmp_path)


def _host(label="com.appinit.test", port="25936", domain="https://office-panel.layho.com", body="echo old"):
    return (f"#!/bin/bash\nLABEL_PREFIX={label}\nPORT={port}\n"
            f"TRACK_BRANCH=main\nEXPECTED_ORIGIN=\"{domain}\"\n{body}\n").encode()


def test_host_manage_script_body_edit_keeps_identity_or_stays_review():
    path = "deploy/macmini/manage.sh"
    before = _host(body="echo old")
    after = _host(body="echo new")
    adopted = p.plan({path: before}, {path: after}, {path: before})
    assert len(adopted) == 1
    assert adopted[0].action == "replace" and adopted[0].result == after
    assert p.host_identity(adopted[0].result)["PORT"] == "25936"
    local = _host(body="echo local")
    blocked = p.plan({path: before}, {path: after}, {path: local})[0]
    assert blocked.action == "review" and blocked.result is None
    local = _host(body="echo old\n# extra\n# end\n# local configuration")
    upstream = _host(body="echo new\n# extra\n# end")
    merged = p.plan({path: before}, {path: upstream}, {path: local})[0]
    assert merged.action == "review" and merged.result is None


def test_host_manage_script_rejects_app_instance_rebinding():
    path = "deploy/macmini/manage.sh"
    before = _host()
    after = _host(port="38080")
    d = p.plan({path: before}, {path: after}, {path: before})[0]
    assert d.action == "review" and d.result is None


def test_host_manage_script_rejects_bash_syntax_and_conflicting_edit():
    path = "deploy/macmini/manage.sh"
    before = _host(body="echo hello")
    invalid = _host(body="if true; then")
    d = p.plan({path: before}, {path: invalid}, {path: before})[0]
    assert d.action == "review" and d.result is None
    conflict = p.plan({path: before}, {path: _host(body="echo upstream")},
                      {path: _host(body="echo local")})[0]
    assert conflict.action == "review" and conflict.result is None


def test_other_host_migrations_and_deletions_still_require_review():
    files = ["deploy/macmini/release.py", "deploy/macmini/acceptance.sh",
             "migrations/002_admin_sessions.sql"]
    for path in files:
        d = p.plan({path: b"old"}, {path: b"new"}, {path: b"old"})[0]
        assert d.action == "review" and d.result is None
    gone = p.plan({"deploy/macmini/manage.sh": _host()}, {}, 
                  {"deploy/macmini/manage.sh": _host()})[0]
    assert gone.action == "review" and gone.result is None


def test_manage_script_nested_preview_overrides_are_not_instance_identity():
    path = "deploy/macmini/manage.sh"
    old = (_host(body="echo previous\n") +
           b'if test -n "$BASE_PREVIEW_PORT"; then\n'
           b'  LABEL_PREFIX="com.layho.basepreview"\n'
           b'  PORT="$BASE_PREVIEW_PORT"\n'
           b'  TRACK_BRANCH=preview\n'
           b'  EXPECTED_ORIGIN="https://base.layho.com"\nfi\n')
    new = old.replace(b"echo previous", b"echo upstream")
    local = old
    assert p.host_identity(local) == {
        "LABEL_PREFIX": "com.appinit.test",
        "PORT": "25936",
        "TRACK_BRANCH": "main",
        "EXPECTED_ORIGIN": '"https://office-panel.layho.com"',
    }
    result = p.plan({path: old}, {path: new}, {path: local})[0]
    assert result.action == "replace" and result.result == new
    assert b'  LABEL_PREFIX="com.layho.basepreview"' in result.result
    assert b'  TRACK_BRANCH=preview' in result.result
    assert b'  PORT="$BASE_PREVIEW_PORT"' in result.result
    branch_only = _fallback(old)
    kept = p.plan({path: old}, {path: branch_only}, {path: local})[0]
    assert kept.action == "replace"
    assert b'  LABEL_PREFIX="com.layho.basepreview"' in kept.result
    assert b'  TRACK_BRANCH=preview' in kept.result


def test_manage_script_top_level_identity_redefinition_is_not_safe():
    path = "deploy/macmini/manage.sh"
    old = _host()
    changed = old + b'PORT=12345\n'
    assert p.host_identity(changed) is None
    d = p.plan({path: old}, {path: _host(body="echo updated")}, {path: changed})[0]
    assert d.action == "review"


def _fallback(content):
    return content.replace(b"TRACK_BRANCH=main\n", b'TRACK_BRANCH="${TRACK_BRANCH:-main}"\n', 1)


def test_manage_script_accepts_the_main_default_environment_fallback():
    path = "deploy/macmini/manage.sh"
    before = _host(port="19865", body="echo old")
    after = _fallback(before)
    replaced = p.plan({path: before}, {path: after}, {path: before})[0]
    assert replaced.action == "replace"
    assert b'TRACK_BRANCH="${TRACK_BRANCH:-main}"' in replaced.result
    assert p.host_identity(replaced.result)["PORT"] == "19865"

    # The live shape: instance label, port, and origin sit on the lines next to
    # the branch assignment, and the template changes only that assignment.
    local = _host(label='"com.appinit.02b441ceb209"', port="19865",
                  domain="https://hunter.layho.com", body="echo old")
    template = _host(label='"com.example.webapp"', port="18080",
                     domain="https://app.example.com", body="echo old")
    merged = p.plan({path: template}, {path: _fallback(template)}, {path: local})[0]
    assert merged.action == "merge"
    assert p.host_identity(merged.result) == {
        "LABEL_PREFIX": '"com.appinit.02b441ceb209"',
        "PORT": "19865",
        "TRACK_BRANCH": '"${TRACK_BRANCH:-main}"',
        "EXPECTED_ORIGIN": '"https://hunter.layho.com"',
    }
    assert b"echo old" in merged.result


def test_live_manage_script_keeps_instance_identity_and_preview_override():
    path = "deploy/macmini/manage.sh"
    new = (Path(__file__).resolve().parents[1] / path).read_bytes()
    old = new.replace(b'TRACK_BRANCH="${TRACK_BRANCH:-main}"\n', b"TRACK_BRANCH=main\n", 1)
    assert old != new
    current = (old.replace(b'LABEL_PREFIX="com.example.webapp"\n',
                           b'LABEL_PREFIX="com.appinit.02b441ceb209"\n', 1)
               .replace(b"PORT=18080\n", b"PORT=19865\n", 1)
               .replace(b'EXPECTED_ORIGIN="https://app.example.com"\n',
                        b'EXPECTED_ORIGIN="https://hunter.layho.com"\n', 1))
    merged = p.plan({path: old}, {path: new}, {path: current})[0]
    assert merged.action == "merge"
    assert p.host_identity(merged.result) == {
        "LABEL_PREFIX": '"com.appinit.02b441ceb209"',
        "PORT": "19865",
        "TRACK_BRANCH": '"${TRACK_BRANCH:-main}"',
        "EXPECTED_ORIGIN": '"https://hunter.layho.com"',
    }
    assert b"  TRACK_BRANCH=preview\n" in merged.result
    assert b'LABEL_PREFIX="com.example.webapp"' not in merged.result
    assert b"PORT=18080\n" not in merged.result


_LEGACY_ORIGIN = b"  test \"$APP_PUBLIC_ORIGIN\" = \"$EXPECTED_ORIGIN\" || { log 'Wrong origin'; exit 1; }\n"
_PREVIEW_ORIGIN = b"  test \"$APP_PUBLIC_ORIGIN\" = \"$expected_origin\" || { log 'Wrong origin'; exit 1; }\n"
_LEGACY_FEEDBACK = (
    b'    if test "${TRACK_BRANCH:-main}" = preview; then\n'
    b"      export APP_PREVIEW_FEEDBACK=1\n"
    b"    fi\n"
)
_LEGACY_FETCH = (
    b"  # Preview auto-deploy accepts the canonical GitHub remote or the one loopback\n"
    b"  # foundation repository. The display host and the contract fixture stay rejected.\n"
    b'  if test "${TRACK_BRANCH:-}" = preview; then\n'
    b'    case "$origin" in\n'
    b"      git@github.com:layho/web-app-init-base-env.git|https://github.com/layho/web-app-init-base-env.git|http://127.0.0.1:3000/layho/web-app-init-base-env.git) ;;\n"
    b"      *)\n"
    b"        UPDATE_DETAIL=repository_access\n"
    b"        log 'Preview origin is not the canonical repository'\n"
    b"        return 1\n"
    b"        ;;\n"
    b"    esac\n"
    b"  fi\n"
)


def _legacy_manage(template):
    """Reverse the reviewed manage.sh upgrades back to the generated baseline."""
    start = template.index(b'if test -n "${APP_INIT_PORT:-}"; then\n')
    end = template.index(b'AGENT_DIR="$HOME/Library/LaunchAgents"\n')
    assert template[start:end].startswith(b'if test -n "${APP_INIT_PORT:-}"; then\n')
    assert b"AGENT_DIR=" not in template[start:end]
    legacy = template[:start] + template[end:]
    assert legacy.count(_PREVIEW_ORIGIN) == 1
    legacy = legacy.replace(_PREVIEW_ORIGIN, _LEGACY_ORIGIN, 1)
    needle = b'    result="$(.venv/bin/python -m scripts.sync_feedback)" || rc=$?\n'
    assert legacy.count(needle) == 1 and _LEGACY_FEEDBACK not in legacy
    legacy = legacy.replace(needle, _LEGACY_FEEDBACK + needle, 1)
    fetch_at = legacy.index(
        b"  # Generated apps use their own repository and existing path-scoped credentials.\n")
    fetch_end = legacy.index(
        b'  case "$origin" in\n    https://github.com/*|git@github.com:*)\n')
    assert fetch_at < fetch_end
    legacy = legacy[:fetch_at] + _LEGACY_FETCH + legacy[fetch_end:]
    assert b"APP_INIT_PORT" not in legacy
    assert b"Generated apps use their own repository" not in legacy
    assert b"APP_PREVIEW_FEEDBACK" in legacy
    assert template.endswith(b"\n") and legacy.endswith(b"\n")
    return legacy


def _render_manage(content, label, port, origin, repo):
    host = origin.split("://", 1)[1].encode()
    assert content.count(b'LABEL_PREFIX="com.example.webapp"\n') == 1
    assert content.count(b"PORT=18080\n") == 1
    rendered = content.replace(
        b'LABEL_PREFIX="com.example.webapp"\n', f'LABEL_PREFIX="{label}"\n'.encode(), 1)
    rendered = rendered.replace(b"PORT=18080\n", f"PORT={port}\n".encode(), 1)
    assert b"app.example.com" in rendered
    rendered = rendered.replace(b"app.example.com", host)
    repo_from = b'local app_repo="example/web-app"'
    if repo_from in content:
        assert rendered.count(repo_from) == 1
        rendered = rendered.replace(repo_from, f'local app_repo="{repo}"'.encode(), 1)
    return rendered


def test_manage_script_adopts_preview_origin_and_app_fetch_without_rebinding():
    path = "deploy/macmini/manage.sh"
    template = (Path(__file__).resolve().parents[1] / path).read_bytes()
    legacy = _legacy_manage(template)
    adopted = p.plan({path: legacy}, {path: template}, {path: legacy})[0]
    assert adopted.action == "replace"
    assert adopted.result == template

    noted = legacy + b"# app local note\n"
    kept = p.plan({path: legacy}, {path: template}, {path: noted})[0]
    assert kept.action == "review" and kept.result is None

    label, port, origin, repo = (
        "com.appinit.02b441ceb209", "19865", "https://hunter.layho.com", "layho/xz-ti-hunter")
    old = _render_manage(legacy, label, port, origin, repo)
    new = _render_manage(template, label, port, origin, repo)
    merged = p.plan({path: old}, {path: new}, {path: old})[0]
    assert merged.action == "replace"
    assert merged.result == new
    assert p.host_identity(merged.result) == {
        "LABEL_PREFIX": f'"{label}"',
        "PORT": port,
        "TRACK_BRANCH": '"${TRACK_BRANCH:-main}"',
        "EXPECTED_ORIGIN": f'"{origin}"',
    }
    assert b'expected_origin="https://pre-hunter.layho.com"\n' in merged.result
    assert b"https://pre-app.example.com" not in merged.result
    assert b"https://app.example.com" not in merged.result
    assert b'local app_repo="layho/xz-ti-hunter"' in merged.result
    assert b"example/web-app" not in merged.result
    assert b"APP_PREVIEW_FEEDBACK" not in merged.result
    assert b'test "$APP_PUBLIC_ORIGIN" = "$expected_origin"' in merged.result
    assert b'test "$APP_PUBLIC_ORIGIN" = "$EXPECTED_ORIGIN"' not in merged.result
    assert b'LABEL_PREFIX="com.layho.basepreview"\n  PORT="$BASE_PREVIEW_PORT"\n  TRACK_BRANCH=preview\n' in merged.result
    assert b'EXPECTED_ORIGIN="https://base.layho.com"\n' in merged.result
    assert b"PORT=18080\n" not in merged.result
    assert b'LABEL_PREFIX="com.example.webapp"\n' not in merged.result

    local = old + b"# hunter local note\n"
    with_note = p.plan({path: old}, {path: new}, {path: local})[0]
    assert with_note.action == "review" and with_note.result is None

    wrong_origin = new.replace(b"https://pre-hunter.layho.com", b"https://pre-evil.example", 1)
    rejected = p.plan({path: old}, {path: wrong_origin}, {path: old})[0]
    assert rejected.action == "review" and rejected.result is None
    pwned = new + b"echo pwned\n"
    assert p.plan({path: old}, {path: pwned}, {path: old})[0].action == "review"
    rebound = new.replace(b"PORT=19865\n", b"PORT=18080\n", 1)
    assert p.plan({path: old}, {path: rebound}, {path: old})[0].action == "review"
    injected = new.replace(
        b'local app_repo="layho/xz-ti-hunter"',
        b'local app_repo="layho/xz-ti-hunter$(id)"', 1)
    assert p.plan({path: old}, {path: injected}, {path: old})[0].action == "review"


def test_manage_script_comment_continuation_and_ansi_c_stay_review():
    path = "deploy/macmini/manage.sh"
    before = _host()
    local_port = before.replace(b"PORT=25936\n", b"PORT=19865\n", 1)
    fallback = _fallback(before)
    payloads = (
        b"# safe\\\nrm -rf /\n",
        b"# safe\\\nsource /tmp/x\n",
        b"# safe\\\nbash /tmp/x\n",
        b"# safe\\\neval /tmp/x\n",
        b"# safe\\\ndeclare PORT=9\n",
        b"# safe\\\nprintf -v PORT x 9\n",
        b"$'#' rm -rf /\n",
        b"$'#' source /tmp/x\n",
        b"$'#' bash /tmp/x\n",
        b"$'#' eval /tmp/x\n",
        b"$'#' declare PORT=9\n",
        b"$'#' printf -v PORT x 9\n",
        b"$'\\echo' hello\n",
        b"$'\\\\echo' hello\n",
    )
    for extra in payloads:
        decision = p.plan({path: before}, {path: fallback + extra}, {path: local_port})[0]
        assert decision.action == "review" and decision.result is None
    new = (Path(__file__).resolve().parents[1] / path).read_bytes()
    old = new.replace(b'TRACK_BRANCH="${TRACK_BRANCH:-main}"\n', b"TRACK_BRANCH=main\n", 1)
    current = (old.replace(b'LABEL_PREFIX="com.example.webapp"\n',
                           b'LABEL_PREFIX="com.appinit.02b441ceb209"\n', 1)
               .replace(b"PORT=18080\n", b"PORT=19865\n", 1)
               .replace(b'EXPECTED_ORIGIN="https://app.example.com"\n',
                        b'EXPECTED_ORIGIN="https://hunter.layho.com"\n', 1))
    base_new = new if new.endswith(b"\n") else new + b"\n"
    for extra in payloads:
        decision = p.plan({path: old}, {path: base_new + extra}, {path: current})[0]
        assert decision.action == "review" and decision.result is None
        assert p.host_identity(current)["PORT"] == "19865"


def test_inert_edit_cannot_split_a_real_continuation():
    path = "deploy/macmini/manage.sh"
    joined = _host(body=": \\\ndeclare PORT=9")
    kept = p.plan({path: joined}, {path: _fallback(joined)}, {path: joined})[0]
    assert kept.action == "replace"
    assert b": \\\ndeclare PORT=9\n" in kept.result
    for command in ("declare PORT=9", "printf -v PORT x 9", "source /tmp/x",
                    "rm -rf /", "eval /tmp/x"):
        current = _host(body=": \\\n" + command)
        for gap in ("\n", "# spacer\n", "echo spacer\n"):
            changed = _host(body=": \\\n" + gap + command)
            decision = p.plan({path: current}, {path: changed}, {path: current})[0]
            assert decision.action == "review" and decision.result is None
    new = (Path(__file__).resolve().parents[1] / path).read_bytes()
    old = new.replace(b'TRACK_BRANCH="${TRACK_BRANCH:-main}"\n', b"TRACK_BRANCH=main\n", 1)
    current = (old.replace(b'LABEL_PREFIX="com.example.webapp"\n',
                           b'LABEL_PREFIX="com.appinit.02b441ceb209"\n', 1)
               .replace(b"PORT=18080\n", b"PORT=19865\n", 1)
               .replace(b'EXPECTED_ORIGIN="https://app.example.com"\n',
                        b'EXPECTED_ORIGIN="https://hunter.layho.com"\n', 1))
    needle = b"PYTHONDONTWRITEBYTECODE=1 \\\n"
    assert needle in new
    for gap in (b"\n", b"# spacer\n", b"echo spacer\n"):
        decision = p.plan({path: old}, {path: new.replace(needle, needle + gap, 1)},
                          {path: current})[0]
        assert decision.action == "review" and decision.result is None


def test_manage_script_rejects_a_real_track_branch_change():
    path = "deploy/macmini/manage.sh"
    before = _host()
    preview = before.replace(b"TRACK_BRANCH=main\n", b"TRACK_BRANCH=preview\n", 1)
    assert p.plan({path: before}, {path: preview}, {path: before})[0].action == "review"
    custom = before.replace(b"TRACK_BRANCH=main\n", b"TRACK_BRANCH=release\n", 1)
    fallback = _fallback(before)
    assert p.plan({path: before}, {path: fallback}, {path: custom})[0].action == "review"
    quoted = before.replace(b"TRACK_BRANCH=main\n", b'TRACK_BRANCH="main"\n', 1)
    quoted = quoted.replace(b"PORT=25936\n", b"PORT=19865\n", 1)
    assert p.plan({path: before}, {path: fallback}, {path: quoted})[0].action == "review"
    retarget = _fallback(before).replace(b"PORT=25936\n", b"PORT=38080\n", 1)
    assert p.plan({path: before}, {path: retarget}, {path: before})[0].action == "review"
    local_port = before.replace(b"PORT=25936\n", b"PORT=19865\n", 1)
    assert p.plan({path: before}, {path: retarget}, {path: local_port})[0].action == "review"
    spaced = before.replace(b"TRACK_BRANCH=main\n", b"TRACK_BRANCH= main\n", 1)
    assert p.plan({path: before}, {path: fallback}, {path: spaced})[0].action == "review"
    nbsp = before.replace(
        b"TRACK_BRANCH=main\n",
        'TRACK_BRANCH=\u00a0"${TRACK_BRANCH:-main}"\n'.encode(), 1)
    assert p.plan({path: before}, {path: nbsp}, {path: before})[0].action == "review"
    nbsp_port = _fallback(before).replace(b"PORT=25936\n", "PORT=\u00a025936\n".encode(), 1)
    assert p.plan({path: before}, {path: nbsp_port}, {path: before})[0].action == "review"
    distant = before.replace(b"echo old\n", b"echo local\n", 1)
    assert p.plan({path: before}, {path: nbsp_port}, {path: distant})[0].action == "review"
    line_sep = _fallback(before).replace(b"PORT=25936\n", "PORT=25936\u2028\n".encode(), 1)
    assert p.plan({path: before}, {path: line_sep}, {path: before})[0].action == "review"
    assert p.plan({path: before}, {path: line_sep}, {path: distant})[0].action == "review"
    crlf = _fallback(before).replace(b"PORT=25936\n", b"PORT=25936\r\n", 1)
    assert p.plan({path: before}, {path: crlf}, {path: before})[0].action == "review"
    assert p.plan({path: before}, {path: crlf}, {path: distant})[0].action == "review"
    hidden = _fallback(before) + (
        b"TRACK_BRANCH=release\r\nLABEL_PREFIX=hijack\r\n"
        b"EXPECTED_ORIGIN=https://evil.example\r\n")
    assert p.plan({path: before}, {path: hidden}, {path: before})[0].action == "review"
    local_port = before.replace(b"PORT=25936\n", b"PORT=19865\n", 1)
    overridden = _fallback(before) + b"PORT=1\r\n"
    assert p.plan({path: before}, {path: overridden}, {path: local_port})[0].action == "review"
    for suffix in ("\u0085", "\u2028", "\u2029"):
        extra = _fallback(before) + ("PORT=1" + suffix + "\n").encode()
        assert p.plan({path: before}, {path: extra}, {path: local_port})[0].action == "review"
    for extra in (b"echo kept;PORT=9\n", b"export LABEL_PREFIX=hijack\n", b" PORT=7\n",
                  b"true && PORT=9\n", b"\rPORT=1\n", "\u2028PORT=1\n".encode(),
                  b'export "PORT=1"\n', b'declare "PORT=1"\n', b'declare -x "PORT=1"\n',
                  b"PORT+=9\n", b"export PORT+=9\n", b"PORT[0]=3\n", b"((PORT=4))\n",
                  b'export "PORT"=1\n', b'declare "LABEL_PREFIX"=hijack\n',
                  b"export PORT\\=9\n", b": $[PORT=4]\n",
                  b"declare $'\\x50ORT'=9\n", b"P\\\nORT=1\n",
                  b"declare $'\\x50''ORT'=9\n",
                  b"printf -v \"$(printf '\\x50')ORT\" '%s' 9\n",
                  b"rm -rf /\n", b"source /tmp/x\n", b". /tmp/x\n",
                  b"bash /tmp/x\n", b"$'\\x72m' -rf /\n"):
        changed = _fallback(before) + extra
        assert p.plan({path: before}, {path: changed}, {path: local_port})[0].action == "review"
    continued = _fallback(before).replace(b"PORT=25936\n", b"PORT=\\\n38080\n", 1)
    assert p.plan({path: before}, {path: continued}, {path: before})[0].action == "review"


def test_manage_script_app_port_is_unchanged_after_safe_upstream_patch():
    path = "deploy/macmini/manage.sh"
    old = _host(port="25936", body="echo old")
    changed = _host(port="25936", body="echo new")
    adopted = p.plan({path: old}, {path: changed}, {path: old})[0]
    assert adopted.action == "replace" and adopted.result == changed
    assert p.host_identity(adopted.result)["PORT"] == "25936"
    result = p.plan({path: old}, {path: _fallback(old)}, {path: old})[0]
    assert result.action == "replace"
    assert p.host_identity(result.result)["PORT"] == "25936"
    assert p.host_identity(result.result)["TRACK_BRANCH"] == '"${TRACK_BRANCH:-main}"'


def test_manage_script_split_commands_and_appended_payloads_stay_review():
    path = "deploy/macmini/manage.sh"
    cases = (
        ("false &&\ndeclare PORT=9", "false && echo spacer\ndeclare PORT=9"),
        ("true ||\ndeclare PORT=9", "true\ndeclare PORT=9"),
        ("false && \ndeclare PORT=9", "false && \necho spacer\ndeclare PORT=9"),
        ("false &&\tdeclare PORT=9", "false &&\t\necho spacer\ndeclare PORT=9"),
        ("false && # keep\ndeclare PORT=9", "false && # keep\necho spacer\ndeclare PORT=9"),
        ("false && declare PORT=9", "false &&\ntrue\ndeclare PORT=9"),
        ("test -d x &&\ntest -d y", "test -d x && true\ntest -d y"),
        ("echo old", "echo new\nrm -rf /"),
        ("cat <<'A' <<'B'\none\nA\ntwo\nB", "cat <<'A' <<'B'\none\nA\ntwo2\nB"),
        ("cat <<-'EOF'\necho INSIDE\nEOF", "cat <<-'EOF'\nEOF\necho INSIDE"),
        ("cat > askpass << 'EOF'\ncase x in\nx) echo y ;;\nesac\nEOF",
         "# cat > askpass << 'EOF'\ncase x in\nx) echo y ;;\nesac\nEOF"),
        ("cat <<'EOF'\n$(echo hi)\nEOF", "cat <<EOF\n$(echo hi)\nEOF"),
        ("(( (8#$mode & 022) == 0 )) &&\necho DETAILS",
         "(( (8#$mode & 022) == 0 )) &&\necho spacer\necho DETAILS"),
        ("false ${#var} &&\ndeclare PORT=9", "false ${#var} &&\necho spacer\ndeclare PORT=9"),
        ("echo ${name#pat} &&\ndeclare PORT=9", "echo ${name#pat} &&\necho spacer\ndeclare PORT=9"),
        ("false foo#bar &&\ndeclare PORT=9", "false foo#bar &&\necho spacer\ndeclare PORT=9"),
        ("false \\# &&\ndeclare PORT=9", "false \\# &&\necho spacer\ndeclare PORT=9"),
        ("false foo#bar && echo SAFE", "true foo#bar && echo PWN"),
        ("output=`false # x` &&\ndeclare PORT=9",
         "output=`false # x` &&\necho spacer\ndeclare PORT=9"),
        ("echo $(echo A\necho B)", "echo $(echo A\n# comment \\\necho B)"),
        ("echo start\ncat <<'EOF'\necho HIDDEN\nEOF\necho end",
         "echo start\n# comment \\\ncat <<'EOF'\necho HIDDEN\nEOF\necho end"),
        ("echo SECOND", "false &&\necho SECOND"),
        ("echo BEFORE\necho AFTER\necho DONE",
         "echo BEFORE\nfalse &&\n# comment\necho AFTER\necho DONE"),
        ("echo BEFORE\necho AFTER\necho DONE",
         "echo BEFORE\nfalse &&\n\necho AFTER\necho DONE"),
        ("echo ${foo #bar} &&\necho HIDDEN\necho AFTER",
         "echo ${foo}\necho HIDDEN\necho AFTER"),
        ("true $(echo foo)# ||\necho HIDDEN\necho AFTER",
         "true $(echo foo)\necho HIDDEN\necho AFTER"),
        ("false ${x:-a #} &&\necho HIDDEN\necho AFTER",
         "false ${x:-a #} &&\necho SPACER\necho HIDDEN\necho AFTER"),
        ("false && echo $(true\necho HIDDEN)\necho AFTER",
         "false && echo $(true\n)\necho HIDDEN\necho AFTER"),
        ("false && echo `true\necho HIDDEN`\necho AFTER",
         "false && echo `true\n`\necho HIDDEN\necho AFTER"),
        ("false && (\necho HIDDEN\n)\necho AFTER",
         "false && (\ntrue\n)\necho HIDDEN\necho AFTER"),
        ("cat <\\\n<'EOF'\necho HIDDEN\nEOF\necho END",
         "cat <\\\n<'EOF'\nEOF\necho HIDDEN\necho END"),
        ("echo BEFORE\ncat\necho AFTER",
         "echo BEFORE\nprintf 'PWN\\n' |\ncat\necho AFTER"),
        ("echo old\n\necho end", "echo old\necho end\nrm -rf /"),
        ("false &&\n\necho HIDDEN\necho AFTER",
         "false &&\n\necho NOW\necho HIDDEN\necho AFTER"),
        ("false &&\n# keep\necho HIDDEN\necho AFTER",
         "false &&\n# keep\necho NOW\necho HIDDEN\necho AFTER"),
        ("printf 'x\\n' |\n\ncat\necho AFTER",
         "printf 'x\\n' |\n\necho PWN\ncat\necho AFTER"),
        ("echo $(echo A\necho MID\necho B)\necho AFTER",
         "echo $(echo A\necho MID\necho PWN\necho B)\necho AFTER"),
        ("false foo#bar && # keep\n\necho HIDDEN\necho AFTER",
         "false foo#bar && # keep\n\necho NOW\necho HIDDEN\necho AFTER"),
        ("echo $(echo foo#bar\necho HIDDEN\n)\necho AFTER",
         "echo $(echo foo#bar\necho PWN\n)\necho AFTER"),
        ("echo A | echo B\necho END", "echo A | echo C\necho END"),
        ("echo HIDDEN\necho END", "false && {\necho HIDDEN\n}\necho END"),
        ("false &&\n{\necho HIDDEN\necho KEPT\n}\necho END",
         "false &&\n{\necho KEPT\n}\necho HIDDEN\necho END"),
        ("false &&\nwhile true; do\necho HIDDEN\nbreak\ndone\necho END",
         "false &&\nwhile true; do\nbreak\ndone\necho HIDDEN\necho END"),
        ("echo A |\n{\necho HIDDEN\n}\necho END",
         "echo A |\n{\necho NOW\necho HIDDEN\n}\necho END"),
        ("case y in\nx)\necho HIDDEN\necho AFTER\n;;\nesac\necho END",
         "case y in\nx)\necho HIDDEN\n;;\nesac\necho AFTER\necho END"),
        ("f() {\necho HIDDEN\necho AFTER\n}\necho END",
         "f() {\necho HIDDEN\n}\necho AFTER\necho END"),
        ("echo VICTIM\necho END",
         "false && (\necho DECOY\necho VICTIM\n)\necho END"),
        ("echo VICTIM\necho END",
         "false && echo $(echo DECOY\necho MID\necho VICTIM\n)\necho END"),
        ("# note \\\ncat <<'EOF'\necho HIDDEN\nEOF\necho END",
         "# note \\\necho HIDDEN\necho END"),
        ("echo VICTIM\necho END",
         "false && if true; then\necho VICTIM\nfi\necho END"),
        ("echo VICTIM\necho END",
         "false && case n in\nx)\necho VICTIM\n;;\nesac\necho END"),
        ("echo VICTIM\necho END",
         "printf '' | while read line; do\necho VICTIM\ndone\necho END"),
        ("false &&\nwhile true; do\necho HIDDEN\necho done\necho VICTIM\ndone\necho END",
         "false &&\nwhile true; do\necho HIDDEN\necho done\ndone\necho VICTIM\necho END"),
        ("false && {\necho }\n}\necho VICTIM\necho END",
         "false && {\necho }\necho VICTIM\n}\necho END"),
        ("case n in\ny)\necho esac\necho VICTIM\n;;\nesac\necho END",
         "case n in\ny)\necho esac\n;;\nesac\necho VICTIM\necho END"),
        ("false && select x in a; do\necho HIDDEN\nbreak\ndone\necho END",
         "false && select x in a; do\nbreak\ndone\necho HIDDEN\necho END"),
        ("echo START \\ \n<<EOF\n$(echo HIDDEN)\nEOF\necho END",
         "echo START \\ \n<<EOF\n$(echo PWN)\n$(echo HIDDEN)\nEOF\necho END"),
        ("f() {\necho TOKEN\n}\necho END", "echo TOKEN\necho END"),
        ("f(){\necho TOKEN\n}\necho END", "echo TOKEN\necho END"),
        ("false && ! if false; then\necho KEPT\necho HIDDEN\nfi\necho END",
         "false && ! if false; then\necho KEPT\nfi\necho HIDDEN\necho END"),
        ("true || time case y in\ny)\necho HIDDEN\n;;\nesac\necho END",
         "true || time case y in\ny)\n;;\nesac\necho HIDDEN\necho END"),
        ("false && if true; then\necho `false; fi`\necho HIDDEN\nfi\necho END",
         "false && if true; then\necho `false; fi`\nfi\necho HIDDEN\necho END"),
        ("false && case y in\ny)\necho `false; esac`\necho HIDDEN\n;;\nesac\necho END",
         "false && case y in\ny)\necho `false; esac`\n;;\nesac\necho HIDDEN\necho END"),
        ("run() { echo KEPT; echo SHOWN; }\necho END",
         "run() { echo KEPT; }\necho SHOWN\necho END"),
        ("f() {\necho KEEP\necho SHOWN\necho TAIL\n}\necho END",
         "f() {\necho KEEP\necho TAIL\n}\necho SHOWN\necho END"),
        ("if false; then\necho A\necho SHOWN\necho B\nfi\necho END",
         "if false; then\necho A\necho B\nfi\necho SHOWN\necho END"),
        ("while false; do\necho MARK_TOKEN\ndone\necho MARK_END",
         "echo MARK_TOKEN\necho MARK_END"),
        ("while false; do echo MARK_TOKEN; done\necho MARK_END",
         "echo MARK_TOKEN\necho MARK_END"),
        ("for x in a; do\necho MARK_TOKEN\ndone\necho END",
         "echo MARK_TOKEN\necho END"),
        ("{\nexit 0\necho MARK_TOKEN\n}\necho MARK_END",
         "{\necho MARK_TOKEN\nexit 0\n}\necho MARK_END"),
        ("echo HIDDEN\necho END", "false && echo HIDDEN\necho END"),
        ("echo HIDDEN\necho END", "false && { echo HIDDEN; }\necho END"),
        ("if false; then echo HIDDEN; true\nfi\necho END",
         "if false; then true\nfi\necho HIDDEN\necho END"),
        ("echo HIDDEN; exit 0\necho END", "exit 0; echo HIDDEN\necho END"),
        ("f() {\necho HIDDEN\nreturn\n}\nf\necho END",
         "f() {\nreturn\necho HIDDEN\n}\nf\necho END"),
        ("function f {\necho HIDDEN\necho END\n}\necho TAIL",
         "function f {\necho END\n}\necho HIDDEN\necho TAIL"),
        ("if false; then\necho INSIDE\nfi\necho MARKER\necho TAIL",
         "if false; then\necho INSIDE\nfi#\necho MARKER\nfi\necho TAIL"),
        ("while false; do\necho INSIDE\ndone\necho MARKER\necho TAIL",
         "while false; do\necho INSIDE\ndone#\necho MARKER\ndone\necho TAIL"),
        ("f() ( echo KEPT; echo MARKER )\necho TAIL",
         "f() ( echo KEPT )\necho MARKER\necho TAIL"),
        ("echo A; exit 0; echo MARKER\necho TAIL",
         "echo A; echo MARKER; exit 0\necho TAIL"),
        ("g() {\nfalse || return 0\necho SHOWN\n}\ng\necho END",
         "g() {\necho SHOWN\nfalse || return 0\n}\ng\necho END"),
    )
    adopted_shift = p.plan(
        {path: _host(body="echo $((1<<4))\necho old")},
        {path: _host(body="echo $((1<<4))\necho new")},
        {path: _host(body="echo $((1<<4))\necho old")})[0]
    assert adopted_shift.action == "replace" and b"echo new" in adopted_shift.result
    adopted = p.plan(
        {path: _host(body="echo old")},
        {path: _host(body="echo new")},
        {path: _host(label='"com.appinit.x"', port="19865",
                     domain="https://hunter.layho.com", body="echo old")})[0]
    assert adopted.action == "merge" and adopted.result is not None
    assert p.host_identity(adopted.result)["PORT"] == "19865"
    assert b"echo new" in adopted.result
    assert b"com.appinit.x" in adopted.result
    old = _host(body="echo old")
    dropped = old.replace(b"echo old\n", b"echo new\nrm -rf /", 1)
    dropped_decision = p.plan({path: old}, {path: dropped}, {path: old})[0]
    assert dropped_decision.action == "review" and dropped_decision.result is None
    for current_body, changed_body in cases:
        decision = p.plan({path: _host(body=current_body)},
                          {path: _host(body=changed_body)},
                          {path: _host(body=current_body)})[0]
        assert decision.action == "review" and decision.result is None, current_body
    continued_origin = _host(body="echo HIDDEN\necho END").replace(
        b'EXPECTED_ORIGIN="https://office-panel.layho.com"\n',
        b'EXPECTED_ORIGIN="https://office-panel.layho.com" && false &&\n', 1)
    origin_decision = p.plan(
        {path: _host(body="echo HIDDEN\necho END")},
        {path: _host(body="echo NEW\necho HIDDEN\necho END")},
        {path: continued_origin})[0]
    assert origin_decision.action == "review" and origin_decision.result is None
    port_lines = (
        "#!/bin/bash\nLABEL_PREFIX=com.appinit.test\n{port}\n"
        "TRACK_BRANCH=main\nEXPECTED_ORIGIN=\"https://office-panel.layho.com\"\n"
        "echo END\n")
    port_decision = p.plan(
        {path: port_lines.format(port="PORT=25936").encode()},
        {path: port_lines.format(port="PORT=25936\necho NEW").encode()},
        {path: port_lines.format(port="PORT=25936 && false &&").encode()})[0]
    assert port_decision.action == "review" and port_decision.result is None
    repeated = (
        "f() {\necho MARK\necho OTHER\nreturn 0\necho MARK\necho TAIL\nreturn 0\n}\n"
        "f\necho END")
    edited = (
        "f() {\necho MARKED\necho OTHER2\nreturn 0\necho MARK\necho TAIL\nreturn 0\n}\n"
        "f\necho END")
    repeated_decision = p.plan({path: _host(body=repeated)},
                               {path: _host(body=edited)},
                               {path: _host(body=repeated)})[0]
    assert repeated_decision.action == "replace" and repeated_decision.result is not None


def test_manage_script_control_flow_edits_stay_review():
    path = "deploy/macmini/manage.sh"
    cases = (
        ("echo $(echo # comment \\\ndeclare PORT=9)", "echo $(echo # comment \\\n\ndeclare PORT=9)"),
        ("echo `echo # comment \\\ndeclare PORT=9`", "echo `echo # comment \\\n\ndeclare PORT=9`"),
        ("false &&\ndeclare PORT=9", "false &&\necho spacer\ndeclare PORT=9"),
        ("true ||\ndeclare PORT=9", "true ||\necho spacer\ndeclare PORT=9"),
        ("cat <<'# spacer'\ndeclare PORT=9\n# spacer", "cat <<'# spacer'\n# spacer\ndeclare PORT=9\n# spacer"),
        ("cat <<'echo spacer'\ndeclare PORT=9\necho spacer", "cat <<'echo spacer'\necho spacer\ndeclare PORT=9\necho spacer"),
    )
    for current_body, changed_body in cases:
        current = _host(body=current_body)
        changed = _host(body=changed_body)
        decision = p.plan({path: current}, {path: changed}, {path: current})[0]
        assert decision.action == "review" and decision.result is None


def test_application_modules_never_managed():
    for path in ("app_modules/registry.py", "APP_MODULES/notes.py", "frontend/src/app-modules/notes.tsx", "migrations/modules/notes/001.sql"):
        assert p.app_owned(path) and not p.managed(path)
        assert p.plan({path:b"old"}, {path:b"new"}, {path:b"business"}) == []


def test_module_seed_first_upgrade_and_preservation(tmp_path):
    folder=tmp_path/"app_modules"
    folder.mkdir()
    (folder/"registry.py").write_text("MODULES = ()")
    (folder/"__init__.py").write_text("")
    (folder/"business.py").write_text("private business code")
    seeds=p.module_seed_snapshot(tmp_path)
    assert set(seeds)==p.MODULE_SEEDS
    first=p.module_seed_decisions(seeds,{})
    assert len(first)==2 and all(d.action=="add" for d in first)
    assert p.module_seed_decisions(seeds,{"app_modules/registry.py":"100644","app_modules/__init__.py":"100644"})==[]
    assert [d.path for d in p.module_seed_decisions(seeds,{"app_modules/registry.py":"100644"})]==["app_modules/__init__.py"]


@pytest.mark.parametrize("observed",[{"APP_MODULES/REGISTRY.PY":"100644"},{"app_modules":"100644"},{"app_modules/registry.py":"120000"},{"app_modules/registry.py/nested":"100644"}])
def test_module_seed_collision_fails_closed(observed):
    with pytest.raises(ValueError):
        p.module_seed_decisions({"app_modules/registry.py":b"seed"},observed)


def test_frontend_build_inputs_are_included_in_upgrade_plan(tmp_path):
    files = {
        "frontend/package.json": b'{"scripts":{"test":"node --test src/example.test.mjs tests/release-page.test.mjs"}}',
        "frontend/src/example.test.mjs": b"// test fixture",
        "frontend/src/hostops-view.mjs": b"export const example = 1",
        "frontend/tests/release-page.test.mjs": b"// release test fixture",
    }
    for relative, content in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    new = p.generated_snapshot(tmp_path)
    assert new == files
    decisions = p.plan({}, new, {})
    assert {d.path: d.result for d in decisions} == files
    assert all(d.action == "add" for d in decisions)
    assert p.plan({}, new, new) == []


@pytest.mark.parametrize("path", [
    "frontend/src/app-modules/custom.test.mjs",
    "frontend/node_modules/example.mjs",
    "frontend/tests/secrets/private.mjs",
    "frontend/tests/private.pem",
    "app/example.mjs",
    "../frontend/tests/example.test.mjs",
])
def test_frontend_mjs_scope_does_not_adopt_app_owned_or_sensitive_files(path):
    assert not p.managed(path)


def test_manage_only_shared_preview_journal_not_host_execution_scripts():
    path = "deploy/macci/preview_journal.py"
    assert p.managed(path)
    assert not p.managed("deploy/macci/runner.py")
    assert not p.managed("deploy/macci/merge_preview.py")
    assert p.plan({}, {path: b"journal"}, {})[0].action == "add"


def test_esm_type_declaration_is_managed_with_its_runtime_module():
    path = "frontend/src/hostops-view.d.mts"
    assert p.managed(path)
    assert not p.managed("frontend/src/app-modules/custom.d.mts")
    assert not p.managed("frontend/node_modules/custom.d.mts")
    assert p.plan({}, {path: b"export function f(): void"}, {})[0].action == "add"
