"""Public notification channel status.

The agent keeps destinations, recipients, and secrets. This projection only
says whether a known channel is configured and whether its last check passed.
"""

import re

_CHANNELS = ("smtp", "wecom", "webhook")
_VERIFIED = ("verified", "unverified")
_SECRET = (
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{16,}"),
)


def _label(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 80:
        return ""
    lowered = value.lower()
    if "://" in lowered or "@" in value or any(
            word in lowered for word in ("token", "secret", "password", "bearer")):
        return ""
    if any(pattern.search(value) for pattern in _SECRET):
        return ""
    return value


def public_channels(payload):
    if not isinstance(payload, dict):
        raise ValueError("channel status is not an object")
    rows = []
    for name in _CHANNELS:
        item = payload.get(name)
        if item is None:
            continue
        if not isinstance(item, dict):
            raise ValueError("channel status is not an object")
        verified = item.get("verified")
        enabled = item.get("enabled")
        config = item.get("config")
        rows.append({
            "channel": name,
            "name": _label(item.get("name")),
            "enabled": enabled if isinstance(enabled, bool) else None,
            "verified": verified if verified in _VERIFIED else "unknown",
            "configured": isinstance(config, dict) and bool(config),
        })
    return rows
