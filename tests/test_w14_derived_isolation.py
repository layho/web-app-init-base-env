"""Two isolated derived apps keep their own manifests, and upgrades do not take business files."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "app-init"))
import module_migration as migration
import upgrade_plan


def test_two_apps_do_not_see_each_others_modules(tmp_path):
    panel = tmp_path / "panel"
    office = tmp_path / "office"
    migration.write_template(panel, "erp", "1.0.0", "ERP", "erp_role")
    migration.write_template(office, "notes", "1.0.0", "Notes", "notes_role")
    assert [item["directory"] for item in migration.inventory(panel)["modules"]] == ["erp"]
    assert [item["directory"] for item in migration.inventory(office)["modules"]] == ["notes"]
    assert migration.inventory(panel)["unadopted"] == []
    assert migration.inventory(office)["unadopted"] == []
    with pytest.raises(migration.ModuleError, match="already exists"):
        migration.write_template(panel, "erp", "9.0.0", "ERP", "erp_role")
    with pytest.raises(migration.ModuleError):
        migration.read_manifest(office, "erp")
    ledger = panel / "app_modules" / "erp" / "ledger.txt"
    ledger.write_text("panel-only\n", encoding="utf-8")
    decisions = upgrade_plan.plan(
        {"app/main.py": b"old\n", "app_modules/erp/ledger.txt": b"template\n"},
        {"app/main.py": b"new\n", "app_modules/erp/ledger.txt": b"replaced\n"},
        {"app/main.py": None},
    )
    assert [(item.path, item.action) for item in decisions] == [("app/main.py", "conflict")]
    assert ledger.read_text(encoding="utf-8") == "panel-only\n"
    assert not (office / "app_modules" / "erp").exists()
    assert migration.read_manifest(office, "notes")["id"] == "notes"
