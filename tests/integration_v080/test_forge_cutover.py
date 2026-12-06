"""Cutover refuses divergent refs and changes after the inspected plan."""

import hashlib
import io
import json

import pytest

from scripts import forge_cutover as cutover
from scripts.forge_migration import MigrationError, git, inventory
from tests.integration_v080.test_forge_migration_tool import source  # noqa: F401


URL = "http://127.0.0.1:3000/fixture/cutover.git"
PREVIEW = "refs/heads/preview"
MAIN = "refs/heads/main"


def test_plan_stages_only_selected_refs_and_preserves_fast_forward(source, tmp_path):
    target = tmp_path / "target.git"
    git(tmp_path, "clone", "--mirror", str(source), str(target))
    refs = inventory(source)["refs"]
    git(target, "update-ref", PREVIEW, refs[MAIN])
    git(source, "update-ref", "refs/heads/unselected", refs[PREVIEW])
    result = cutover.plan(source, target, URL, [PREVIEW, MAIN])
    assert result["refs"] == {
        PREVIEW: {"before": refs[MAIN], "after": refs[PREVIEW]},
        MAIN: {"before": refs[MAIN], "after": refs[MAIN]},
    }
    git(target, "update-ref", MAIN, refs[PREVIEW])
    with pytest.raises(MigrationError, match="not a fast-forward"):
        cutover.plan(source, target, URL, [MAIN])
    with pytest.raises(MigrationError, match="local Gitea target"):
        cutover.plan(source, target, "https://github.com/fixture/cutover.git", [MAIN])


def test_guard_checks_exact_server_advertisement_and_rejects_partial_push(tmp_path):
    plan_path = tmp_path / "plan.json"
    plan = {"schema": 1, "target": URL, "refs": {
        MAIN: {"before": "a"*40, "after": "c"*40},
        PREVIEW: {"before": None, "after": "b"*40},
    }}
    payload = json.dumps(plan).encode()
    plan_path.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    old = "a"*40
    created = f"{PREVIEW} {'b'*40} {PREVIEW} {'0'*40}\n"
    updated = f"{MAIN} {'c'*40} {MAIN} {old}\n"
    cutover.guard(plan_path, digest, io.StringIO(updated + created))
    with pytest.raises(MigrationError, match="approved plan"):
        cutover.guard(plan_path, digest, io.StringIO(updated))
    with pytest.raises(MigrationError, match="changed"):
        cutover.guard(plan_path, digest, io.StringIO(updated.replace(old, "d"*40) + created))
    with pytest.raises(MigrationError, match="SHA-256"):
        cutover.guard(plan_path, "e"*64, io.StringIO(updated + created))
