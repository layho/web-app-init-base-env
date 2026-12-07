"""Route new Foundation feedback through its registered development source."""

from fastapi import HTTPException

from . import agent_pool, pr_tracking


FOUNDATION_REPOSITORY = "layho/web-app-init-base-env"
DEVELOPMENT_LABEL = "preview-demand"
PENDING_DEVELOPMENT = "pending_development"


def submission_status(category):
    if pr_tracking.target() == (FOUNDATION_REPOSITORY, "preview") and category in {"bug", "suggestion"}:
        return PENDING_DEVELOPMENT
    return "pending"


def registered_label(repository):
    if repository != FOUNDATION_REPOSITORY:
        return None
    try:
        identity = agent_pool.call("application", "identity")
        if identity.get("repository") != repository or identity.get("environment") != "preview":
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
    if pr_tracking.target() != (FOUNDATION_REPOSITORY, "preview"):
        return {}
    try:
        rows = agent_pool.call("application", "execution/feedback")["feedback"]
    except HTTPException:
        return {}
    return {row["external_id"]: row for row in rows}
