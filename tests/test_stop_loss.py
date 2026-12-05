"""Stop-loss unit tests: canonical signatures and the two-strike decision."""
from app.stop_loss import failure_signature, retry_decision


def test_signature_is_order_independent_and_bounded():
    rows = [{"file": "tests/test_a.py", "test": "test_x"},
            {"file": "tests/test_b.py", "test": "test_y"}]
    assert failure_signature(rows) == failure_signature(list(reversed(rows)))
    assert failure_signature(rows) == (("tests/test_a.py", "test_x"), ("tests/test_b.py", "test_y"))
    many = [{"file": f"tests/t{i}.py", "test": "test_one"} for i in range(40)]
    assert len(failure_signature(many)) == 12
    assert failure_signature([]) == ()


def test_run_ids_and_timestamps_never_change_the_key():
    base = {"file": "tests/test_a.py", "test": "test_x"}
    assert failure_signature([base]) == failure_signature(
        [{**base, "run_id": "r1"}, {**base, "run_id": "r2", "at": 123}])


def test_two_strikes_then_stop():
    signature = failure_signature([{"file": "tests/test_a.py", "test": "test_x"}])
    assert retry_decision([], signature) == "retry"
    assert retry_decision([signature], signature) == "retry"
    assert retry_decision([signature, signature], signature) == "stop_diagnose"
    assert retry_decision([signature, signature], failure_signature(
        [{"file": "tests/test_b.py", "test": "test_y"}])) == "retry"


def test_unknown_cause_stops_after_limit_too():
    assert retry_decision([(), ()], ()) == "stop_diagnose"
    assert retry_decision([("unknown",)], ("unknown",)) == "retry"
