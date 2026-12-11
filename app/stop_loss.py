"""Bounded stop-loss for mechanical retries (Quality Guard QG05).

The installed agent service does not ship this module. The functions live in
deploy.agent_service.execution, which is part of the service artifact, so a
CI failure can open a repair without importing a module the host does not have.
Tests keep this one implementation.
"""
from deploy.agent_service.execution import (
    MAX_SIGNATURE_ENTRIES,
    STOP_AFTER,
    failure_signature,
    retry_decision,
)

__all__ = [
    "MAX_SIGNATURE_ENTRIES",
    "STOP_AFTER",
    "failure_signature",
    "retry_decision",
]
