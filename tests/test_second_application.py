"""A2 second-application reuse: the generated-app static gate and ownership.

Builds a real generated-application tree from this repository's own sources
(the same files the app-init copies), then asserts the static validation gate
and the upgrade ownership preflight behave for a second application without
needing a remote repository or elevated privileges.
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name, relative):
    source = ROOT / relative
    spec = importlib.util.spec_from_file_location(name, source)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


app_init = load("app_init_module", "deploy/app-init/app_init.py")
preflight = load("preflight_module", "deploy/app-init/ownership_preflight.py")

BASE_SHA = "a" * 40
CANDIDATE_SHA = "b" * 40
REQUIRED = ("app/main.py", "requirements.txt", "frontend/src/main.tsx",
            "frontend/package.json", "app/project_info.json", "app/release_notes.json")


def build_generated_app(target):
    """Copy the runtime files a second application needs from this repo."""
    for relative in REQUIRED:
        source = ROOT / relative
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(source.read_bytes())
    for folder in ("app", "app_modules", "deploy", "scripts", "tests"):
        for source in (ROOT / folder).rglob("*.py"):
            if "__pycache__" in str(source):
                continue
            relative = source.relative_to(ROOT)
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(source.read_bytes())
    project = json.loads((target / "app/project_info.json").read_text(encoding="utf-8"))
    project["name"] = "Second Application"
    (target / "app/project_info.json").write_text(json.dumps(project, ensure_ascii=False), encoding="utf-8")
    return target


def test_second_application_passes_the_generated_app_gate(tmp_path):
    target = build_generated_app(tmp_path / "second")
    app_init.validate_generated_application(target)  # must not raise


def test_gate_rejects_missing_files_and_broken_imports(tmp_path):
    target = build_generated_app(tmp_path / "second")
    (target / "requirements.txt").unlink()
    with pytest.raises(RuntimeError, match="requirements.txt"):
        app_init.validate_generated_application(target)

    broken = build_generated_app(tmp_path / "broken")
    (broken / "app" / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="语法错误"):
        app_init.validate_generated_application(broken)

    missing = build_generated_app(tmp_path / "missing")
    (missing / "app" / "needs_module.py").write_text("from .missing_helper import x\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="missing_helper"):
        app_init.validate_generated_application(missing)


def test_ownership_preflight_protects_application_modules(tmp_path):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    for tree in (baseline, candidate):
        module = tree / "app_modules" / "erp"
        module.mkdir(parents=True)
        (module / "module.json").write_text('{"id": "erp"}', encoding="utf-8")
    # The application owns its module directory: a foundation upgrade may not
    # rewrite it, and the change must be preserved rather than applied.
    (candidate / "app_modules" / "erp" / "module.json").write_text('{"id": "erp", "x": 1}', encoding="utf-8")
    changes = preflight.describe_tree_changes(baseline, candidate)
    report = preflight.check({
        "baseline_sha": BASE_SHA,
        "candidate_sha": CANDIDATE_SHA,
        "kind": "foundation-upgrade",
        "policy": {
            "schema": 1, "origin": "trusted-caller",
            "foundation": ["app/main.py"],
            "app": ["app_modules/"],
            "protected": [],
        },
        "template_paths": ["app/main.py"],
        "observed_files": [],
        "changes": changes,
    })
    decision = next(item for item in report["decisions"] if item["path"].endswith("module.json"))
    assert decision["verdict"] in {"preserve", "reject"}
    assert report["ok"] is False or decision["verdict"] == "preserve"
