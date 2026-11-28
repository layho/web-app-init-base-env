"""W04 -> real W02 isolated lease adapter.

Only the configured scheduler's low-risk local phases are connected.
No fixture facts, host effects, automatic acceptance or publish authority.
Server configuration supplies the signer; requests never select keys.
"""
from copy import deepcopy

from app.control_identity.service import ControlIdentityService
from app.control_scheduler.candidate import require_sha
from app.control_scheduler.errors import SchedulerError

_OPERATIONS = frozenset({"run.claim", "run.start", "run.heartbeat", "run.renew", "run.complete"})
_PHASES = frozenset({"claim", "feedback_sync", "develop"})


def _denied():
    return SchedulerError("NOT_AUTHORIZED", "isolated scheduler operation is outside the configured binding",
                          status=403, extra={"changed": False})


class IsolatedLeasePort:
    def __init__(self, identity, *, repo_id, app_id, task_ids, signer):
        if (not isinstance(identity, ControlIdentityService) or identity.isolated is not True
                or identity.production_verification_enabled or not callable(signer)
                or not isinstance(repo_id, str) or not repo_id
                or not isinstance(app_id, str) or not app_id
                or not isinstance(task_ids, (set, frozenset)) or not task_ids
                or any(not isinstance(task, str) or not task for task in task_ids)):
            raise ValueError("configured isolated identity and task binding required")
        self._identity = identity
        self._signer = signer
        self._repo = repo_id
        self._app = app_id
        self._tasks = frozenset(task_ids)

    def _check(self, operation, body):
        if (self._identity.isolated is not True or self._identity.production_verification_enabled
                or operation not in _OPERATIONS or not isinstance(body, dict)
                or body.get("operation") != operation or body.get("phase") not in _PHASES
                or body.get("repo_id") != self._repo or body.get("app_id") != self._app
                or body.get("task_id") not in self._tasks
                or body.get("authorizer") != "w04-scheduler"
                or body.get("producer_id") != "w04-scheduler"
                or body.get("stream_id") != "w04-scheduler:task"):
            raise _denied()

    def sign(self, operation, normalized):
        self._check(operation, normalized)
        if "actor" in normalized or "proof" in normalized:
            raise _denied()
        signed = self._signer(operation, deepcopy(normalized))
        if (not isinstance(signed, dict)
                or {k: v for k, v in signed.items() if k not in {"actor", "proof"}} != normalized
                or not isinstance(signed.get("proof"), dict)):
            raise SchedulerError("PROOF_INVALID", "scheduler signer changed the normalized request", status=403)
        return signed

    def execute(self, operation, body, *, route_class):
        if route_class != "isolated-scheduler":
            raise _denied()
        self._check(operation, body)
        # The caller cannot select this route class or bypass W02 signature,
        # principal, nonce, candidate, revision or lease validation.
        return self._identity.execute(operation, body, route_class="isolated")

    def register_candidate(self, *, repo, task, head, base, merge, tree):
        if repo != self._repo or task not in self._tasks or self._identity.isolated is not True:
            raise _denied()
        for value in (head, base, merge, tree):
            require_sha(value, "sha")
        return self._identity.register_candidate(repo=repo, task=task, head=head, base=base, merge=merge, tree=tree)

    def inspect_test_report(self, engine, report, *, task_id, run_id, head, base, merge, tree):
        """Read-only diagnostics for an isolated scheduler candidate.

        The caller is server-side code, not a public request handler.
        Never promote this result into verified_record or release authority.
        """
        from app.control_joint.w03_report_evidence import inspect_signed_test_report
        from app.control_scheduler.candidate import candidate_id

        if (task_id not in self._tasks or getattr(engine, "repo_id", None) != self._repo
                or self._identity.isolated is not True):
            raise _denied()
        for value in (head, base, merge, tree):
            require_sha(value, "sha")
        candidate = candidate_id(self._repo, task_id, head, base, merge, tree)
        registered = self._identity.store.read()["candidates"].get(candidate)
        expected = {"repo_id": self._repo, "task_id": task_id,
                    "head": head, "base": base, "merge": merge, "tree": tree}
        if registered != expected:
            raise SchedulerError("CANDIDATE_STALE", "report candidate is not registered")
        return inspect_signed_test_report(engine, report, app_id=self._app, task_id=task_id,
                                          run_id=run_id, head=head, base=base, merge=merge, tree=tree)

    def verified_record(self, kind, **binding):
        raise SchedulerError("EVIDENCE_MISSING", "independent evidence authority is not connected")

    def observe_ancestry(self, **binding):
        raise SchedulerError("EVIDENCE_MISSING", "branch observation authority is not connected")

    def trusted_fence(self, *args, **kwargs):
        raise _denied()

    def trusted_classify(self, *args, **kwargs):
        raise _denied()

    def bind_subject(self, *args, **kwargs):
        raise _denied()

    def reject_acceptance(self, **binding):
        raise _denied()


class PendingEventPort:
    """Explicitly disconnected W01 writer, never a success double."""

    def sign(self, *args, **kwargs):
        raise SchedulerError("EVIDENCE_MISSING", "W01 scheduler event signer is not connected")

    append = sign
    query = sign
