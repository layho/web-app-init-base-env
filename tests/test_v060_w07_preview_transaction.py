from dataclasses import replace
from unittest.mock import Mock

import pytest

from app.control_joint.preview_authority import DeploymentCandidate, PreviewTarget
from deploy.hostops.preview_preflight import PreviewObservation
from deploy.hostops.preview_transaction import PreviewBusy, PreviewTransaction


OLD = "a" * 40
NEW = "b" * 40


@pytest.fixture
def deployment(tmp_path):
    authority = Mock()
    authority.target = PreviewTarget("layho/base", "base", "preview")
    authority.principal.principal_id = "preview-principal"
    service = Mock()
    service.observe.return_value = PreviewObservation(True, True, OLD)
    service.checkout_sha.return_value = OLD
    executor = PreviewTransaction(tmp_path / "transactions", authority, service, clock=lambda: 100)
    request = {
        "run": {}, "run_id": "run", "token": "opaque", "generation": 2,
        "candidate": DeploymentCandidate("task", "candidate", "c" * 40, OLD, NEW, "d" * 40),
    }
    return executor, service, request


def test_dispatch_persists_before_effect_and_duplicates_do_not_dispatch(deployment):
    executor, service, request = deployment

    def switch(sha):
        assert sha == NEW
        with pytest.raises(PreviewBusy):
            executor.deploy(**request)
        service.observe.return_value = PreviewObservation(True, True, NEW)
        service.checkout_sha.return_value = NEW
        return True

    service.update.side_effect = switch
    assert executor.deploy(**request) == "COMMITTED"
    assert executor.deploy(**request) == "COMMITTED"
    service.update.assert_called_once_with(NEW)


def test_failed_switch_requires_restored_checkout_for_rollback(deployment):
    executor, service, request = deployment
    service.update.return_value = False
    assert executor.deploy(**request) == "ROLLED_BACK"
    service.checkout_sha.side_effect = [OLD, NEW]
    assert executor.deploy(**{**request, "run_id": "next"}) == "UNKNOWN"


def test_interrupt_reopens_as_unresolved_and_never_replays(deployment):
    executor, service, request = deployment
    service.update.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        executor.deploy(**request)
    recovered = PreviewTransaction(executor.directory, executor.authority, service, clock=lambda: 101)
    assert len(recovered.unresolved()) == 1
    assert recovered.unresolved()[0][1:] == (NEW, OLD, "DISPATCHED")
    assert recovered.deploy(**request) == "DISPATCHED"
    other = replace(request["candidate"], merge="f" * 40)
    with pytest.raises(PreviewBusy):
        recovered.deploy(**{**request, "candidate": other})
    service.update.assert_called_once()


def test_denied_authorization_cannot_dispatch(deployment):
    executor, service, request = deployment
    executor.authority.verify.side_effect = ValueError("denied")
    with pytest.raises(ValueError, match="denied"):
        executor.deploy(**request)
    service.observe.assert_not_called()
    service.update.assert_not_called()
