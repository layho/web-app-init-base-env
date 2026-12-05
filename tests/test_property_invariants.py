"""Property invariants (W03-B): seeded deterministic checks over real contracts."""
import sys
import time
from pathlib import Path

import pytest

from app import property_check as pc
from app import pr_tracking
from app.stop_loss import failure_signature, retry_decision

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "macci"))
import runner as macci_runner  # noqa: E402

PHASES = ("pending", "passed", "setup-failed", "fetch-failed", "context-failed",
          "dependencies-failed", "test-failed", "pytest-failed", "compile-failed",
          "frontend-failed", "ref-changed", "finished")


def test_failure_signature_is_canonical():
    def prop(order_a, order_b):
        rows = [{"file": "tests/a.py", "test": "t1"}, {"file": "tests/b.py", "test": "t2"},
                {"file": "tests/a.py", "test": "t1"}]
        key = failure_signature(rows)
        assert key == (("tests/a.py", "t1"), ("tests/b.py", "t2"))
        assert len(key) == 2

    pc.check(prop, (pc.integers(0, 9), pc.integers(0, 9)), seed=7, cases=60)


def test_retry_decision_stops_after_two_identical_signatures():
    def prop(count_a, count_b, current):
        signature = (("tests/a.py", "t1"),)
        prior = [signature] * min(count_a, 3) + [("tests/b.py", "t2")] * min(count_b, 3)
        decision = retry_decision(prior, signature if current == 0 else (("tests/c.py", "t3"),))
        same = sum(1 for item in prior if item == signature)
        if current == 0 and same >= 2:
            assert decision == "stop_diagnose"
        else:
            assert decision == "retry"

    pc.check(prop, (pc.integers(0, 4), pc.integers(0, 4), pc.choices((0, 1))),
             seed=11, cases=200)


def test_status_description_round_trips_through_pr_tracking_parser():
    def prop(base_hex, merge_hex, phase_index):
        base = base_hex * 40
        merge = merge_hex * 40
        phase = PHASES[phase_index % len(PHASES)]
        description = macci_runner.description(base, merge, phase)
        match = pr_tracking.STATUS.fullmatch(description)
        assert match is not None, description
        assert match[1] == base
        assert match[2] == merge
        assert match[3] == phase

    pc.check(prop, (pc.choices("0123456789abcdef"), pc.choices("0123456789abcdef"),
                    pc.integers(0, len(PHASES) - 1)), seed=3, cases=120)


def test_pending_description_uses_unknown_merge():
    for base in ("a" * 40, "f" * 40):
        description = macci_runner.description(base, None, "pending")
        match = pr_tracking.STATUS.fullmatch(description)
        assert match and match[1] == base and match[2] == "unknown" and match[3] == "pending"
