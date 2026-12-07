"""One-shot read-only switch helper for the local foundation repository.

plan delegates to scripts/forge_cutover.py. verify and rollback only read a
saved plan. This file never pushes, never edits launchd, and never stops a service.
The only writer remains scripts/forge_cutover.py apply, and it stays unused
until the listed authorization is present.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ORIGIN = "http://127.0.0.1:3000/layho/web-app-init-base-env.git"
REFS = ("refs/heads/main", "refs/heads/preview")
# Exact launchd binding. Do not set the fixture branch overrides.
ACTIVATE_ENV = {
    "MACCI_FORGE_API": "http://127.0.0.1:3000",
    "MACCI_ISOLATED_REPO": "layho/web-app-init-base-env",
}
CREDENTIAL = "~/.config/v080-gitea/token"
ROOT = Path(__file__).resolve().parent.parent


def _cutover():
    return Path(__file__).resolve().parent / "forge_cutover.py"


def plan(source, target, manifest):
    if manifest.exists():
        raise SystemExit("manifest already exists")
    completed = subprocess.run(
        [sys.executable, str(_cutover()), "plan", str(source), str(target), ORIGIN, str(manifest), *REFS],
        check=False, cwd=ROOT)
    return completed.returncode


def _load(path):
    raw = path.read_bytes()
    if len(raw) > 262144:
        raise SystemExit("plan is too large")
    data = json.loads(raw)
    if data.get("schema") != 1 or data.get("target") != ORIGIN:
        raise SystemExit("plan is not the local foundation target")
    if set(data.get("refs") or {}) != set(REFS):
        raise SystemExit("plan refs are not main and preview")
    return raw, data


def _edges(data):
    edges = {}
    for ref in REFS:
        row = (data.get("refs") or {}).get(ref)
        if not isinstance(row, dict) or not isinstance(row.get("after"), str):
            raise SystemExit("plan ref is incomplete")
        before = row.get("before")
        if before is not None and not isinstance(before, str):
            raise SystemExit("plan ref is incomplete")
        edges[ref] = (before, row["after"])
    return edges


def verify(manifest):
    raw, data = _load(manifest)
    edges = _edges(data)
    print(json.dumps({"sha256": hashlib.sha256(raw).hexdigest(),
                      "before": {ref: edges[ref][0] for ref in REFS},
                      "after": {ref: edges[ref][1] for ref in REFS}},
                     sort_keys=True))
    return 0


def rollback(manifest):
    """Record the previous SHAs. A reverse update is not a fast-forward, so it is not pushed."""
    _raw, data = _load(manifest)
    edges = _edges(data)
    print(json.dumps({
        "action": "config_only",
        "activate_env": ACTIVATE_ENV,
        "credential_file": CREDENTIAL,
        "forbid_env": ["MACCI_ISOLATED_PREVIEW", "MACCI_ISOLATED_MAIN"],
        "remove_env": ["MACCI_FORGE_API", "MACCI_ISOLATED_REPO"],
        "restore_refs_not_pushed": {ref: edges[ref][0] for ref in REFS},
        "github_remains": "git@github.com:layho/web-app-init-base-env.git",
    }, sort_keys=True))
    return 0


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("plan")
    prepare.add_argument("source", type=Path)
    prepare.add_argument("target", type=Path)
    prepare.add_argument("manifest", type=Path)
    check = commands.add_parser("verify")
    check.add_argument("manifest", type=Path)
    undo = commands.add_parser("rollback")
    undo.add_argument("manifest", type=Path)
    args = parser.parse_args(argv)
    if args.command == "plan":
        return plan(args.source, args.target, args.manifest)
    if args.command == "verify":
        return verify(args.manifest)
    return rollback(args.manifest)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
