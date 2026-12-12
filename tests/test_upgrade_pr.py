import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1] / "deploy/app-init"
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("upgrade_pr", ROOT / "upgrade_pr.py")
u = importlib.util.module_from_spec(spec)
spec.loader.exec_module(u)
sys.path.remove(str(ROOT))

A, B, C = "a"*40, "b"*40, "c"*40


def test_official_first_parent_only():
    with patch.object(u, "line", side_effect=[B, B+"\n"+A]), patch.object(u, "release", side_effect=[{"sha": A},{"sha": B}]):
        assert u.verify_source(".", A, B) == ({"sha": A},{"sha": B})
    with patch.object(u, "line", side_effect=[B,B+"\n"+A]):
        with pytest.raises(ValueError, match="official main history"):
            u.verify_source(".", C, B)
    with patch.object(u, "line", return_value=B):
        with pytest.raises(ValueError, match="official main"):
            u.verify_source(".", A, C)


def test_mismatched_metadata():
    values = dict(repository="example/app",domain="app.example.com",label="com.test.app",port=18123,title="Example")
    assert u.validate_params(values,"example/app") == values
    with pytest.raises(ValueError):
        u.validate_params(values,"example/other")
    with pytest.raises(ValueError):
        u.validate_params({**values,"port":True},"example/app")
    with pytest.raises(ValueError):
        u.validate_params({**values,"title":"bad\nname"},"example/app")


def setup_repo(root):
    root.mkdir()
    subprocess.run(["git","init","-q",str(root)],check=True)
    (root/"app").mkdir()
    meta=dict(repository="example/app",domain="app.example.com",label="com.test.app",port=18123,title="Example")
    (root/".app-init.json").write_text(json.dumps(meta))
    (root/"app/project_info.json").write_text('{"name":"Example"}')
    (root/"app/main.py").write_text("old\n")
    (root/"app/business.py").write_text("business\n")
    u.git(root,"add",".")
    u.git(root,"-c","user.name=Test","-c","user.email=test@example.invalid","commit","-qm","fixture")
    return meta,u.line(root,"rev-parse","HEAD")


def test_exact_legacy_reproduction(tmp_path):
    app=tmp_path/"apprepo"
    meta,sha=setup_repo(app)
    generated=tmp_path/"generated"
    generated.mkdir()
    for path in (".app-init.json","app/project_info.json","app/main.py","app/business.py"):
        p=generated/path
        p.parent.mkdir(exist_ok=True)
        p.write_bytes((app/path).read_bytes())
    assert u.legacy_check(app,sha,generated,"example/app",meta)==sha
    (generated/"app/main.py").write_text("wrong\n")
    with pytest.raises(ValueError,match="does not exactly reproduce"):
        u.legacy_check(app,sha,generated,"example/app",meta)


def test_stage_only_owned_files(tmp_path):
    app=tmp_path/"apprepo"
    meta,sha=setup_repo(app)
    (app/"app/business.py").write_text("uncommitted local changes\n")
    decisions=u.planner.plan({"app/main.py":b"old\n"},{"app/main.py":b"new\n"},{"app/main.py":b"old\n"})
    target={"schema":1,"repository":u.FOUNDATION,"sha":B,"version":"0.1.8"}
    commit=u.create_commit(app,sha,decisions,meta,target)
    assert u.line(app,"rev-parse","HEAD")==sha
    assert u.blob(app,commit,"app/business.py")==b"business\n"
    assert u.blob(app,commit,"app/main.py")==b"new\n"
    assert json.loads(u.blob(app,commit,".app-init.json"))["foundation"]==target
    assert (app/"app/main.py").read_bytes()==b"old\n"
    assert (app/"app/business.py").read_bytes()==b"uncommitted local changes\n"
    blocked=u.planner.plan({"app/main.py":b"old\n"},{"app/main.py":b"new\n"},{"app/main.py":b"custom\n"})
    with pytest.raises(ValueError,match="Unresolved"):
        u.create_commit(app,sha,blocked,meta,target)


