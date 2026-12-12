"""Read-only description of the existing issue poll. Does not start work."""
import os

# GitHub stays on the historical minute. Gitea uses a shorter normal interval.
# Failure backoff is shared and does not follow the success interval.
FAILURE_FLOOR = 60
FAILURE_CAP = 900


def _bounded_seconds(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw.isdigit():
        return default
    value = int(raw)
    if value < 5 or value > 300:
        return default
    return value


def normal_interval(provider=None):
    """Seconds between successful issue polls. Gitea defaults to 10 and is configurable."""
    kind = provider if provider is not None else os.environ.get("APP_FORGE_PROVIDER", "")
    if str(kind).strip().lower() == "gitea":
        return _bounded_seconds("APP_GITEA_POLL_SECONDS", 10)
    return _bounded_seconds("APP_ISSUE_POLL_SECONDS", 60)


def schedule(kind, last_polled_at=None):
    """Describe the existing poll. This is not a second scheduler."""
    if kind not in {"github", "gitea"}:
        return None
    seconds = normal_interval(kind)
    return {
        "provider": kind,
        "interval_seconds": seconds,
        "last_polled_at": last_polled_at if isinstance(last_polled_at, str) else None,
        "next_trigger": (
            f"成功后每 {seconds} 秒轮询开放议题；失败从 {FAILURE_FLOOR} 秒加倍退避，最长 {FAILURE_CAP} 秒"
        ),
    }
