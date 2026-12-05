"""W10-A dual-environment planning tests: derivation, isolation, registration."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "app-init"))
import dual_environment as d


META = {"repository": "layho/macmini-office-app-panel", "domain": "panel.layho.com",
        "port": 18080, "label": "panel", "title": "Office Panel", "foundation": {}}


def test_derive_pre_domain():
    assert d.derive_pre_domain("panel.layho.com") == "pre-panel.layho.com"
    with pytest.raises(d.PlanError):
        d.derive_pre_domain("pre-panel.layho.com")
    with pytest.raises(d.PlanError):
        d.derive_pre_domain("not a domain")


def test_environment_plan_projects_isolated_values():
    plan = d.environment_plan(META)
    envs = plan["environments"]
    assert envs["main"]["domain"] == "panel.layho.com"
    assert envs["main"]["port"] == 18080
    assert envs["preview"]["domain"] == "pre-panel.layho.com"
    assert envs["preview"]["port"] == 19080
    assert envs["preview"]["workspace"] == "panel-preview"
    assert envs["preview"]["database"] == "panel_preview"
    assert envs["preview"]["public_origin"] == "https://pre-panel.layho.com"
    assert envs["preview"]["provisioned"] is False
    assert envs["main"]["workspace"] != envs["preview"]["workspace"]


def test_plan_rejects_invalid_metadata():
    with pytest.raises(d.PlanError):
        d.environment_plan({**META, "port": 80})
    with pytest.raises(d.PlanError):
        d.environment_plan({**META, "repository": "../bad"})
    with pytest.raises(d.PlanError):
        d.environment_plan({**META, "domain": "pre-x.example.com"})


def test_register_plan_idempotent_and_conflict_refused(tmp_path):
    path = tmp_path / ".app-init.json"
    path.write_text(json.dumps(META))
    plan = d.environment_plan(META)
    registered = d.register_plan(path, plan)
    assert registered["environments"]["preview"]["domain"] == "pre-panel.layho.com"
    # Same plan again: idempotent.
    d.register_plan(path, plan)
    # Different plan: refused, original preserved.
    other = d.environment_plan({**META, "port": 18090})
    with pytest.raises(d.PlanError, match="differs"):
        d.register_plan(path, other)
    assert json.loads(path.read_text())["environments"]["preview"]["port"] == 19080


def test_inventory_existing_lists_only_reviewable_fields(tmp_path):
    path = tmp_path / ".app-init.json"
    path.write_text(json.dumps(META))
    listing = d.inventory_existing(path)
    assert listing["metadata"]["domain"] == "panel.layho.com"
    assert listing["environments"] is None


def test_migration_plan_is_data_only_and_scoped():
    plan = d.migration_plan(META)
    assert plan["provision"]["component"] == "app-environments"
    assert all(path.startswith("/private/var/db/app-environments/panel/")
               for path in plan["provision"]["paths"])
    assert len(plan["provision"]["paths"]) == 2
    assert plan["backup_existing"]["paths"] == [
        "/private/var/db/app-environments/panel/panel-main"]
    assert plan["plan"]["environments"]["preview"]["workspace"] == "panel-preview"