def test_existing_pr_is_reused_without_push():
    existing={"state":"OPEN","url":"https://github.com/example/app/pull/1"}
    with patch.object(u,"prs",return_value=[existing]),patch.object(u,"git") as git,patch.object(u,"remote_ref") as ref:
        result=u.reuse_or_publish(".","example/app","git@github.com:example/app.git",A,{"sha":B,"version":"0.1.8"},C,{})
        assert result["state"]=="existing_pr"
        git.assert_not_called()
        ref.assert_not_called()


def test_changed_main_stops_push():
    with patch.object(u,"prs",return_value=[]),patch.object(u,"remote_ref",side_effect=[B,C]),patch.object(u,"git") as git:
        with pytest.raises(ValueError,match="Application main advanced"):
            u.reuse_or_publish(".","example/app","git@github.com:example/app.git",A,{"sha":B,"version":"0.1.8"},C,{})
        git.assert_not_called()


def test_verified_historical_template_files_can_be_adopted_without_overwriting_app():
    params = {"repository": "layho/macmini-office-app-panel",
              "domain": "office-panel.layho.com", "port": 25936,
              "label": "com.appinit.dfb8175428c0", "title": "macmini-office-app-panel"}
    path = "app/manual_pr_actions.py"
    historical = b'REPO = "example/web-app"\nORIGIN = "app.example.com"\n'
    rendered = u.render_proven_old_source(historical, params)
    latest = b'REPO = "layho/macmini-office-app-panel"\nORIGIN = "office-panel.layho.com"\n# fixed\n'
    with patch.object(u, "blob", return_value=historical) as read:
        before = u.adopt_verified_template_baselines("source", A, params, {},
                                                      {path: latest}, {path: rendered})
    assert before == {path: rendered}
    read.assert_called_once_with("source", A, path)
    decisions = u.planner.plan(before, {path: latest}, {path: rendered})
    assert len(decisions) == 1
    assert decisions[0].action == "replace"
    assert decisions[0].result == latest


def test_modified_or_untrusted_historical_app_file_stays_blocked():
    params = {"repository": "layho/macmini-office-app-panel",
              "domain": "office-panel.layho.com", "port": 25936,
              "label": "com.appinit.dfb8175428c0", "title": "macmini-office-app-panel"}
    path = "app/manual_pr_actions.py"
    original = b"print('foundation')\n"
    latest = b"print('new')\n"
    local = b"print('app-owned customization')\n"
    with patch.object(u, "blob", return_value=original):
        before = u.adopt_verified_template_baselines("source", A, params, {},
                                                      {path: latest}, {path: local})
    assert before == {}
    decision = u.planner.plan(before, {path: latest}, {path: local})[0]
    assert decision.action == "conflict" and decision.result is None
    # Unknown arbitrary paths must never be adopted, even if content matches.
    with patch.object(u, "blob") as reader:
        before = u.adopt_verified_template_baselines("source", A, params, {},
             {"app/business.py": b"new"}, {"app/business.py": b"old"})
    assert before == {}  # A non-allowlisted path is not adopted or invented.
    reader.assert_not_called()


def test_adoption_handles_all_five_known_panel_legacy_init_gaps():
    params = {"repository": "layho/macmini-office-app-panel",
              "domain": "office-panel.layho.com", "port": 25936,
              "label": "com.appinit.dfb8175428c0", "title": "macmini-office-app-panel"}
    names = u.PROVEN_TEMPLATE_ADOPTIONS
    assert names == {"app/admin_settings.py", "app/feedback_delivery.py",
                     "app/manual_pr_actions.py", "app/pr_conflict_controls.py",
                     "app/pr_draft_controls.py"}
    old = {name: b"foundation-old\n" for name in names}
    new = {name: b"foundation-new\n" for name in names}
    with patch.object(u, "blob", return_value=b"foundation-old\n"):
        before = u.adopt_verified_template_baselines("source", A, params, {}, new, old)
    assert before == old
    decisions = u.planner.plan(before, new, old)
    assert len(decisions) == 5
    assert all(d.action == "replace" for d in decisions)


def test_adoption_does_not_swallow_missing_history_into_false_provenance():
    params = {"repository": "example/app", "domain": "app.example.com",
              "port": 25936, "label": "com.example.webapp", "title": "App"}
    path = "app/admin_settings.py"
    with patch.object(u, "blob", side_effect=ValueError("missing old source")):
        before = u.adopt_verified_template_baselines("source", A, params, {},
                                                      {path: b"new"}, {path: b"old"})
    assert before == {}


