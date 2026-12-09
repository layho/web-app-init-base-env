import os

"""Route new Foundation feedback through its registered development source."""

from fastapi import HTTPException

from . import agent_pool, pr_tracking


FOUNDATION_REPOSITORY = "layho/web-app-init-base-env"
DEVELOPMENT_LABEL = "preview-demand"
PENDING_DEVELOPMENT = "pending_development"


def _current_repository():
    if os.getenv("APP_BASE_PREVIEW") == "1":
        return FOUNDATION_REPOSITORY
    target = pr_tracking.target()
    return target[0] if target else None


def submission_status(category):
    if _current_repository() and category in {"bug", "suggestion"}:
        return PENDING_DEVELOPMENT
    return "pending"


def registered_label(repository):
    if repository != _current_repository():
        return None
    try:
        identity = agent_pool.call("application", "identity")
        if identity.get("repository") != repository:
            return None
        # Single-runtime apps register on the formal site. The source name stays.
        if identity.get("environment") != "preview" and pr_tracking.runtime_mode() != "single":
            return None
        sources = agent_pool.call("application", "sources")["sources"]
    except HTTPException:
        return None
    for source in sources:
        if (source.get("location"), source.get("scope")) == (
            repository, DEVELOPMENT_LABEL
        ) and source.get("kind") in {"github", "gitea"}:
            return DEVELOPMENT_LABEL
    return None


def execution_evidence():
    try:
        rows = agent_pool.call("application", "execution/feedback")["feedback"]
    except HTTPException:
        return {}
    return {row["external_id"]: row for row in rows}
