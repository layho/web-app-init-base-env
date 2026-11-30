from dataclasses import replace

import pytest

from app.control_authz.canonical import candidate_id_for
from app.control_authz.principal import Principal
from app.control_identity.errors import ControlError
from app.control_identity.lease import phase_subject, token_hash
from app.control_joint.preview_authority import DeploymentCandidate, PreviewAuthority, PreviewTarget


def test_preview_check_binds_authority_operation_exact_candidate_and_live_lease():
    repo, app, task = "layho/foundation", "foundation", "tsk_w07"
    target = PreviewTarget(repo, app, "preview-host")
    principal = Principal("preview-executor", "host", repo, app, "producer", "stream",
                          frozenset({"deploy", f"task:{task}"}), "host_deployer")
    authority = PreviewAuthority(target, principal)
    objects = [character * 40 for character in "abcd"]
    candidate = DeploymentCandidate(task, candidate_id_for(repo, task, *objects), *objects)
    run = dict(
        run_id="run", state="RUNNING", scope=repo, operation_scope="deploy.switch",
        principal_id=principal.principal_id, generation=3, token_hash=token_hash("secret"),
        expires_at=110, candidate_id=candidate.candidate_id, app_id=app,
        producer_id=principal.producer_id, stream_id=principal.stream_id,
        phase="deploy", subject=phase_subject("deploy", task, candidate.candidate_id),
        task_id=task, head=candidate.head, base=candidate.base, merge=candidate.merge,
        tree=candidate.tree,
    )
    request = dict(run=run, run_id="run", token="secret", generation=3, now=100,
                   candidate=candidate, operation="deploy.switch", host_id=target.host_id,
                   service_id=target.service_id)
    authority.verify(**request)
    for changed in (dict(generation=2), dict(now=110), dict(token="wrong"),
                    dict(operation="deploy.apply"), dict(candidate=replace(candidate, tree="0" * 40))):
        with pytest.raises(ControlError):
            authority.verify(**{**request, **changed})
    for changed in (dict(host_id="main"), dict(service_id="base-main-web"),
                    dict(run_id="unrelated"), dict(operation="release.publish")):
        with pytest.raises(ValueError):
            authority.verify(**{**request, **changed})
    with pytest.raises(ValueError):
        PreviewAuthority(target, replace(principal, kind="agent"))