def _app_auth_test():
    return (b'def test_project_info_exposes_versioned_design_to_signed_in_users(client):\n'
            b'    data = {"name": "macmini-office-app-panel", "development_loop": [1]}\n'
            b'    guide = {"scope": "application"}\n'
            b'    assert data["name"] == "macmini-office-app-panel"\n'
            b'    assert guide["scope"] == "application"\n'
            b'    assert data["development_loop"]\n')


def test_preserve_application_auth_test_when_only_generator_changes():
    path = "tests/test_auth.py"
    old = {path: b"assert guide['scope'] == 'foundation'\n"}
    new = {path: b"assert guide['scope'] == 'application'\n"}
    current = {path: _app_auth_test()}
    with patch.object(u, "blob", side_effect=[b"same-upstream-test", b"same-upstream-test"]):
        before, after = u.preserve_verified_panel_auth_tests(
            "source", A, B, "layho/macmini-office-app-panel", old, new, current)
    assert before == {} and after == {}
    assert u.planner.plan(before, after, current) == []
    assert current[path] == _app_auth_test()


def test_auth_test_real_upstream_change_is_not_suppressed():
    path = "tests/test_auth.py"
    before = {path: b"old foundation test\n"}
    after = {path: b"new foundation test\n"}
    current = {path: _app_auth_test()}
    with patch.object(u, "blob", side_effect=[b"old source", b"changed source"]):
        old, new = u.preserve_verified_panel_auth_tests(
            "source", A, B, "layho/macmini-office-app-panel", before, after, current)
    assert old == before and new == after


def test_preserve_auth_test_rejects_other_repo_or_unparseable_code():
    path = "tests/test_auth.py"
    old, new = {path: b"old\n"}, {path: b"new\n"}
    with patch.object(u, "blob") as source:
        a, b = u.preserve_verified_panel_auth_tests(
            "source", A, B, "layho/other-app", old, new, {path: _app_auth_test()})
        assert (a, b) == (old, new)
        source.assert_not_called()
    with patch.object(u, "blob", side_effect=[b"old", b"old"]):
        a, b = u.preserve_verified_panel_auth_tests(
            "source", A, B, "layho/macmini-office-app-panel",
            old, new, {path: b"def corrupt(\n"})
        assert (a, b) == (old, new)


def test_preserve_auth_test_requires_app_assertions_not_foundation_acceptance():
    path = "tests/test_auth.py"
    old, new = {path: b"old\n"}, {path: b"new\n"}
    local = _app_auth_test().replace(b'"application"', b'"foundation"')
    with patch.object(u, "blob", side_effect=[b"old", b"old"]):
        a, b = u.preserve_verified_panel_auth_tests(
            "source", A, B, "layho/macmini-office-app-panel", old, new,
            {path: local})
    assert (a, b) == (old, new)


def test_inventory_blocks_case_alias_and_preserves_business_files():
    def entry(path, mode="100644"):
        return (mode+" blob "+"a"*40+"\t"+path+"\0").encode()
    before = {"app/core.py": b"old"}
    after = {"app/core.py": b"new", "app/new.py": b"new"}
    decisions = u.planner.plan(before, after, before)
    with patch.object(u,"git",return_value=entry("app/core.py")+entry("app/business.py")):
        assert u.verify_upgrade_inventory(".",A,B,before,after,decisions)["ok"]
    with patch.object(u,"git",return_value=entry("app/core.py")+entry("app/NEW.py")):
        assert not u.verify_upgrade_inventory(".",A,B,before,after,decisions)["ok"]
    with patch.object(u,"git",return_value=entry("App/business.py")+entry("app/core.py")):
        assert not u.verify_upgrade_inventory(".",A,B,before,after,decisions)["ok"]


