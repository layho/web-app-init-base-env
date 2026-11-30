"""Validate a Preview execution target against server identity and lease records."""

from dataclasses import dataclass
import re

from app.control_authz.authorize import authorize
from app.control_authz.principal import Principal, ResourceBinding
from app.control_identity.lease import assert_bound, assert_lease_scope


@dataclass(frozen=True)
class PreviewTarget:
    repo_id: str
    app_id: str
    host_id: str
    service_id: str = "basepreview-web"


@dataclass(frozen=True)
class DeploymentCandidate:
    task_id: str
    candidate_id: str
    head: str
    base: str
    merge: str
    tree: str


class PreviewAuthority:
    """The target, authenticated principal and W02 run are resolved server-side."""

    def __init__(self, target: PreviewTarget, principal: Principal):
        if (principal.kind != "host" or principal.trusted_source != "host_deployer"
                or principal.repo_id != target.repo_id or principal.app_id != target.app_id
                or target.service_id != "basepreview-web" or not target.host_id):
            raise ValueError("A bound Preview host principal is required")
        self.target = target
        self.principal = principal

    def verify(self, *, run, run_id, token, generation, now, candidate,
               operation, host_id, service_id):
        if operation not in {"deploy.apply", "deploy.switch"}:
            raise ValueError("Operation is outside the Preview deployment scope")
        if host_id != self.target.host_id or service_id != self.target.service_id:
            raise ValueError("Preview service binding does not match")
        if run is None or run.get("run_id") != run_id or run.get("state") != "RUNNING":
            raise ValueError("An active deployment run is required")
        if not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha)
                   for sha in (candidate.head, candidate.base, candidate.merge, candidate.tree)):
            raise ValueError("Exact Git object identities are required")
        authorize(self.principal, operation, ResourceBinding(
            repo_id=self.target.repo_id, app_id=self.target.app_id,
            producer_id=self.principal.producer_id, stream_id=self.principal.stream_id,
            operation=operation, scope="deploy", task_id=candidate.task_id,
            target_app_id=self.target.app_id,
        ))
        assert_bound(run, principal_id=self.principal.principal_id, token=token,
                     generation=generation, now=now, repo=self.target.repo_id,
                     operation_scope=operation)
        assert_lease_scope(
            run, candidate_id=candidate.candidate_id, app_id=self.target.app_id,
            producer_id=self.principal.producer_id, stream_id=self.principal.stream_id,
            phase="deploy", task_id=candidate.task_id, repo_id=self.target.repo_id,
            head=candidate.head, base=candidate.base, merge=candidate.merge, tree=candidate.tree,
        )
