"""Permanent defect library (Quality Guard QG04).

Every confirmed defect records the incident, root cause, what let it through,
a minimal reproduction, the fixing SHA, the deterministic rule/test that now
guards it and its applicability range. Records are data, not prose: the
registry test asserts each entry resolves to an existing guard.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFECTS_PATH = ROOT / "app" / "verify_defects.json"
GUARD_FIELDS = ("id", "title", "incident", "root_cause", "missed_by",
                "minimal_reproduction", "fixed_sha", "guard_test", "guard_rule",
                "range", "status")


def load(path=DEFECTS_PATH):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("defects"), list):
        raise ValueError("invalid defect library")
    for item in data["defects"]:
        if not isinstance(item, dict) or set(item) != set(GUARD_FIELDS):
            raise ValueError(f"invalid defect entry: {item.get('id')!r}")
        if not isinstance(item["fixed_sha"], str) or not item["fixed_sha"]:
            raise ValueError(f"missing fixing SHA for {item.get('id')!r}")
    return data


def guards():
    """Defect id -> the deterministic guard (test or rule) that owns it."""
    return {item["id"]: item for item in load()["defects"]}
