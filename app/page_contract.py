"""Checkout contract for the page overlay.

``GET /api/v1/feedback`` is authorized before its body runs. A deploy probe
that only accepts HTTP 401 never executes that body, so an overlay which
cannot serve the checkout's calls still looks healthy. ``/api/health`` runs
this contract in the process that loaded the overlay.
"""


def apply_feedback_surface(delivery_module, delivery, runtime):
    """List labels for one feedback row.

    A previous overlay has no ``present_single_runtime`` and rejects the
    ``runtime`` keyword. The checkout keeps serving until that overlay is
    replaced. A current overlay still accepts the previous one-argument call.
    """
    present = getattr(delivery_module, "present_single_runtime", None)
    built = present(delivery, runtime) if present is not None else delivery
    try:
        surface = delivery_module.chain_surface(built, runtime=runtime)
    except TypeError:
        surface = delivery_module.chain_surface(built)
    if not isinstance(built, dict) or not isinstance(surface, dict):
        raise TypeError("feedback surface")
    return {**built, **surface}


def tolerate_task_runtime(tasks_module, runtime):
    """Call the task join. A previous overlay takes no runtime keyword."""
    try:
        rows = tasks_module.unified_tasks([], {"prs": []}, {}, runtime=runtime)
    except TypeError:
        rows = tasks_module.unified_tasks([], {"prs": []}, {})
    if not isinstance(rows, list):
        raise TypeError("unified_tasks")
    return rows


def feedback_overlay_smoke(runtime=""):
    """Import the loaded page modules and run the feedback calls.

    Outside pytest the overlay finder is first on ``sys.meta_path``. These
    imports are the files the running site uses, not a separate checkout copy.
    """
    from app import development_tasks, feedback_delivery

    sample = {"github_issue_number": 1}
    # The current overlay imports the branch join from these two calls.
    linked = feedback_delivery.with_execution(dict(sample), {"execution": 1, "task": "probe"})
    timed = feedback_delivery.timeline(linked if isinstance(linked, dict) else sample, [])
    if not isinstance(timed, dict) or not isinstance(timed.get("steps"), list):
        raise TypeError("timeline")
    surface = apply_feedback_surface(feedback_delivery, timed, runtime)
    tolerate_task_runtime(development_tasks, runtime)
    return surface
