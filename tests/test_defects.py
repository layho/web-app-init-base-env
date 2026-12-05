"""Defect library registry tests: records resolve to real guards."""
from pathlib import Path

import pytest

from app import defects

REPO = Path(__file__).resolve().parents[1]


def test_defect_library_schema_and_first_batch():
    data = defects.load()
    assert data["schema"] == 1
    ids = [item["id"] for item in data["defects"]]
    assert len(ids) == len(set(ids))
    assert {"D-001", "D-002", "D-003", "D-004"} <= set(ids)


def test_guard_tests_exist_in_the_tree():
    for item in defects.load()["defects"]:
        if item["fixed_sha"].startswith("PENDING_"):
            continue  # the guard lands together with its own PR
        guard = item["guard_test"]
        path = Path(guard.split("::")[0])
        assert (REPO / path).is_file(), f"{item['id']} guard test missing: {guard}"
        assert (REPO / path).read_text().count(guard.split("::")[-1]) > 0, item["id"]


def test_fixed_shas_are_well_formed_or_explicitly_pending():
    import re
    sha = re.compile(r"[0-9a-f]{40}\Z")
    for item in defects.load()["defects"]:
        assert (sha.fullmatch(item["fixed_sha"]) or item["fixed_sha"].startswith("PENDING_")
                or item["fixed_sha"].startswith("host-")), item["id"]
