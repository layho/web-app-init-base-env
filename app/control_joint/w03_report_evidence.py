"""Read-only W03 report verification for the isolated scheduler.

A durable report hash or a success flag is insufficient. The server must
supply the original signed report, the current signer must still verify,
and the same W01 transaction must contain its consumed nonce and report.
This verifies a report submission, NOT real host execution or MacCI release
authority. Expired or unavailable original proofs remain unknown.
"""
from contextlib import closing
from pathlib import Path
import json
import sqlite3
import time

from app.control_authz.canonical import idempotency_digest
from app.control_authz.errors import AuthError
from app.control_events.auth_bind import document_for_report, report_business_digest
from app.control_events.auth_state import load_state
from app.control_events.engine import Engine
from app.control_events.errors import ControlError
from app.control_events.outbox import validate_report
from app.control_diagnostics.safe_io import UnsafePath
from app.control_diagnostics.sqlite_fd import verified_sqlite_copy
from app.control_scheduler.candidate import candidate_id, require_sha
from app.control_scheduler.errors import SchedulerError


def inspect_signed_test_report(engine, report, *, app_id, task_id, run_id,
                               head, base, merge, tree):
    unknown = {"status": "unknown", "report_verified": False,
               "macci_proof": False, "production_effective": False}
    if (not isinstance(engine, Engine) or not engine.isolated
            or engine.production_protocol_enabled or not isinstance(report, dict)):
        return unknown
    try:
        for sha in (head, base, merge, tree):
            require_sha(sha, "sha")
        if not all(isinstance(v, str) and v for v in (app_id, task_id, run_id)):
            return unknown
        candidate = candidate_id(engine.repo_id, task_id, head, base, merge, tree)
        exact = {"repo_id": engine.repo_id, "app_id": app_id, "task_id": task_id,
                 "run_id": run_id, "candidate_id": candidate, "head": head,
                 "base": base, "merge": merge, "tree": tree}
        if any(report.get(k) != v for k, v in exact.items()):
            return unknown
        validate_report(report, engine.outbox.trusted_executors)
        state = load_state(engine.auth_path)
        doc = document_for_report(report)
        doc["actor"], doc["proof"] = report["actor"], report["proof"]
        principal = engine.authz.authenticate(operation="report.submit", body=doc,
            route_class="isolated", now=int(time.time()), state=state, write=False)
        engine.authz.authorize(principal, "report.submit",
                               engine.authz.binding_for(principal, "report.submit", doc))
        if (principal.kind != "macci" or principal.producer_id != report["executor_id"]
                or report.get("producer_id", report["executor_id"]) != principal.producer_id):
            return unknown
        record = state["principals"][principal.principal_id]
        if (report.get("host_id") or "") != (record.get("host_id") or ""):
            return unknown
        digest = report_business_digest(report)
        slot = idempotency_digest(principal_id=principal.principal_id, kind="nonce",
            repo_id=principal.repo_id, app_id=principal.app_id, producer_id=principal.producer_id,
            stream_id=principal.stream_id, task_id="", credential_scope="", phase="",
            object_id="", operation="nonce", idempotency_key=doc["proof"]["nonce"],
            target_app_id="")
        with verified_sqlite_copy(engine.root, "events.sqlite3") as copied:
            with closing(sqlite3.connect(Path(copied).as_uri() + "?mode=ro", uri=True)) as conn:
                conn.execute("PRAGMA query_only=ON")
                row = conn.execute("SELECT payload_hash,payload_json FROM reports WHERE run_id=?",
                                   (run_id,)).fetchone()
                nonce = conn.execute("SELECT principal_id,payload_hash,operation FROM consumed_nonces WHERE slot=?",
                                     (slot,)).fetchone()
        if (row is None or row[0] != digest
                or nonce != (principal.principal_id, digest, "report.submit")):
            return unknown
        stored = json.loads(row[1])
        if (not isinstance(stored, dict) or stored.get("payload_hash") != digest
                or report_business_digest(stored) != digest):
            return unknown
        return {**unknown, "status": "verified_isolated_report", "report_verified": True,
                "candidate_id": candidate, "run_id": run_id, "outcome": report["outcome"],
                "phase": report["phase"]}
    except (AuthError, ControlError, SchedulerError, UnsafePath, OSError, sqlite3.Error,
            ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return unknown
