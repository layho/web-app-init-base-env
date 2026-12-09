

def test_runner_failure_without_a_test_identity_is_diagnosable(tmp_path, monkeypatch):
    from app import operations
    log = tmp_path / "operations.tsv"
    log.write_text(
        "2026-12-05T11:55:59Z\tupdate_test_build_failed\t" + "a" * 40 + "\thost_test_failed\n"
        + "2026-12-05T11:56:10Z\thost_test_runner_failed\t" + "a" * 40 + "\tkilled\n"
        + "2026-12-05T11:56:10Z\thost_test_runner_failed\t" + "b" * 40 + "\ttest_failure\n",
        encoding="utf-8")
    monkeypatch.setattr(operations, "OPERATIONS_LOG", log)
    events = operations.recent_operations(log)
    codes = [event["code"] for event in events]
    assert "host_test_runner_failed" in codes
    runners = [event for event in events if event["code"] == "host_test_runner_failed"]
    assert [event["detail"] for event in runners] == ["test_failure", "killed"]


def test_runner_failure_rejects_unexpected_detail(tmp_path, monkeypatch):
    from app import operations
    log = tmp_path / "operations.tsv"
    log.write_text(
        "2026-12-05T11:56:10Z\thost_test_runner_failed\t" + "a" * 40 + "\t<script>alert(1)</script>\n",
        encoding="utf-8")
    monkeypatch.setattr(operations, "OPERATIONS_LOG", log)
    events = operations.recent_operations(log)
    runner = next(event for event in events if event["code"] == "host_test_runner_failed")
    assert not runner.get("detail")
