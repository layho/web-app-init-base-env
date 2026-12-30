import subprocess
from pathlib import Path

from deploy.hostops.artifact_precheck import (
    ALLOWED_CHECKOUT, EXACT_CANDIDATE, EXACT_PATHS, EXACT_ROLLBACK, EXACT_TREE, precheck,
)


ROOT = Path(__file__).resolve().parents[1]
ENV = {
    "PATH": "/usr/bin:/bin",
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_AUTHOR_NAME": "precheck",
    "GIT_AUTHOR_EMAIL": "precheck@example.com",
    "GIT_COMMITTER_NAME": "precheck",
    "GIT_COMMITTER_EMAIL": "precheck@example.com",
}


def _git(root, *args):
    return subprocess.run(
        ["/usr/bin/git", "-C", str(root), *args], check=True, env=ENV, capture_output=True, text=True,
    ).stdout.strip()


def _sample(tmp_path):
    root = tmp_path / "sample"
    root.mkdir()
    _git(root, "init", "-b", "sample")
    note = root / "keep.txt"
    note.write_text("old\n")
    _git(root, "add", "--", "keep.txt")
    _git(root, "commit", "-m", "baseline")
    rollback = _git(root, "rev-parse", "HEAD")
    note.write_text("new\n")
    _git(root, "add", "--", "keep.txt")
    _git(root, "commit", "-m", "candidate")
    candidate = _git(root, "rev-parse", "HEAD")
    tree = _git(root, "rev-parse", "HEAD^{tree}")
    return root, candidate, tree, rollback


def test_sample_accepts_matching_pins(tmp_path):
    root, candidate, tree, rollback = _sample(tmp_path)

    result = precheck(root, candidate, tree, ALLOWED_CHECKOUT, rollback, frozenset({"keep.txt"}))

    assert result.accepted is True
    assert result.reason == "accepted"
    assert result.paths == ("keep.txt",)


def test_sample_rejects_missing_rollback(tmp_path):
    root, candidate, tree, _rollback = _sample(tmp_path)

    result = precheck(root, candidate, tree, ALLOWED_CHECKOUT, "", frozenset({"keep.txt"}))

    assert result.accepted is False
    assert result.reason == "evidence-insufficient"
    assert result.paths == ()


def test_sample_rejects_tree_mismatch(tmp_path):
    root, candidate, _tree, rollback = _sample(tmp_path)

    result = precheck(root, candidate, rollback, ALLOWED_CHECKOUT, rollback, frozenset({"keep.txt"}))

    assert result.reason == "tree-mismatch"


def test_sample_rejects_checkout_outside_allowlist(tmp_path):
    root, candidate, tree, rollback = _sample(tmp_path)

    result = precheck(root, candidate, tree, "/tmp/other-checkout", rollback, frozenset({"keep.txt"}))

    assert result.reason == "checkout-not-allowed"


def test_sample_rejects_path_outside_allowlist(tmp_path):
    root, candidate, tree, rollback = _sample(tmp_path)

    result = precheck(root, candidate, tree, ALLOWED_CHECKOUT, rollback, frozenset({"other.txt"}))

    assert result.reason == "path-not-allowed"


def test_sample_rejects_rollback_that_is_not_an_ancestor(tmp_path):
    root, candidate, tree, _rollback = _sample(tmp_path)
    _git(root, "checkout", "--orphan", "side")
    (root / "side.txt").write_text("side\n")
    _git(root, "add", "--", "side.txt")
    _git(root, "commit", "-m", "side")
    side = _git(root, "rev-parse", "HEAD")

    result = precheck(root, candidate, tree, ALLOWED_CHECKOUT, side, frozenset({"keep.txt"}))

    assert result.reason == "rollback-not-baseline"


def test_sample_rejects_malformed_candidate(tmp_path):
    root, _candidate, tree, rollback = _sample(tmp_path)

    result = precheck(root, "not-a-sha", tree, ALLOWED_CHECKOUT, rollback, frozenset({"keep.txt"}))

    assert result.reason == "evidence-insufficient"


def test_sample_rejects_empty_diff(tmp_path):
    root, _candidate, _tree, rollback = _sample(tmp_path)
    _git(root, "checkout", "--detach", rollback)
    _git(root, "commit", "--allow-empty", "-m", "empty")
    candidate = _git(root, "rev-parse", "HEAD")
    tree = _git(root, "rev-parse", "HEAD^{tree}")

    result = precheck(root, candidate, tree, ALLOWED_CHECKOUT, rollback, frozenset({"keep.txt"}))

    assert result.reason == "evidence-insufficient"


def test_sample_rejects_source_aimed_at_the_allowed_checkout():
    result = precheck(
        ALLOWED_CHECKOUT, EXACT_CANDIDATE, EXACT_TREE, ALLOWED_CHECKOUT, EXACT_ROLLBACK, EXACT_PATHS,
    )

    assert result.accepted is False
    assert result.reason == "evidence-insufficient"


def test_exact_tree_accepts_the_857_candidate():
    result = precheck(ROOT, EXACT_CANDIDATE, EXACT_TREE, ALLOWED_CHECKOUT, EXACT_ROLLBACK, EXACT_PATHS)

    assert result.accepted is True
    assert result.reason == "accepted"
    assert result.candidate == EXACT_CANDIDATE
    assert result.tree == EXACT_TREE
    assert result.rollback == EXACT_ROLLBACK
    assert result.checkout == ALLOWED_CHECKOUT
    assert result.paths == tuple(sorted(EXACT_PATHS))


def test_exact_tree_rejects_a_narrower_allowlist():
    result = precheck(
        ROOT, EXACT_CANDIDATE, EXACT_TREE, ALLOWED_CHECKOUT, EXACT_ROLLBACK,
        EXACT_PATHS - {"deploy/macmini/manage.sh"},
    )

    assert result.reason == "path-not-allowed"


def test_exact_tree_rejects_a_different_tree_pin():
    result = precheck(ROOT, EXACT_CANDIDATE, EXACT_ROLLBACK, ALLOWED_CHECKOUT, EXACT_ROLLBACK, EXACT_PATHS)

    assert result.reason == "tree-mismatch"