@pytest.mark.parametrize("path", [
    "frontend/tests/diagnostics-page.test.mjs",
    "frontend/tests/release-page.test.mjs",
])
def test_repaired_frontend_test_adopts_exact_omitted_old_source(path):
    params = dict(repository="example/app", domain="app.example.com",
                  label="com.test.app", port=18123, title="Example")
    historical = b"// historical upstream test\n"
    latest = b"// historical upstream test\n// new regression\n"
    with patch.object(u, "blob", return_value=historical) as read:
        before = u.adopt_verified_template_baselines("source", A, params, {},
                                                    {path: latest}, {path: historical})
    read.assert_called_once_with("source", A, path)
    assert before == {path: historical}
    decisions = u.planner.plan(before, {path: latest}, {path: historical})
    assert len(decisions) == 1
    assert decisions[0].action == "replace"
    assert decisions[0].result == latest


@pytest.mark.parametrize("path,local,missing", [
    ("frontend/tests/release-page.test.mjs", b"// local edit", False),
    ("frontend/tests/release-page.test.mjs", b"// historical", True),
    ("frontend/tests/business.test.mjs", b"// historical", False),
])
def test_repaired_frontend_test_never_adopts_unproven_local_content(path, local, missing):
    params = dict(repository="example/app", domain="app.example.com",
                  label="com.test.app", port=18123, title="Example")
    with patch.object(u, "blob", return_value=b"// historical",
                      side_effect=ValueError("missing") if missing else None):
        before = u.adopt_verified_template_baselines("source", A, params, {},
                                                    {path: b"// new"}, {path: local})
    assert before == {}
    decisions = u.planner.plan(before, {path: b"// new"}, {path: local})
    assert len(decisions) == 1 and decisions[0].action == "conflict"
    assert decisions[0].result is None


@pytest.mark.parametrize("path", [
    "app/control_events/trusted_read.py",
    "app/control_deploy/engine.py",
    "app/control_identity/lease.py",
    "app/control_lifecycle/service.py",
    "app/control_upgrade/service.py",
    "deploy/macci/preview_journal.py",
])
def test_repaired_control_packages_adopt_only_verified_old_source(path):
    params = dict(repository="example/app", domain="app.example.com",
                  label="com.test.app", port=18123, title="Example")
    old = b"# official old\n"
    new = b"# official new\n"
    with patch.object(u, "blob", return_value=old):
        before = u.adopt_verified_template_baselines("source", A, params, {},
                                                      {path: new}, {path: old})
        assert before == {path: old}
        assert u.planner.plan(before, {path: new}, {path: old})[0].action == "replace"
        local = b"# custom\n"
        before = u.adopt_verified_template_baselines("source", A, params, {},
                                                      {path: new}, {path: local})
        assert before == {}
        assert u.planner.plan(before, {path: new}, {path: local})[0].action == "conflict"


OLD_IDS = ("start", "feedback", "foundation", "restore")
NEW_IDS = OLD_IDS + ("api-sync",)


def _section(section_id, title=None):
    return {"id": section_id, "title": title or section_id,
            "steps": [{"detail": "check the service"}]}


def _project(section_ids, loop_ids=("develop",), titles=None):
    titles = titles or {}
    body = {
        "name": "Hunter",
        "summary": "business summary",
        "tasks": ["keep-me"],
        "operating_guide": {
            "scope": "application",
            "sections": [_section(item, titles.get(item)) for item in section_ids],
        },
        "development_loop": [{"id": item, "title": item} for item in loop_ids],
    }
    return (json.dumps(body, ensure_ascii=False, indent=2) + "\n").encode()


def _auth_source(section_ids):
    quoted = ", ".join('"%s"' % item for item in section_ids)
    return (
        "def test_project_info_exposes_versioned_design_to_signed_in_users(client):\n"
        "    data = client.get('/api/v1/project-info').json()\n"
        "    guide = data['operating_guide']\n"
        '    assert guide["scope"] == "application"\n'
        '    assert len(guide["sections"]) == %d\n'
        '    assert {%s} == {row["id"] for row in guide["sections"]}\n'
        '    assert data["development_loop"] and all(row["id"] != "publish-main" for row in data["development_loop"])\n'
        '    assert all(section["steps"] for section in guide["sections"])\n'
        '    assert "app_development_loop" not in json.loads((Path(__file__).resolve().parents[1] / "app/project_info.json").read_text())\n'
        % (len(section_ids), quoted)
    )


def _guide_dirs(tmp_path, old, new):
    old_dir, new_dir = tmp_path / "old", tmp_path / "new"
    for folder, payload in ((old_dir, old), (new_dir, new)):
        (folder / "app").mkdir(parents=True)
        (folder / "app/project_info.json").write_bytes(payload)
    return old_dir, new_dir


