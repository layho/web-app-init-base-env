"""The one-command preflight produces exact scoped plans without a remote write."""

import hashlib
import json

from scripts import prepare_gitea_enable as tool
from scripts.forge_migration import git, inventory
from tests.integration_v080.test_forge_migration_tool import source  # noqa: F401


def test_preflight_inventory_preserves_active_branch_and_blocks_stacked_pull(source, tmp_path):
    target = tmp_path / "target.git"
    git(tmp_path, "clone", "--mirror", str(source), str(target))
    refs = inventory(source)["refs"]
    head, main = (refs["refs/heads/" + branch] for branch in ("preview", "main"))
    git(source, "update-ref", "refs/heads/work-1", head)
    git(source, "update-ref", "refs/heads/work-2", head)
    issues, pulls = tmp_path / "issues.json", tmp_path / "pulls.json"
    issues.write_text(json.dumps([{"number": 20, "title": "Work", "body": "tracked",
                                   "author": {"login": "fixture"}, "labels": [{"name": "ready"}]}]))
    pulls.write_text(json.dumps([
        {"number": 3, "title": "Change", "body": "Refs #20\nRefs https://github.com/foreign/repo/issues/90",
         "headRefName": "work-1", "headRefOid": head, "baseRefName": "main", "isCrossRepository": False,
         "isDraft": False},
        {"number": 4, "title": "Stack", "body": "", "headRefName": "work-2", "headRefOid": head,
         "baseRefName": "work-1", "isCrossRepository": False, "isDraft": False},
    ]))
    destination = tmp_path / "plan"
    before = inventory(target)
    result = tool.prepare(source, target, issues, pulls, "a"*64, destination)
    assert inventory(target) == before
    assert result["blockers"] == [{"pull": 4, "reason": "draft_or_unapproved_target"},
                                  {"reason": "preview_workflow_missing_or_unreviewed"}]
    plans = json.loads((destination / "refs.json").read_text())
    assert plans["refs"]["refs/heads/work-2"] == {"before": None, "after": head}
    active = json.loads((destination / "active.json").read_text())
    assert [item["number"] for item in active["items"]] == [20, 3]
    assert active["items"][1]["base"] == {"ref": "main", "sha": main}
    assert result["active"] == hashlib.sha256((destination / "active.json").read_bytes()).hexdigest()
    links = json.loads((destination / "relations.json").read_text())
    assert links == {"issues": {"20": {"source_login": "fixture", "source_labels": ["ready"]}},
                     "pull_issue_refs": {"3": [20]}}
