"""W14-A module migration template tests: manifest contract and inventory."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "app-init"))
import module_migration as m


def test_manifest_validation_matrix(tmp_path):
    good = {"schema": 1, "id": "erp", "version": "1.2.3", "sdk_version": 1,
            "name": "ERP 模块", "routes": ["/api/modules/erp/items"],
            "database_role": "erp_role", "owned_paths": ["app_modules/erp"]}
    assert m.validate_manifest(good) == good
    with pytest.raises(m.ModuleError):
        m.validate_manifest({**good, "id": "core"})
    with pytest.raises(m.ModuleError):
        m.validate_manifest({**good, "routes": ["../evil"]})
    with pytest.raises(m.ModuleError):
        m.validate_manifest({**good, "owned_paths": ["app_modules/erp/../../x"]})
    with pytest.raises(m.ModuleError):
        m.validate_manifest({**good, "owned_paths": ["/etc/passwd"]})
    with pytest.raises(m.ModuleError):
        m.validate_manifest({**good, "database_role": "core"})
    with pytest.raises(m.ModuleError):
        m.validate_manifest({**good, "sdk_version": 2})
    with pytest.raises(m.ModuleError):
        m.validate_manifest({**good, "extra": "field"})


def test_template_write_once_and_never_overwrite(tmp_path):
    manifest = m.write_template(tmp_path, "erp", "0.1.0", "ERP", "erp_role")
    assert m.read_manifest(tmp_path, "erp") == manifest
    with pytest.raises(m.ModuleError, match="already exists"):
        m.write_template(tmp_path, "erp", "0.2.0", "ERP", "erp_role")


def test_read_manifest_rejects_tampering(tmp_path):
    m.write_template(tmp_path, "erp", "0.1.0", "ERP", "erp_role")
    path = m.manifest_path(tmp_path, "erp")
    data = json.loads(path.read_text())
    data["owned_paths"] = ["/etc"]
    path.write_text(json.dumps(data))
    with pytest.raises(m.ModuleError, match="app_modules"):
        m.read_manifest(tmp_path, "erp")


def test_inventory_lists_adopted_and_unadopted(tmp_path):
    (tmp_path / "app_modules" / "erp").mkdir(parents=True)
    (tmp_path / "app_modules" / "legacy").mkdir(parents=True)
    m.write_template(tmp_path, "erp", "0.1.0", "ERP", "erp_role")
    listing = m.inventory(tmp_path)
    assert listing["adopted"] == 1
    assert listing["unadopted"] == ["legacy"]
