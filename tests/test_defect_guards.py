"""Permanent regression guards for every recorded historical defect (W03-A/A4).

Each defect record names the exact guard test that must keep running forever.
This meta-check fails when a guard is renamed, removed or detached from the
recorded defect, so the defect library can never drift silently.
"""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFECTS = json.loads((ROOT / "app" / "verify_defects.json").read_text(encoding="utf-8"))
ITEMS = DEFECTS if isinstance(DEFECTS, list) else DEFECTS.get("defects", [])


def split_guard(target):
    parts = target.split("::")
    return parts[0], parts[1:]


def test_every_defect_has_a_resolvable_guard():
    assert ITEMS, "the defect library is empty"
    for item in ITEMS:
        defect = item.get("id")
        target = item.get("guard_test") or ""
        path, names = split_guard(target)
        source = ROOT / path
        assert source.is_file(), f"{defect}: guard file missing: {path}"
        text = source.read_text(encoding="utf-8", errors="replace")
        if not names:
            continue
        for name in names:
            found = re.search(rf"def {re.escape(name)}\(", text) or \
                re.search(rf"class {re.escape(name)}\b", text)
            assert found, f"{defect}: guard test {name} not found in {path}"


def test_fixed_defects_carry_a_pinned_fix_reference():
    for item in ITEMS:
        if item.get("status") != "fixed":
            continue
        fixed = str(item.get("fixed_sha") or "")
        assert fixed and "PENDING" not in fixed, (
            f"{item.get('id')}: fixed defect has no concrete fix reference")
