"""Preview-only local broker admission under the deployment fence."""
from functools import partial
import json
from pathlib import Path
import time
import sys

from deploy.hostops.preview_observer import protected_directory, read
from deploy.hostops.preview_recovery_boundary import protected_fence
from deploy.hostops.preview_recovery_witness import verify_running_activation
from deploy.macci.preview_recovery_ipc import grant_fence
from deploy.macci.preview_recovery_ipc import DispatchBarrier, RecoveryRequest, coordinator_fence, require_protection_policy


def admit_recovery(request, *, authorization, observation, verify_activation, clock=time.time):
    """Corroborate the protected grant and live rollback before handing out a lock."""
    now = clock()
    if (not isinstance(authorization, dict)
            or authorization.keys() != {"request", "expires_at"}
            or type(authorization["expires_at"]) is not int
            or not now < authorization["expires_at"] <= now + 300
            or RecoveryRequest(**authorization["request"]) != request):
        return False

    def current_observation():
        state = observation()
        sampled = clock()
        return (type(state["schema"]) is int and state["schema"] == 1
                and state["repository"] == "layho/web-app-init-base-env"
                and state["environment"] == "preview"
                and state["state"] == "rolled_back_held"
                and state["host_id"] == request.host_id
                and state["transaction"] == request.operation
                and state["failed_sha"] == state["held_sha"] == request.base
                and state["running_sha"] == state["checkout_sha"] == request.restored
                and state["active_healthy"] is True
                and sampled < authorization["expires_at"]
                and type(state["observed_at"]) is int and 0 <= sampled - state["observed_at"] <= 30)

    return current_observation() and verify_activation() is True and current_observation()


def grant_preview_recovery(connection, *, directory, reader_gid, coordinator_uid,
                           observation_path, slot_root, interpreter, service_identity, service_uid):
    """Handler for an administrator-installed broker; never accepts target paths over IPC."""
    directory = Path(directory)
    observation_path = Path(observation_path)
    require_protection_policy(directory.parent)
    protected_directory(directory)
    protected_directory(observation_path.parent)

    def protected_json(path, limit):
        return json.loads(read(path, 0, limit, protected=True))

    def authorize(request):
        DispatchBarrier(directory / "coordinator-state", coordinator_uid).require_idle()
        authorization = protected_json(directory / "authorization.json", 4096)
        last = None

        def observation():
            nonlocal last
            last = protected_json(observation_path, 4096)
            return last

        allowed = admit_recovery(
            request, authorization=authorization,
            observation=observation,
            verify_activation=lambda: verify_running_activation(
                protected_json(directory / "activation.json", 4096),
                host_id=request.host_id, uid=service_uid, restored=request.restored, slot_root=slot_root,
                manifest=protected_json(directory / "manifest.json", 16 * 1024 * 1024),
                service_identity=service_identity, interpreter=interpreter,
            ),
        )
        if not allowed or authorization != protected_json(directory / "authorization.json", 4096):
            return None
        return min(authorization["expires_at"], last["observed_at"] + 30)

    fence = (partial(coordinator_fence, directory) if sys.platform == "darwin"
             else partial(protected_fence, directory, reader_gid=reader_gid))
    grant_fence(connection, coordinator_uid=coordinator_uid, fence=fence,
                authorize=authorize)
