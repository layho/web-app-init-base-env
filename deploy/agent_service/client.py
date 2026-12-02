"""Compatibility import for host-side clients."""

from app.agent_service_client import Connection, RequestError, ServiceUnavailable, request

__all__ = ["Connection", "RequestError", "ServiceUnavailable", "request"]
