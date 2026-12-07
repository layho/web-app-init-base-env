"""Generate the scoped, reviewable inputs for the foundation Gitea maintenance window."""

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from app.pr_tracking import explicit_issue_refs
from scripts import forge_active_import, forge_cutover
from scripts.forge_migration import MigrationError, git_result, inventory


REPO = "layho/web-app-init-base-env"
TARGET = "http://127.0.0.1:3000/" + REPO + ".git"
WORKFLOW = ".gitea/workflows/delivery-ci.yml"
PORTABLE_SHA = re.compile(r"[0-9a-f]{64}")
ISSUE_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/[0-9]+", re.I)


def links(body):
    scoped = ISSUE_URL.sub(lambda m: m[0] if m[1].lower() == REPO.lower() else " ", body)
    return explicit_issue_refs(scoped)


def write_private(path, value):
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    return hashlib.sha256(payload).hexdigest()


def prepare(source, target, issue_snapshot, pull_snapshot, reviewed_workflow, destination):
    if not PORTABLE_SHA.fullmatch(reviewed_workflow):
        raise MigrationError("invalid independently reviewed workflow SHA-256")
    issues = json.loads(issue_snapshot.read_text(encoding="utf-8"))
    pulls = json.loads(pull_snapshot.read_text(encoding="utf-8"))
    if not isinstance(issues, list) or not isinstance(pulls, list):
        raise MigrationError("open issue and pull snapshots must be lists")
    refs = inventory(source)["refs"]
    selected = {"refs/heads/main", "refs/heads/preview"}
    blocked = []
    items = []
    associations = {}
    actors = {}

    for row in issues:
        issue = row["number"]
        actor = (row.get("author") or {}).get("login")
        labels = sorted(label["name"] for label in row.get("labels", []))
        items.append({"kind": "issue", "number": issue, "title": row["title"], "body": row["body"] or ""})
        actors[str(issue)] = {"source_login": actor, "source_labels": labels}
    for row in pulls:
        number, head_ref, base_ref = (row[key] for key in ("number", "headRefName", "baseRefName"))
        head, base = (refs.get("refs/heads/" + name) for name in (head_ref, base_ref))
        if row["isCrossRepository"] is not False or head is None or head != row["headRefOid"]:
            blocked.append({"pull": number, "reason": "foreign_or_moved_head"})
            continue
        # Keep a verified work branch even when its PR cannot be transferred.
        selected.add("refs/heads/" + head_ref)
        if row["isDraft"] is not False or base_ref not in {"main", "preview"} or base is None:
            blocked.append({"pull": number, "reason": "draft_or_unapproved_target"})
            continue
        body = row["body"] or ""
        items.append({"kind": "pull", "number": number, "title": row["title"], "body": body,
                      "head": {"ref": head_ref, "sha": head}, "base": {"ref": base_ref, "sha": base}})
        associations[str(number)] = links(body)

    ref_plan = forge_cutover.plan(source, target, TARGET, sorted(selected))
    workflow = git_result(source, "show", "refs/heads/preview:" + WORKFLOW, allowed=(128,), text=False)
    observed = hashlib.sha256(workflow.stdout).hexdigest() if workflow.returncode == 0 else None
    if observed != reviewed_workflow:
        blocked.append({"reason": "preview_workflow_missing_or_unreviewed"})
    destination.mkdir(mode=0o700)
    refs_digest = write_private(destination / "refs.json", ref_plan)
    active = {"schema": 1, "source": REPO, "target": REPO, "items": items}
    active_file = destination / "active.json"
    active_digest = write_private(active_file, active)
    forge_active_import.read_plan(active_file, active_digest)
    relations_digest = write_private(destination / "relations.json",
                                     {"issues": actors, "pull_issue_refs": associations})
    summary = {"refs": refs_digest, "active": active_digest, "relations": relations_digest,
               "observed_workflow_sha256": observed, "blockers": blocked,
               "issues": len(issues), "pulls": len(pulls), "selected_refs": len(selected)}
    write_private(destination / "preflight.json", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("source", "target", "issue_snapshot", "pull_snapshot"):
        parser.add_argument(field, type=Path)
    parser.add_argument("reviewed_workflow")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args(argv)
    try:
        report = prepare(**vars(args))
    except (MigrationError, KeyError, TypeError, ValueError, OSError) as exc:
        print("Gitea enable preflight: " + str(exc), file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return int(bool(report["blockers"]))


if __name__ == "__main__":
    sys.exit(main())