def _blob_map(mapping):
    def read(_app, _sha, path):
        if path not in mapping:
            raise ValueError(path)
        return mapping[path]
    return read


def _replace_test(current, proposed):
    return u.planner.Decision("tests/test_auth.py", "replace", "rendered test changed",
                              current, proposed, current, proposed)


def test_auth_test_accepts_matching_guide_and_rejects_a_broken_shape():
    info = _project(NEW_IDS)
    source = _auth_source(NEW_IDS).encode()
    assert u.auth_test_accepts_guide(source, info) is True
    assert u.auth_test_accepts_guide(source, _project(OLD_IDS)) is False
    assert u.auth_test_accepts_guide(source, _project(NEW_IDS, loop_ids=("develop", "publish-main"))) is False
    unknown = _auth_source(NEW_IDS).replace(
        '    assert guide["scope"] == "application"\n',
        '    assert guide["scope"] == "application"\n    assert guide["title"] == "fixed"\n',
    )
    assert u.auth_test_accepts_guide(unknown.encode(), info) is None
    assert u.auth_test_accepts_guide(b"def (\n", info) is None


def _with_title(source, title):
    return source.replace(
        "    data = client.get('/api/v1/project-info').json()\n",
        "    data = client.get('/api/v1/project-info').json()\n"
        '    assert data["name"] == "%s"\n' % title,
    )


def _file_compare_auth():
    return (
        "def test_project_info_exposes_versioned_design_to_signed_in_users(client):\n"
        "    data = response.json()\n"
        "    info_file = Path(__file__).resolve().parents[1] / \"app/project_info.json\"\n"
        "    expected = json.loads(info_file.read_text(encoding=\"utf-8\"))\n"
        "    design_keys = {\"name\", \"summary\", \"architecture\", \"workflow\", \"tasks\",\n"
        "                   \"operating_guide\", \"development_loop\"}\n"
        "    assert {key: data[key] for key in design_keys & data.keys()} == {\n"
        "        key: expected[key] for key in design_keys & expected.keys()\n"
        "    }\n"
    )


def test_file_compared_guide_test_stages_a_matching_app_and_keeps_a_custom_one(tmp_path):
    source = _file_compare_auth().encode()
    assert u.auth_test_accepts_guide(source, _project(NEW_IDS)) is True
    assert u.auth_test_accepts_guide(source, _project(OLD_IDS)) is True
    old, new = _project(OLD_IDS), _project(NEW_IDS)
    old_dir, new_dir = _guide_dirs(tmp_path, old, new)
    current_test = _auth_source(OLD_IDS).encode()
    with patch.object(u, "blob", side_effect=_blob_map({
            "app/project_info.json": old, "tests/test_auth.py": current_test})):
        staged = u.foundation_guide("app", A, old_dir, new_dir,
                                    (_replace_test(current_test, source),))
    assert json.loads(staged)["operating_guide"]["sections"][-1]["id"] == "api-sync"
    custom = _project(("start", "billing"))
    with patch.object(u, "blob", side_effect=_blob_map({
            "app/project_info.json": custom, "tests/test_auth.py": current_test})):
        assert u.foundation_guide("app", A, old_dir, new_dir,
                                  (_replace_test(current_test, source),)) is None


def test_title_that_is_the_project_info_path_is_not_a_guide_contract():
    source = _with_title(_auth_source(NEW_IDS), "app/project_info.json").encode()
    assert u.auth_test_accepts_guide(source, _project(NEW_IDS)) is True
    assert u.auth_test_accepts_guide(source, _project(OLD_IDS)) is False
    loop = _auth_source(NEW_IDS)
    assert "app/project_info.json" in loop
    assert u.auth_test_accepts_guide(loop.encode(), _project(NEW_IDS)) is True
    present = json.loads(_project(NEW_IDS))
    present["app_development_loop"] = []
    present_bytes = (json.dumps(present, ensure_ascii=False, indent=2) + "\n").encode()
    assert u.auth_test_accepts_guide(loop.encode(), present_bytes) is False


