from contextlib import contextmanager

from deploy.agent_service.project import Project


def test_blocked_task_does_not_starve_next_checked_task():
    project = Project.__new__(Project)

    @contextmanager
    def lock():
        yield

    project.tick_lock = lock
    project.consume_sources = lambda: 0
    jobs = [{"id": 1, "task": "a"}, {"id": 2, "task": "b"}]
    delivered = []

    def call(endpoint, data=None):
        if endpoint == "execution/activity":
            return {"executions": []}
        if endpoint == "execution/checked":
            return {"jobs": jobs}
        if endpoint == "execution/delivered":
            delivered.append(data)
            return {}
        raise AssertionError(endpoint)

    project.call = call

    def publish(job):
        if job["id"] == 1:
            raise RuntimeError("stale task branch")
        return {"pr": 9}

    project.publish = publish
    assert project.tick() == {"pr": 9}
    assert delivered == [{"id": 2, "candidate": {"pr": 9}}]
