"""Inventory unfinished delivery from private, offline SQLite backup snapshots."""

import argparse
from contextlib import contextmanager, closing
import json
from pathlib import Path
import re
import sqlite3
import stat
import sys


SHA = re.compile(r"[a-f0-9]{40}")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
EXACT = ("pr", "head", "base", "merge", "tree")


def require_private(path, mode):
    info = path.lstat()
    if not mode(info.st_mode) or info.st_mode & 0o077:
        raise ValueError(f"unsafe snapshot type or permissions: {path.name}")


@contextmanager
def snapshot(path):
    require_private(path, stat.S_ISREG)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError("SQLite sidecar present; supply a standalone backup snapshot")
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        yield db


def rows(db, sql, parameters=()):
    return [dict(row) for row in db.execute(sql, parameters)]


def candidate(record, *, legacy=False):
    result = {key: record.get(key) for key in EXACT}
    if type(result["pr"]) is not int or result["pr"] <= 0:
        raise ValueError("invalid candidate PR number")
    for key in EXACT[1:]:
        if key == "tree" and legacy and result[key] is None:
            continue
        if not isinstance(result[key], str) or not SHA.fullmatch(result[key]):
            raise ValueError("invalid candidate SHA")
    return result


def pending_macci_files(directory, repository):
    require_private(directory, stat.S_ISDIR)
    result = []
    entries = sorted(directory.glob("*.json"))
    if len(entries) > 500:
        raise ValueError("too many files in MacCI outbox snapshot")
    for path in entries:
        require_private(path, stat.S_ISREG)
        if path.stat().st_size > 131072:
            raise ValueError("MacCI outbox snapshot record too large")
        report = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(report, dict) or report.get("schema") != 1:
            raise ValueError("invalid MacCI outbox snapshot record")
        if not isinstance(report.get("repository"), str) or not REPOSITORY.fullmatch(report["repository"]):
            raise ValueError("invalid MacCI outbox snapshot repository")
        if report["repository"] != repository:
            continue
        if report.get("terminal_pending") is True:
            result.append(candidate(report, legacy=True))
        else:
            # Error comments can be queued while fetch failed, before a merge SHA exists.
            result.append({"feedback_pending": True})
    return result


def audit(agent, macci, outbox, journal, repository, project, environment):
    if not REPOSITORY.fullmatch(repository) or environment not in {"preview", "main"}:
        raise ValueError("invalid repository or environment")
    scope = (project, environment)
    with snapshot(agent) as db:
        registration = db.execute(
            "SELECT p.repository FROM projects p JOIN applications a ON a.project=p.id"
            " WHERE a.project=? AND a.environment=?", scope,
        ).fetchone()
        if registration is None or registration[0] != repository:
            raise ValueError("application registration does not match the audited repository")
        executions = rows(db, "SELECT id,state,generation,expires FROM executions WHERE project=?"
                           " AND environment=? AND state IN ('pending','leased') ORDER BY id", scope)
        slots = [candidate(row) for row in rows(db, "SELECT c.pr,c.head,c.base,c.merge,c.tree"
                           " FROM macci_delivery_slots s JOIN macci_candidates c ON c.sequence=s.candidate"
                           " AND c.project=s.project AND c.environment=s.environment"
                           " WHERE s.project=? AND s.environment=?", scope)]
        acknowledgements = db.execute(
            "SELECT count(*) FROM macci_results r JOIN macci_candidates c ON c.sequence=r.candidate"
            " WHERE c.project=? AND c.environment=? AND r.acknowledged=0", scope,
        ).fetchone()[0]
        events = db.execute("SELECT count(*) FROM events WHERE project=? AND environment=?"
                            " AND acknowledged=0", scope).fetchone()[0]
    with snapshot(macci) as db:
        receipts = [candidate(row) | {"agent_pending": row["direct"] != 1, "forge_pending": row["github"] != 1}
                    for row in rows(db, "SELECT pr,head,base,merge,tree,direct,github FROM terminal"
                                    " WHERE repository=? AND (direct IS NOT 1 OR github IS NOT 1)"
                                    " ORDER BY pr, head,base,merge,tree", (repository,))]
    with snapshot(journal) as db:
        pushes = [candidate(row, legacy=True) for row in rows(db,
                  "SELECT pr,head,base,candidate AS merge FROM preview_attempts WHERE state='PENDING' ORDER BY seq")]
        queue = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='integration_jobs'").fetchone()
        jobs = rows(db, "SELECT state,count(*) AS count FROM integration_jobs WHERE state NOT IN"
                    " ('INTEGRATED','CANCELLED') GROUP BY state ORDER BY state") if queue else []
    pending = {"executions": executions, "delivery_slots": slots, "unacknowledged_results": acknowledgements,
               "unacknowledged_events": events,
               "direct_receipts": receipts, "macci_files": pending_macci_files(outbox, repository),
               "unresolved_preview_pushes": pushes, "integration_jobs": jobs}
    return {"repository": repository, "project": project, "environment": environment,
            "observed_pending": any(pending.values()), "pending": pending}


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("agent", "macci", "outbox", "journal"):
        cli.add_argument(name, type=Path)
    for name in ("repository", "project", "environment"):
        cli.add_argument(name)
    try:
        report = audit(**vars(cli.parse_args(argv)))
    except (OSError, ValueError, sqlite3.Error) as error:
        print("runtime audit: " + str(error), file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return int(report["observed_pending"])


if __name__ == "__main__":
    sys.exit(main())