def test_substituted_title_containing_guide_is_not_a_guide_contract():
    source = _with_title(_auth_source(NEW_IDS), "Team guide").encode()
    assert u.auth_test_accepts_guide(source, _project(NEW_IDS)) is True
    assert u.auth_test_accepts_guide(source, _project(OLD_IDS)) is False
    unknown = _with_title(_auth_source(NEW_IDS), "Team guide").replace(
        '    assert guide["scope"] == "application"\n',
        '    assert guide["scope"] == "application"\n    assert guide["title"] == "fixed"\n',
    )
    assert u.auth_test_accepts_guide(unknown.encode(), _project(NEW_IDS)) is None


def test_title_containing_guide_still_stages_and_still_blocks(tmp_path):
    old, new = _project(OLD_IDS), _project(NEW_IDS)
    old_dir, new_dir = _guide_dirs(tmp_path, old, new)
    current_test = _with_title(_auth_source(NEW_IDS), "Team guide").encode()
    with patch.object(u, "blob", side_effect=_blob_map({
            "app/project_info.json": old, "tests/test_auth.py": current_test})):
        staged = u.foundation_guide("app", A, old_dir, new_dir, ())
    assert json.loads(staged)["operating_guide"]["sections"][-1]["id"] == "api-sync"
    custom = _project(("start", "billing"))
    old_test = _with_title(_auth_source(OLD_IDS), "Team guide").encode()
    proposed = _with_title(_auth_source(NEW_IDS), "Team guide").encode()
    with patch.object(u, "blob", side_effect=_blob_map({
            "app/project_info.json": custom, "tests/test_auth.py": old_test})):
        assert u.foundation_guide("app", A, old_dir, new_dir,
                                  (_replace_test(old_test, proposed),)) is False


def test_foundation_guide_stages_the_shape_required_by_the_updated_test(tmp_path):
    old, new = _project(OLD_IDS), _project(NEW_IDS)
    old_dir, new_dir = _guide_dirs(tmp_path, old, new)
    current_test = _auth_source(OLD_IDS).encode()
    proposed = _auth_source(NEW_IDS).encode()
    with patch.object(u, "blob", side_effect=_blob_map({
            "app/project_info.json": old, "tests/test_auth.py": current_test})):
        staged = u.foundation_guide("app", A, old_dir, new_dir,
                                    (_replace_test(current_test, proposed),))
    document = json.loads(staged)
    assert document["operating_guide"]["sections"][-1]["id"] == "api-sync"
    assert document["name"] == "Hunter"
    assert document["tasks"] == ["keep-me"]
    assert "app_development_loop" not in document


def test_foundation_guide_stages_when_the_existing_test_already_requires_it(tmp_path):
    old, new = _project(OLD_IDS), _project(NEW_IDS)
    old_dir, new_dir = _guide_dirs(tmp_path, old, new)
    current_test = _auth_source(NEW_IDS).encode()
    with patch.object(u, "blob", side_effect=_blob_map({
            "app/project_info.json": old, "tests/test_auth.py": current_test})):
        staged = u.foundation_guide("app", A, old_dir, new_dir, ())
    assert json.loads(staged)["operating_guide"]["sections"][-1]["id"] == "api-sync"


def test_foundation_guide_does_not_stage_a_shape_the_current_test_rejects(tmp_path):
    old, new = _project(OLD_IDS), _project(NEW_IDS)
    old_dir, new_dir = _guide_dirs(tmp_path, old, new)
    current_test = _auth_source(OLD_IDS).encode()
    with patch.object(u, "blob", side_effect=_blob_map({
            "app/project_info.json": old, "tests/test_auth.py": current_test})):
        assert u.foundation_guide("app", A, old_dir, new_dir, ()) is None


def test_customized_guide_blocks_only_when_the_same_commit_updates_the_test(tmp_path):
    old, new = _project(OLD_IDS), _project(NEW_IDS)
    custom = _project(("start", "billing"))
    old_dir, new_dir = _guide_dirs(tmp_path, old, new)
    current_test = _auth_source(OLD_IDS).encode()
    proposed = _auth_source(NEW_IDS).encode()
    with patch.object(u, "blob", side_effect=_blob_map({
            "app/project_info.json": custom, "tests/test_auth.py": current_test})):
        assert u.foundation_guide("app", A, old_dir, new_dir, ()) is None
        blocked = u.foundation_guide("app", A, old_dir, new_dir,
                                     (_replace_test(current_test, proposed),))
    assert blocked is False


