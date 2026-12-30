import json
import os
import subprocess
from pathlib import Path

from deploy.hostops.artifact_precheck import (
    ALLOWED_CHECKOUT, EXACT_CANDIDATE, EXACT_PATHS, EXACT_RECOVERABLE, EXACT_RUNNING,
    EXACT_TEST_BASELINE, EXACT_TREE, precheck,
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


def _commit(root, name, body):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    _git(root, "add", "--", name)
    _git(root, "commit", "-m", name)


def _sample(tmp_path):
    root = tmp_path / "sample"
    root.mkdir()
    _git(root, "init", "-b", "sample")
    _commit(root, "base.txt", "recovered\n")
    recovered = _git(root, "rev-parse", "HEAD")
    _commit(root, "keep.txt", "old\n")
    baseline = _git(root, "rev-parse", "HEAD")
    _commit(root, "keep.txt", "new\n")
    candidate = _git(root, "rev-parse", "HEAD")
    tree = _git(root, "rev-parse", "HEAD^{tree}")
    return root, candidate, tree, baseline, recovered


def _evidence(tmp_path, baseline, running, recoverable=None, *, health="ok", build=None, description=None):
    folder = tmp_path / "evidence"
    folder.mkdir()
    recovered = recoverable or running
    (folder / "version.json").write_text(json.dumps({"running_sha": running}))
    (folder / "health.json").write_text(json.dumps({"status": health}))
    (folder / "build-sha.txt").write_text((build if build is not None else running) + "\n")
    text = description or f"host_test_failed rollback={recovered} at=2026-01-01T00:00:00Z"
    (folder / "deployment.json").write_text(json.dumps({
        "context": "macmini/deployment-v1", "state": "failure", "sha": baseline,
        "description": text, "creator": {"login": "layho"},
    }))
    return folder


def _accept(root, candidate, tree, baseline, recovered, evidence):
    return precheck(
        root, candidate, tree, ALLOWED_CHECKOUT, test_baseline=baseline, running=recovered,
        recoverable=recovered, evidence=evidence, allowed_paths=frozenset({"keep.txt"}),
    )


def test_sample_binds_baseline_running_and_recoverable_separately(tmp_path):
    root, candidate, tree, baseline, recovered = _sample(tmp_path)
    evidence = _evidence(tmp_path, baseline, recovered)

    result = _accept(root, candidate, tree, baseline, recovered, evidence)

    assert result.accepted is True
    assert result.reason == "accepted"
    assert result.test_baseline == baseline
    assert result.running == recovered
    assert result.recoverable == recovered
    assert result.test_baseline != result.recoverable
    assert result.paths == ("keep.txt",)


def test_sample_rejects_missing_health_evidence(tmp_path):
    root, candidate, tree, baseline, recovered = _sample(tmp_path)
    evidence = _evidence(tmp_path, baseline, recovered)
    (evidence / "health.json").unlink()

    result = _accept(root, candidate, tree, baseline, recovered, evidence)

    assert result.accepted is False
    assert result.reason == "evidence-insufficient"


def test_sample_rejects_unhealthy_version(tmp_path):
    root, candidate, tree, baseline, recovered = _sample(tmp_path)

    result = _accept(root, candidate, tree, baseline, recovered,
                     _evidence(tmp_path, baseline, recovered, health="unavailable"))

    assert result.reason == "health-not-ok"


def test_sample_rejects_build_sha_that_disagrees_with_version(tmp_path):
    root, candidate, tree, baseline, recovered = _sample(tmp_path)

    result = _accept(root, candidate, tree, baseline, recovered,
                     _evidence(tmp_path, baseline, recovered, build=baseline))

    assert result.reason == "version-mismatch"


def test_sample_rejects_test_baseline_used_as_the_rollback_record(tmp_path):
    root, candidate, tree, baseline, recovered = _sample(tmp_path)
    evidence = _evidence(
        tmp_path, baseline, baseline,
        description=f"host_test_failed rollback={baseline} at=2026-01-01T00:00:00Z",
    )

    result = precheck(
        root, candidate, tree, ALLOWED_CHECKOUT, test_baseline=baseline, running=baseline,
        recoverable=baseline, evidence=evidence, allowed_paths=frozenset({"keep.txt"}),
    )

    assert result.reason == "baseline-used-as-rollback"


def test_sample_rejects_tree_mismatch(tmp_path):
    root, candidate, _tree, baseline, recovered = _sample(tmp_path)

    result = _accept(root, candidate, baseline, baseline, recovered, _evidence(tmp_path, baseline, recovered))

    assert result.reason == "tree-mismatch"


def test_sample_rejects_checkout_outside_allowlist(tmp_path):
    root, candidate, tree, baseline, recovered = _sample(tmp_path)

    result = precheck(
        root, candidate, tree, "/tmp/other-checkout", test_baseline=baseline, running=recovered,
        recoverable=recovered, evidence=_evidence(tmp_path, baseline, recovered),
        allowed_paths=frozenset({"keep.txt"}),
    )

    assert result.reason == "checkout-not-allowed"


def test_sample_rejects_path_outside_allowlist(tmp_path):
    root, candidate, tree, baseline, recovered = _sample(tmp_path)

    result = precheck(
        root, candidate, tree, ALLOWED_CHECKOUT, test_baseline=baseline, running=recovered,
        recoverable=recovered, evidence=_evidence(tmp_path, baseline, recovered),
        allowed_paths=frozenset({"other.txt"}),
    )

    assert result.reason == "path-not-allowed"


def test_sample_rejects_baseline_that_is_not_an_ancestor(tmp_path):
    root, candidate, tree, baseline, recovered = _sample(tmp_path)
    _git(root, "checkout", "--orphan", "side")
    (root / "side.txt").write_text("side\n")
    _git(root, "add", "--", "side.txt")
    _git(root, "commit", "-m", "side")
    side = _git(root, "rev-parse", "HEAD")

    result = precheck(
        root, candidate, tree, ALLOWED_CHECKOUT, test_baseline=side, running=recovered,
        recoverable=recovered, evidence=_evidence(tmp_path, side, recovered),
        allowed_paths=frozenset({"keep.txt"}),
    )

    assert result.reason == "baseline-not-ancestor"


def test_sample_rejects_malformed_candidate(tmp_path):
    root, _candidate, tree, baseline, recovered = _sample(tmp_path)

    result = precheck(
        root, "not-a-sha", tree, ALLOWED_CHECKOUT, test_baseline=baseline, running=recovered,
        recoverable=recovered, evidence=_evidence(tmp_path, baseline, recovered),
        allowed_paths=frozenset({"keep.txt"}),
    )

    assert result.reason == "evidence-insufficient"


def test_sample_rejects_empty_diff(tmp_path):
    root, _candidate, _tree, baseline, recovered = _sample(tmp_path)
    _git(root, "checkout", "--detach", baseline)
    _git(root, "commit", "--allow-empty", "-m", "empty")
    candidate = _git(root, "rev-parse", "HEAD")
    tree = _git(root, "rev-parse", "HEAD^{tree}")

    result = _accept(root, candidate, tree, baseline, recovered, _evidence(tmp_path, baseline, recovered))

    assert result.reason == "evidence-insufficient"


def test_sample_rejects_source_aimed_at_the_allowed_checkout(tmp_path):
    result = precheck(
        ALLOWED_CHECKOUT, EXACT_CANDIDATE, EXACT_TREE, ALLOWED_CHECKOUT,
        test_baseline=EXACT_TEST_BASELINE, running=EXACT_RUNNING, recoverable=EXACT_RECOVERABLE,
        evidence=tmp_path, allowed_paths=EXACT_PATHS,
    )

    assert result.accepted is False
    assert result.reason == "evidence-insufficient"


def _contained(tmp_path):
    dest = tmp_path / "contained"
    dest.mkdir(mode=0o700)
    _git(dest, "init", "-b", "contained")
    for path in (dest, dest / ".git"):
        os.chmod(path, 0o700)
    os.chmod(dest / ".git" / "config", 0o644)
    tip = _git(ROOT, "rev-parse", "HEAD")
    subprocess.run(
        ["/usr/bin/git", "-C", str(dest), "fetch", "--no-tags", str(ROOT),
         tip, EXACT_TEST_BASELINE, EXACT_RUNNING],
        check=True, env=ENV, capture_output=True,
    )
    tree = _git(dest, "rev-parse", tip + "^{tree}")
    names = tuple(sorted(line for line in _git(
        dest, "diff", "--name-only", EXACT_TEST_BASELINE, tip,
    ).splitlines() if line))
    return dest, tip, tree, names


def _branch(tmp_path, **overrides):
    source, tip, tree, names = _contained(tmp_path)
    evidence = _evidence(
        tmp_path, EXACT_TEST_BASELINE, EXACT_RUNNING,
        description=f"host_test_failed rollback={EXACT_RECOVERABLE} at=2026-12-30T03:26:56Z",
    )
    values = dict(
        test_baseline=EXACT_TEST_BASELINE, running=EXACT_RUNNING, recoverable=EXACT_RECOVERABLE,
        evidence=evidence, allowed_paths=frozenset(names),
    )
    values.update(overrides)
    tree = values.pop("tree", tree)
    return precheck(source, tip, tree, ALLOWED_CHECKOUT, **values), names


def test_branch_tree_binds_the_gitea_baseline_separately(tmp_path):
    result, names = _branch(tmp_path)

    assert result.accepted is True
    assert result.test_baseline == EXACT_TEST_BASELINE
    assert result.running == EXACT_RUNNING
    assert result.recoverable == EXACT_RECOVERABLE
    assert result.test_baseline != result.recoverable
    assert result.paths == names
    assert "deploy/hostops/artifact_precheck.py" in names


def test_exact_tree_rejects_the_gitea_sha_as_the_recoverable_pin(tmp_path):
    result, _names = _branch(tmp_path, recoverable=EXACT_TEST_BASELINE)

    assert result.accepted is False
    assert result.reason == "recoverable-mismatch"


def test_exact_tree_rejects_missing_version_evidence(tmp_path):
    evidence = _evidence(
        tmp_path, EXACT_TEST_BASELINE, EXACT_RUNNING,
        description=f"host_test_failed rollback={EXACT_RECOVERABLE} at=2026-12-30T03:26:56Z",
    )
    (evidence / "version.json").unlink()

    result = precheck(
        ROOT, EXACT_CANDIDATE, EXACT_TREE, ALLOWED_CHECKOUT, test_baseline=EXACT_TEST_BASELINE,
        running=EXACT_RUNNING, recoverable=EXACT_RECOVERABLE, evidence=evidence,
        allowed_paths=EXACT_PATHS,
    )

    assert result.reason == "evidence-insufficient"


def test_branch_tree_rejects_a_narrower_allowlist(tmp_path):
    source, tip, tree, names = _contained(tmp_path)
    evidence = _evidence(
        tmp_path, EXACT_TEST_BASELINE, EXACT_RUNNING,
        description=f"host_test_failed rollback={EXACT_RECOVERABLE} at=2026-12-30T03:26:56Z",
    )

    result = precheck(
        source, tip, tree, ALLOWED_CHECKOUT, test_baseline=EXACT_TEST_BASELINE,
        running=EXACT_RUNNING, recoverable=EXACT_RECOVERABLE, evidence=evidence,
        allowed_paths=frozenset(names) - {names[0]},
    )

    assert result.reason == "path-not-allowed"


def test_branch_tree_rejects_a_different_tree_pin(tmp_path):
    result, _names = _branch(tmp_path, tree=EXACT_TEST_BASELINE)

    assert result.reason == "tree-mismatch"