def test_unchanged_foundation_guide_keeps_a_custom_edit(tmp_path):
    old = _project(OLD_IDS)
    parsed = json.loads(old)
    parsed["summary"] = "template summary"
    new = (json.dumps(parsed, ensure_ascii=False, indent=2) + "\n").encode()
    custom = json.loads(old)
    custom["operating_guide"]["sections"][0]["title"] = "App renamed this section"
    custom = (json.dumps(custom, ensure_ascii=False, indent=2) + "\n").encode()
    old_dir, new_dir = _guide_dirs(tmp_path, old, new)
    with patch.object(u, "blob", side_effect=_blob_map({
            "app/project_info.json": custom,
            "tests/test_auth.py": _auth_source(OLD_IDS).encode()})):
        assert u.foundation_guide("app", A, old_dir, new_dir, ()) is None


def test_wording_only_guide_update_is_staged_when_ids_still_match(tmp_path):
    old = _project(NEW_IDS)
    new = _project(NEW_IDS, titles={"api-sync": "05 · API 同步异常与性能诊断"})
    old_dir, new_dir = _guide_dirs(tmp_path, old, new)
    with patch.object(u, "blob", side_effect=_blob_map({
            "app/project_info.json": old,
            "tests/test_auth.py": _auth_source(NEW_IDS).encode()})):
        staged = u.foundation_guide("app", A, old_dir, new_dir, ())
    sections = json.loads(staged)["operating_guide"]["sections"]
    assert sections[-1]["title"] == "05 · API 同步异常与性能诊断"
    assert [row["id"] for row in sections] == list(NEW_IDS)
    assert json.loads(staged)["tasks"] == ["keep-me"]


def test_foundation_guide_does_not_stage_publish_main(tmp_path):
    old = _project(NEW_IDS)
    new = _project(NEW_IDS, loop_ids=("develop", "publish-main"))
    old_dir, new_dir = _guide_dirs(tmp_path, old, new)
    with patch.object(u, "blob", side_effect=_blob_map({
            "app/project_info.json": old,
            "tests/test_auth.py": _auth_source(NEW_IDS).encode()})):
        assert u.foundation_guide("app", A, old_dir, new_dir, ()) is None


def test_invalid_project_info_does_not_block_the_upgrade(tmp_path):
    old, new = _project(OLD_IDS), _project(NEW_IDS)
    old_dir, new_dir = _guide_dirs(tmp_path, old, new)
    proposed = _auth_source(NEW_IDS).encode()
    current_test = _auth_source(OLD_IDS).encode()
    with patch.object(u, "blob", side_effect=_blob_map({
            "app/project_info.json": b"not-json",
            "tests/test_auth.py": current_test})):
        assert u.foundation_guide("app", A, old_dir, new_dir,
                                  (_replace_test(current_test, proposed),)) is None


def test_create_commit_writes_guide_without_touching_business_files(tmp_path):
    app = tmp_path / "apprepo"
    meta, sha = setup_repo(app)
    decisions = u.planner.plan({"app/main.py": b"old\n"}, {"app/main.py": b"new\n"},
                               {"app/main.py": b"old\n"})
    target = {"schema": 1, "repository": u.FOUNDATION, "sha": B, "version": "0.8.9"}
    guide = _project(NEW_IDS)
    commit = u.create_commit(app, sha, decisions, meta, target, project_info=guide)
    assert u.line(app, "rev-parse", "HEAD") == sha
    assert u.blob(app, commit, "app/project_info.json") == guide
    assert u.blob(app, commit, "app/business.py") == b"business\n"
    assert u.blob(app, commit, "app/main.py") == b"new\n"
    assert (app / "app/business.py").read_bytes() == b"business\n"
    assert (app / "app/project_info.json").read_text() == '{"name":"Example"}'
    with pytest.raises(ValueError, match="Unsafe project guide"):
        u.create_commit(app, sha, decisions, meta, target, project_info=b"")
    with pytest.raises(ValueError, match="Unsafe project guide"):
        u.create_commit(app, sha, decisions, meta, target, project_info="text")
