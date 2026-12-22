import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
import tarfile
import unittest
from unittest.mock import patch
import pytest
import runner

HEAD, BASE, MERGE = 'a'*40, 'b'*40, 'c'*40
REPO = 'layho/web-app-init-base-env'


def preview_target(root):
    evidence = root / "basepreview-evidence"
    evidence.mkdir(mode=0o700, exist_ok=True)
    evidence.chmod(0o700)
    results = root / "basepreview-results"
    results.mkdir(mode=0o700, exist_ok=True)
    results.chmod(0o700)
    return {"schema": 1, "repository": REPO, "environment": "preview",
            "host_id": "test-preview", "service_uid": os.getuid(),
            "reader_uid": os.getuid(), "checkout": str(root / "private-preview"),
            "evidence_dir": str(evidence), "result_dir": str(results)}

def pr():
    return {'state': 'open', 'draft': False, 'author_association': 'OWNER', 'number': 14, 'head': {'repo': {'full_name': REPO}, 'sha': HEAD}, 'base': {'ref': 'preview', 'sha': BASE}}


def test_gitea_status_field_completes_the_same_candidate():
    passed = runner.description(BASE, MERGE, "passed")
    assert runner.completed(
        [{"context": runner.CONTEXT, "status": "success", "description": passed}], BASE, MERGE) is True
    failed = runner.description(BASE, MERGE, "fetch-failed")
    rows = [{"context": runner.CONTEXT, "status": "failure", "description": failed} for _ in range(3)]
    assert runner.completed(rows[:2], BASE, MERGE) is False
    assert runner.completed(rows, BASE, MERGE) is True
    assert runner.commit_status_state({"state": "error", "status": "success"}) == "error"
    assert runner.commit_status_state({"state": None, "status": "success"}) == "success"
    assert runner.commit_status_state({"status": "failure"}) == "failure"
    assert runner.branch_commit_sha({"commit": {"id": HEAD}}) == HEAD
    assert runner.branch_commit_sha({"commit": {"sha": BASE, "id": HEAD}}) == BASE

class RunnerTests(unittest.TestCase):
    def test_scheduled_worker_runs_only_matching_requested_draft(self):
        from contextlib import ExitStack, nullcontext
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "github-token"
            token.write_text("a" * 40)
            token.chmod(0o600)
            draft = {**pr(), "draft": True, "user": {"login": "layho"}}
            def api(_, path):
                if "/pulls?" in path:
                    return [draft]
                if "/statuses?" in path:
                    return []
                return draft

            for requested_base in (HEAD, BASE):
                request = {"head": HEAD, "base": requested_base, "expires_at": 1000}
                with self.subTest(base=requested_base), ExitStack() as stack:
                    fixes = {
                        "ROOT": root, "REPOS": {REPO: {"preview"}},
                    }
                    for name, value in fixes.items():
                        stack.enter_context(patch.object(runner, name, value))
                    for name, value in {
                        "token_file": token, "lock": nullcontext(), "deliver_pending_reports": True,
                        "docker_command": None, "current_candidate": (HEAD, BASE, MERGE),
                        "pending_preview_manual_requests": {(14, HEAD, requested_base): request},
                        "claim_preview_manual_request": True, "finish_preview_manual_request": None,
                    }.items():
                        stack.enter_context(patch.object(runner, name, return_value=value))
                    stack.enter_context(patch.object(runner, "api", side_effect=api))
                    stack.enter_context(patch.object(runner.subprocess, "run"))
                    stack.enter_context(patch.object(runner.time, "time", return_value=150))
                    stack.enter_context(patch("sys.argv", ["runner.py"]))
                    stack.enter_context(patch.object(runner, "Progress", return_value=nullcontext(
                        type("Progress", (), {"update": None})())))
                    stack.enter_context(patch.object(runner, "finish_progress"))
                    status = stack.enter_context(patch.object(runner, "status"))
                    test = stack.enter_context(patch.object(runner, "test_candidate",
                                                            return_value=("success", MERGE, "passed")))
                    self.assertEqual(runner.main(), 0)
                    if requested_base == BASE:
                        test.assert_called_once()
                        self.assertEqual(status.call_args.args[-2:], (None, "pending"))
                        saved = json.loads(next((root / "report-outbox").glob("*.json")).read_text())
                        self.assertEqual((saved["state"], saved["phase"]), ("success", "passed"))
                        self.assertIs(saved["terminal_pending"], True)
                    else:
                        test.assert_not_called()

    def test_legacy_preview_guard_blocks_merger_and_releases(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner, "ROOT", Path(tmp)):
            with runner.preview_test_guard(True) as acquired:
                self.assertTrue(acquired)
                with (Path(tmp) / "preview-merge.lock").open("a") as merger:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(merger, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with runner.preview_test_guard(True) as busy:
                        self.assertFalse(busy)
            with runner.preview_test_guard(True) as acquired:
                self.assertTrue(acquired)
            with runner.preview_test_guard(False) as acquired:
                self.assertTrue(acquired)

    def test_legacy_preview_drains_prior_merge_before_test_dispatch(self):
        from contextlib import ExitStack, nullcontext
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            token = root / "github-token"
            token.write_text("a" * 40)
            token.chmod(0o600)
            ready = {**pr(), "user": {"login": "layho"}}
            def api(_, path):
                if "/pulls?" in path:
                    return [ready]
                if "/statuses?" in path:
                    return []
                return ready
            for name, value in {"ROOT": root, "REPOS": {REPO: {"preview"}}, "ISOLATED": False}.items():
                stack.enter_context(patch.object(runner, name, value))
            for name, value in {"token_file": token, "lock": nullcontext(), "deliver_pending_reports": True,
                                "docker_command": None, "pending_preview_manual_requests": {}}.items():
                stack.enter_context(patch.object(runner, name, return_value=value))
            stack.enter_context(patch.object(runner, "api", side_effect=api))
            stack.enter_context(patch.object(runner.subprocess, "run"))
            stack.enter_context(patch("sys.argv", ["runner.py"]))
            preflight = stack.enter_context(patch.object(runner, "advance_preview_before_test", return_value=True))
            # Prior candidate integrates while preflight runs. The old candidate
            # cannot be tested after the branch moves.
            stack.enter_context(patch.object(runner, "current_candidate", side_effect=[
                (HEAD, BASE, MERGE), (HEAD, "d" * 40, "e" * 40)]))
            test = stack.enter_context(patch.object(runner, "test_candidate"))
            status = stack.enter_context(patch.object(runner, "status"))
            self.assertEqual(runner.main(), 0)
            preflight.assert_called_once()
            test.assert_not_called()
            status.assert_not_called()

    def test_foundation_managed_and_owner_lanes_share_one_merge_gate(self):
        import fcntl
        from contextlib import ExitStack, nullcontext
        from unittest.mock import Mock

        for branch, registered, expected in (
            ("agent/task-1", True, "managed"),
            ("agent/task-1", False, "wait"),
            ("codex/owner-fix", False, "owner"),
        ):
            with self.subTest(branch=branch, registered=registered), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                root = Path(tmp)
                token = root / "github-token"
                token.write_text("a" * 40)
                token.chmod(0o600)
                candidate = pr()
                candidate["head"]["ref"] = branch
                candidate["user"] = {"login": "layho"}

                def api(_, path):
                    if "/pulls?" in path:
                        return [candidate]
                    if "/statuses?" in path:
                        return []
                    return candidate

                coordinator = []

                def run(args, **_):
                    return None

                def run_group(args, timeout):
                    if str(args[1]).endswith("merge_preview.py"):
                        with (root / "preview-merge.lock").open("a") as gate:
                            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        coordinator.append(args)

                managed = Mock()
                managed.routes = {REPO: {}}
                managed.resolve.return_value = {"repository": REPO} if registered else None
                for name, value in {"ROOT": root, "REPOS": {REPO: {"preview"}}, "ISOLATED": False}.items():
                    stack.enter_context(patch.object(runner, name, value))
                for name, value in {
                    "token_file": token, "lock": nullcontext(), "deliver_pending_reports": True,
                    "docker_command": None, "pending_preview_manual_requests": {},
                    "current_candidate": (HEAD, BASE, MERGE), "ManagedReceipts": managed,
                    "Progress": nullcontext(Mock()), "finish_progress": None,
                }.items():
                    stack.enter_context(patch.object(runner, name, return_value=value))
                stack.enter_context(patch.object(runner, "api", side_effect=api))
                stack.enter_context(patch.object(runner.subprocess, "run", side_effect=run))
                stack.enter_context(patch.object(runner, "run_process_group", side_effect=run_group))
                stack.enter_context(patch("sys.argv", ["runner.py"]))
                preflight = stack.enter_context(patch.object(runner, "advance_preview_before_test", return_value=True))
                test = stack.enter_context(patch.object(runner, "test_candidate",
                                                        return_value=("success", MERGE, "passed")))
                status = stack.enter_context(patch.object(runner, "status"))
                self.assertEqual(runner.main(), 0)
                preflight.assert_called_once()
                self.assertEqual(len(coordinator), int(expected != "wait"))
                self.assertEqual(test.call_count, int(expected != "wait"))
                self.assertEqual(managed.persist.call_count, int(expected == "managed"))
                self.assertEqual(managed.resolve.call_count, int(expected != "owner"))
                if expected == "owner":
                    self.assertEqual(status.call_args.args[-2:], (None, "pending"))
                    saved = json.loads(next((root / "report-outbox").glob("*.json")).read_text())
                    self.assertEqual((saved["state"], saved["phase"]), ("success", "passed"))
                    self.assertIs(saved["terminal_pending"], True)

    def test_managed_ref_change_does_not_occupy_the_slot(self):
        from contextlib import ExitStack, nullcontext
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            token = root / "github-token"
            token.write_text("a" * 40)
            token.chmod(0o600)
            candidate = pr()
            candidate["head"]["ref"] = "agent/task-1"
            candidate["user"] = {"login": "layho"}

            def api(_, path, data=None):
                if "/pulls?" in path:
                    return [candidate]
                if "/statuses?" in path:
                    return []
                return candidate

            managed = Mock()
            managed.routes = {REPO: {}}
            managed.resolve.return_value = {"repository": REPO, "pr": 14, "head": HEAD, "base": BASE, "merge": MERGE, "tree": "d" * 40, "project": "p", "environment": "preview", "task": "t"}
            for name, value in {"ROOT": root, "REPOS": {REPO: {"preview"}}, "ISOLATED": False}.items():
                stack.enter_context(patch.object(runner, name, value))
            for name, value in {
                "token_file": token, "lock": nullcontext(), "deliver_pending_reports": True,
                "docker_command": None, "pending_preview_manual_requests": {},
                "current_candidate": (HEAD, BASE, MERGE), "ManagedReceipts": managed,
                "Progress": nullcontext(Mock()), "finish_progress": None,
            }.items():
                stack.enter_context(patch.object(runner, name, return_value=value))
            stack.enter_context(patch.object(runner, "api", side_effect=api))
            stack.enter_context(patch.object(runner.subprocess, "run"))
            stack.enter_context(patch.object(runner, "run_process_group"))
            stack.enter_context(patch("sys.argv", ["runner.py"]))
            stack.enter_context(patch.object(runner, "advance_preview_before_test", return_value=True))
            stack.enter_context(patch.object(runner, "test_candidate", return_value=("error", None, "ref-changed")))
            self.assertEqual(runner.main(), 1)
            managed.persist.assert_not_called()

    def test_managed_fallback_is_limited_to_foundation_owner_ordinary_branches(self):
        candidate = pr()
        candidate["head"]["ref"] = "codex/fix"
        candidate["user"] = {"login": "layho"}
        routes = {REPO: {}, "layho/other": {}}
        with patch.object(runner, "ISOLATED", False):
            self.assertFalse(runner.uses_managed_receipt(REPO, candidate, routes))
            self.assertTrue(runner.uses_managed_receipt("layho/other", candidate, routes))
            self.assertTrue(runner.uses_managed_receipt(REPO, {**candidate, "author_association": "MEMBER"}, routes))
            candidate["head"]["ref"] = "agent/task"
            self.assertTrue(runner.uses_managed_receipt(REPO, candidate, routes))
        with patch.object(runner, "ISOLATED", True):
            self.assertTrue(runner.uses_managed_receipt(REPO, candidate, routes))

    def test_allowlist(self):
        self.assertTrue(runner.eligible(REPO, pr()))
        for key, value in [('author_association', 'NONE'), ('state', 'closed'), ('number', -1)]:
            candidate = pr(); candidate[key] = value
            self.assertFalse(runner.eligible(REPO, candidate))
        candidate = pr(); candidate['head']['repo']['full_name'] = 'other/repo'
        self.assertFalse(runner.eligible(REPO, candidate))
        candidate = pr(); candidate['base']['ref'] = 'main'
        self.assertFalse(runner.eligible(REPO, candidate))

    def test_draft_requires_targeted_operator_request(self):
        ready = pr()
        self.assertTrue(runner.test_requested(ready))
        draft = {**ready, "draft": True}
        self.assertFalse(runner.test_requested(draft))
        self.assertTrue(runner.test_requested(draft, explicit=True))
        self.assertFalse(runner.test_requested({**ready, "draft": None}, explicit=True))
        self.assertFalse(runner.test_requested({**ready, "draft": "false"}))
        self.assertFalse(runner.test_requested(draft, explicit=1))

    def test_preview_manual_queue_binds_exact_target_and_is_one_shot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o700)
            evidence = Path(preview_target(root)["evidence_dir"])
            queue = evidence / "manual-requests"
            queue.mkdir(mode=0o700)
            queue.chmod(0o700)
            target = preview_target(root)
            request_id = "1" * 32
            request = {"schema": 1, "request_id": request_id, "repository": REPO,
                       "environment": "preview", "host_id": target["host_id"],
                       "pr": 71, "head": HEAD, "base": BASE,
                       "created_at": 100, "expires_at": 200}
            path = queue / (request_id + ".json")
            path.write_text(__import__("json").dumps(request))
            path.chmod(0o600)
            with patch.object(runner, "ROOT", root), patch.object(runner, "preview_target", return_value=target):
                self.assertEqual(runner.pending_preview_manual_requests(now=150), {(71, HEAD, BASE): request})
                self.assertTrue(runner.claim_preview_manual_request(request, (HEAD, BASE, MERGE)))
                self.assertFalse(runner.claim_preview_manual_request(request, (HEAD, BASE, MERGE)))
                self.assertEqual(runner.pending_preview_manual_requests(now=150), {(71, HEAD, BASE): request})
                self.assertTrue(runner.claim_preview_manual_request(request, (HEAD, BASE, MERGE), []))
                self.assertFalse(runner.claim_preview_manual_request(request, (HEAD, BASE, MERGE), []))
                marker = runner.read_manual_marker(root / "manual-request-acks" / (request_id + ".json"))
                self.assertEqual(marker["state"], "interrupted")
                self.assertEqual(runner.pending_preview_manual_requests(now=150), {})
                (root / "manual-request-acks" / (request_id + ".json")).unlink()
                self.assertEqual(runner.pending_preview_manual_requests(now=200), {})

    def test_manual_reconciliation_does_not_retest_after_receipt_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o700)
            target = preview_target(root)
            request = {"request_id": "4" * 32, "created_at": 100}
            candidate = (HEAD, BASE, MERGE)
            receipt = {"context": runner.CONTEXT, "state": "success", "id": 29,
                       "creator": {"login": "layho"},
                       "description": runner.description(BASE, MERGE, "passed")}
            with patch.object(runner, "ROOT", root), patch.object(runner, "preview_target", return_value=target):
                self.assertTrue(runner.claim_preview_manual_request(request, candidate, [{**receipt, "id": 28}]))
                self.assertFalse(runner.claim_preview_manual_request(request, candidate, [receipt]))
                marker = runner.read_manual_marker(root / "manual-request-acks" / (request["request_id"] + ".json"))
                self.assertEqual(marker["state"], "finished")

    def test_preview_manual_queue_rejects_wrong_writer_uid_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o700)
            target = preview_target(root)
            queue = Path(target["evidence_dir"]) / "manual-requests"
            queue.mkdir(mode=0o700)
            queue.chmod(0o700)
            request_id = "2" * 32
            request = {"schema": 1, "request_id": request_id, "repository": REPO,
                       "environment": "preview", "host_id": target["host_id"],
                       "pr": 71, "head": HEAD, "base": BASE,
                       "created_at": 100, "expires_at": 200}
            path = queue / (request_id + ".json")
            path.write_text(__import__("json").dumps(request))
            path.chmod(0o600)
            with patch.object(runner, "ROOT", root), patch.object(runner, "preview_target", return_value={**target, "service_uid": os.getuid() + 1}):
                self.assertEqual(runner.pending_preview_manual_requests(now=150), {})
            path.unlink()
            path.symlink_to(root / "missing")
            with patch.object(runner, "ROOT", root), patch.object(runner, "preview_target", return_value=target):
                self.assertEqual(runner.pending_preview_manual_requests(now=150), {})

    def test_merge_identity(self):
        self.assertEqual(MERGE, runner.verify_parents(f'{MERGE} {BASE} {HEAD}', HEAD, BASE))
        for data in [f'{MERGE} {HEAD} {BASE}', f'{MERGE} {BASE}', f'bad {BASE} {HEAD}']:
            with self.assertRaises(RuntimeError):
                runner.verify_parents(data, HEAD, BASE)

    def test_dedup_includes_base(self):
        status = {'context': runner.CONTEXT, 'state': 'success', 'description': runner.description(BASE, MERGE, 'passed')}
        self.assertTrue(runner.completed([status], BASE))
        self.assertFalse(runner.completed([status], HEAD))
        self.assertFalse(runner.completed([{**status, 'state': 'pending'}, status], BASE))
        self.assertLessEqual(len(runner.description(BASE, MERGE, 'dependencies-failed')), 140)

    def test_current_candidate_ignores_stale_pr_base(self):
        candidate = pr()
        candidate['merge_commit_sha'] = MERGE
        candidate['base']['sha'] = 'd'*40
        with patch.object(runner, 'api', side_effect=[
            {'commit': {'sha': BASE}}, {'parents': [{'sha': BASE}, {'sha': HEAD}]}
        ]):
            self.assertEqual(runner.current_candidate('fake', REPO, candidate), (HEAD, BASE, MERGE))
        with patch.object(runner, 'api', side_effect=[
            {'commit': {'sha': BASE}}, {'parents': [{'sha': 'd'*40}, {'sha': HEAD}]}
        ]), patch.object(runner, 'refresh_candidate_merge', return_value=None):
            self.assertIsNone(runner.current_candidate('fake', REPO, candidate))
        refreshed = 'e' * 40
        with patch.object(runner, 'api', side_effect=[
            {'commit': {'sha': BASE}}, {'parents': [{'sha': 'd'*40}, {'sha': HEAD}]}
        ]), patch.object(runner, 'refresh_candidate_merge', return_value=refreshed) as refresh:
            self.assertEqual(runner.current_candidate('fake', REPO, candidate), (HEAD, BASE, refreshed))
            refresh.assert_called_once()

    def test_same_base_new_merge_requires_retest(self):
        status = {'context': runner.CONTEXT, 'state': 'success',
                  'description': runner.description(BASE, MERGE, 'passed')}
        self.assertTrue(runner.completed([status], BASE, MERGE))
        self.assertFalse(runner.completed([status], BASE, 'd'*40))
        status.update(state='error', description=runner.description(BASE, MERGE, 'ref-changed'))
        self.assertFalse(runner.completed([status], BASE, MERGE))

    def test_ancestor_receipt_is_not_success(self):
        status = {'context': runner.CONTEXT, 'state': 'success',
                  'description': runner.description(BASE, MERGE, 'passed')}
        self.assertFalse(runner.completed([status], 'd' * 40, MERGE))
        self.assertFalse(runner.completed([status], BASE, 'e' * 40))
        self.assertTrue(runner.completed([status], BASE, MERGE))

    def test_fetch_failure_retries_at_most_three_per_exact_candidate(self):
        def status(state='failure', result='fetch-failed', merge=MERGE):
            return {'context': runner.CONTEXT, 'state': state,
                    'description': runner.description(BASE, merge, result)}
        failure = status()
        self.assertFalse(runner.completed([failure], BASE, MERGE))
        self.assertFalse(runner.completed([failure, failure], BASE, MERGE))
        self.assertTrue(runner.completed([failure, failure, failure], BASE, MERGE))
        self.assertFalse(runner.completed([failure] * 3, BASE, 'd' * 40))
        self.assertTrue(runner.completed([status(result='pytest-failed')], BASE, MERGE))
        self.assertTrue(runner.completed([status('success', 'passed')], BASE, MERGE))
        self.assertFalse(runner.completed([status('pending'), status('success', 'passed')], BASE, MERGE))
        drifted = status(state='error', result='ref-changed')
        self.assertFalse(runner.completed([drifted, drifted, drifted], BASE, MERGE))

    def test_merge_ref_fetch_retries_only_transport_failure(self):
        import io
        err = subprocess.CalledProcessError(128, ['git', 'fetch'])
        with patch.object(runner, 'run', side_effect=[err, None]) as mocked, \
             patch.object(runner.time, 'sleep') as sleeper:
            runner.fetch_merge_ref(Path('/tmp/readonly.git'), REPO, 14, io.StringIO(), {'GIT_TERMINAL_PROMPT': '0'})
            self.assertEqual(mocked.call_count, 2)
            self.assertEqual(sleeper.call_args.args, (2,))
            args = mocked.call_args.args[0]
            self.assertEqual(args[-1], 'refs/pull/14/merge')
        with patch.object(runner, 'run', side_effect=err) as mocked, \
             patch.object(runner.time, 'sleep'):
            with self.assertRaises(subprocess.CalledProcessError):
                runner.fetch_merge_ref(Path('/tmp/readonly.git'), REPO, 14, io.StringIO(), {})
            self.assertEqual(mocked.call_count, 3)

    def test_merge_ref_fetch_timeout_retries_exact_ref(self):
        import io
        err = subprocess.TimeoutExpired(['git', 'fetch'], 120)
        log = io.StringIO()
        with patch.object(runner, 'run', side_effect=[err, None]) as mocked, \
             patch.object(runner.time, 'sleep') as sleeper:
            runner.fetch_merge_ref(Path('/tmp/readonly.git'), REPO, 14, log, {})
            self.assertEqual(mocked.call_count, 2)
            self.assertEqual(mocked.call_args_list[0].args[0], mocked.call_args_list[1].args[0])
            self.assertEqual(sleeper.call_args.args, (2,))
            self.assertIn('TimeoutExpired', log.getvalue())
        with patch.object(runner, 'run', side_effect=err) as mocked, \
             patch.object(runner.time, 'sleep') as sleeper:
            with self.assertRaises(subprocess.TimeoutExpired):
                runner.fetch_merge_ref(Path('/tmp/readonly.git'), REPO, 14, io.StringIO(), {})
            self.assertEqual(mocked.call_count, 3)
            self.assertEqual(sleeper.call_count, 2)

    def test_real_git_archive(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)/'repo'; root.mkdir()
            def git(*args):
                return subprocess.check_output(['git', '-C', str(root), *args], stderr=subprocess.DEVNULL)
            git('init', '-q')
            git('config', 'user.email', 'test@example.invalid'); git('config', 'user.name', 'test')
            for name in ['requirements.txt','frontend/package.json','frontend/package-lock.json','tests/test_example.py']:
                path = root/name; path.parent.mkdir(exist_ok=True); path.write_text('placeholder')
            git('add','.'); git('commit','-qm','fixture')
            sha = git('rev-parse','HEAD').decode().strip()
            archive=Path(d)/'source.tar'; runner.make_context(root,sha,archive)
            with tarfile.open(archive) as tf:
                self.assertNotIn('.git/config',tf.getnames())
                self.assertEqual(tf.extractfile('.macci.Dockerfile').read().decode(),runner.DOCKERFILE)
                self.assertIn('tests/test_example.py',tf.getnames())
            (root/'frontend/package-lock.json').unlink(); git('add','-u'); git('commit','-qm','missing lock')
            with self.assertRaises(RuntimeError):
                runner.make_context(root,git('rev-parse','HEAD').decode().strip(),archive)



class ReportTests(unittest.TestCase):
    def test_safe_failure_summary(self):
        raw="FAILED tests/test_demo.py::test_login - SECRET_TOKEN=ghp_secret\nFAILED /tmp/private.py::test_x - private\nERROR tests/test_trusted_entry.py::test_policy_status_is_readable_by_authorized_caller\n"
        result=runner.failure_summary(raw,"pytest-failed")
        self.assertEqual(result,[
            {"file":"tests/test_demo.py","test":"test_login","category":"pytest_failure"},
            {"file":"tests/test_trusted_entry.py","test":"test_policy_status_is_readable_by_authorized_caller","category":"pytest_failure"},
        ])
        self.assertNotIn("SECRET",str(result))
    def test_ts_error_only(self):
        result=runner.failure_summary("src/main.tsx(12,3): error TS2552: private details","frontend-failed")
        self.assertEqual(result,[{"file":"frontend/src/main.tsx","line":12,"column":3,"category":"TS2552"}])
    def test_bounded_report(self):
        raw="\n".join("FAILED tests/test_x.py::test_"+str(i) for i in range(30))
        self.assertLessEqual(len(runner.failure_summary(raw,"pytest-failed")),12)

class ProgressTests(unittest.TestCase):
    def test_progress_uses_separate_context(self):
        with patch.object(runner,"api") as api:
            progress=runner.Progress("fake",REPO,HEAD,BASE,MERGE)
            progress.update("dependencies")
            payload=api.call_args.args[2]
            self.assertEqual(payload["context"],"macmini/progress-v1")
            self.assertEqual(payload["state"],"pending")
            self.assertIn("dependencies",payload["description"])

    def test_reconcile_exact_terminal_receipt(self):
        final={"context":runner.CONTEXT,"state":"success","creator":{"login":"layho"},
               "description":runner.description(BASE,MERGE,"passed")}
        progress={"context":runner.PROGRESS_CONTEXT,"state":"pending","creator":{"login":"layho"},
                  "description":runner.description(BASE,MERGE,"test")}
        with patch.object(runner,"api") as api:
            self.assertTrue(runner.reconcile_progress("fake",REPO,HEAD,BASE,MERGE,[final,progress]))
            self.assertEqual(api.call_args.args[2]["context"],runner.PROGRESS_CONTEXT)
            self.assertEqual(api.call_args.args[2]["state"],"success")
            api.reset_mock()
            self.assertFalse(runner.reconcile_progress("fake",REPO,HEAD,BASE,MERGE,[{**final,"state":"pending"},final,progress]))
            self.assertFalse(runner.reconcile_progress("fake",REPO,HEAD,BASE,MERGE,[final,{**progress,"creator":{"login":"other"}}]))
            self.assertFalse(runner.reconcile_progress("fake",REPO,HEAD,BASE,"d"*40,[final,progress]))
            self.assertFalse(runner.reconcile_progress("fake",REPO,HEAD,BASE,MERGE,[final,{**progress,"state":"success"}]))
            api.assert_not_called()

    def test_reconcile_failure_and_transport_retry(self):
        final={"context":runner.CONTEXT,"state":"failure","creator":{"login":"layho"},
               "description":runner.description(BASE,MERGE,"pytest-failed")}
        progress={"context":runner.PROGRESS_CONTEXT,"state":"pending","creator":{"login":"layho"},
                  "description":runner.description(BASE,MERGE,"test")}
        with patch.object(runner,"api",side_effect=[OSError("offline"),None]) as api:
            self.assertFalse(runner.reconcile_progress("fake",REPO,HEAD,BASE,MERGE,[final,progress]))
            self.assertTrue(runner.reconcile_progress("fake",REPO,HEAD,BASE,MERGE,[final,progress]))
            self.assertEqual(api.call_args.args[2]["state"],"failure")

class DeploymentJournalTests(unittest.TestCase):
    def test_rollback_failure_receipt(self):
        lines=[("update_started",BASE),("update_candidate",MERGE),("update_test_build",MERGE),
               ("rollback",MERGE),("rollback_ok",BASE),("update_test_build_failed",MERGE)]
        raw="\n".join("2026-11-24T22:55:18Z\t"+code+"\t"+sha for code,sha in lines)
        result=runner.deployment_events(raw)
        self.assertEqual(len(result),1)
        self.assertEqual(result[0]["candidate"],MERGE)
        self.assertEqual(result[0]["rollback"],"ok")
        self.assertEqual(result[0]["previous"],BASE)
        self.assertEqual(runner.deployment_events(raw.split("rollback_ok")[0]),[])

    def test_deployment_status_binds_successful_rollback_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            evidence = Path(preview_target(root)["evidence_dir"])
            journal=evidence/"operations.tsv"
            journal.write_text("\n".join([
                f"2026-11-25T00:00:00Z\tupdate_started\t{BASE}",
                f"2026-11-25T00:00:01Z\tupdate_candidate\t{MERGE}",
                f"2026-11-25T00:00:02Z\tupdate_test_build\t{MERGE}",
                f"2026-11-25T00:00:03Z\trollback\t{MERGE}",
                f"2026-11-25T00:00:04Z\trollback_ok\t{BASE}",
                f"2026-11-25T00:00:05Z\tupdate_test_build_failed\t{MERGE}",
            ])+"\n")
            status_payload=[]
            def api(_token,endpoint,data=None):
                if endpoint.endswith("/statuses?per_page=100"):
                    return []
                if endpoint.endswith(f"/statuses/{MERGE}"):
                    status_payload.append(data)
                    return {}
                if "/issues?state=all&" in endpoint:
                    return []
                if endpoint.endswith("/issues"):
                    return {}
                raise AssertionError(endpoint)
            journal.chmod(0o600)
            with patch.object(runner,"preview_target",return_value=preview_target(root)), \
                 patch.object(runner,"api",side_effect=api):
                self.assertTrue(runner.report_base_deployments("fake"))
            self.assertEqual(len(status_payload),1)
            self.assertIn(f"rollback={BASE}",status_payload[0]["description"])


class ReceiptAvailabilityTests(unittest.TestCase):
    def test_report_outbox_retries_lost_ack_without_duplicate_comment(self):
        import json
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = {
                "schema": 1, "repository": REPO, "pr": 14,
                "head": HEAD, "base": BASE, "merge": MERGE,
                "run_id": "d"*32, "state": "failure", "phase": "pytest-failed",
                "started_at": 1, "finished_at": 2, "failures": [],
            }
            with patch.object(runner, "ROOT", root):
                path = runner.save_report(report)
                body = runner.REPORT_MARKER + json.dumps(report, sort_keys=True, separators=(",", ":"))
                api = Mock(side_effect=[[], OSError("lost acknowledgement"),
                                        [{"body": body, "author_association": "OWNER"}]])
                with patch.object(runner, "api", api):
                    self.assertFalse(runner.flush_reports("token"))
                    self.assertTrue(path.exists())
                    self.assertTrue(runner.flush_reports("token"))
                self.assertEqual(api.call_count, 3)
                self.assertFalse(path.exists())

    def test_failure_report_outbox_is_bounded_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = lambda run_id: {
                "schema": 1, "repository": REPO, "pr": 14,
                "head": HEAD, "base": BASE, "merge": MERGE,
                "run_id": run_id, "state": "failure", "phase": "pytest-failed",
                "started_at": 1, "finished_at": 2, "failures": [],
            }
            with patch.object(runner, "ROOT", root), \
                 patch.object(runner, "MAX_OUTBOX_REPORTS", 2), \
                 patch.object(runner, "MAX_OUTBOX_BYTES", 100000):
                first = runner.save_report(report("1"*32))
                self.assertEqual(runner.save_report(report("1"*32)), first)
                runner.save_report(report("2"*32))
                with self.assertRaisesRegex(ValueError, "capacity"):
                    runner.save_report(report("3"*32))
                self.assertEqual(sorted(p.name for p in (root/"report-outbox").glob("*.json")),
                                 ["1"*32+".json", "2"*32+".json"])
                self.assertEqual(first.stat().st_mode & 0o777, 0o600)

    def test_failure_report_outbox_byte_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = {
                "schema": 1, "repository": REPO, "pr": 14,
                "head": HEAD, "base": BASE, "merge": MERGE,
                "run_id": "a"*32, "state": "failure", "phase": "pytest-failed",
                "started_at": 1, "finished_at": 2, "failures": [],
            }
            with patch.object(runner, "ROOT", Path(tmp)), \
                 patch.object(runner, "MAX_OUTBOX_BYTES", 1):
                with self.assertRaisesRegex(ValueError, "capacity"):
                    runner.save_report(report)
                self.assertFalse((Path(tmp)/"report-outbox"/("a"*32+".json")).exists())

    def test_legacy_oversized_and_corrupt_reports_are_quarantined(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            folder=root/"report-outbox"
            folder.mkdir(mode=0o700)
            oversized=folder/"oversized.json"
            oversized.write_bytes(b"x"*(runner.MAX_REPORT_SIZE+1))
            corrupt=folder/"corrupt.json"
            corrupt.write_text("not json")
            oversized.chmod(0o600)
            corrupt.chmod(0o600)
            report={
                "schema":1,"repository":REPO,"pr":14,"head":HEAD,"base":BASE,"merge":MERGE,
                "run_id":"b"*32,"state":"failure","phase":"pytest-failed",
                "started_at":1,"finished_at":2,"failures":[],
            }
            with patch.object(runner,"ROOT",root):
                saved=runner.save_report(report)
                self.assertTrue(saved.exists())
                self.assertFalse(oversized.exists())
                self.assertFalse(corrupt.exists())
                quarantined=list((folder/"quarantine").glob("*.json"))
                self.assertEqual(len(quarantined),2)
                self.assertTrue(all(p.stat().st_mode&0o077==0 for p in quarantined))

    def test_legacy_report_quarantine_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            folder=root/"report-outbox"
            folder.mkdir(mode=0o700)
            for name in ("first.json","second.json"):
                path=folder/name
                path.write_text("corrupt")
                path.chmod(0o600)
            report={
                "schema":1,"repository":REPO,"pr":14,"head":HEAD,"base":BASE,"merge":MERGE,
                "run_id":"c"*32,"state":"failure","phase":"pytest-failed",
                "started_at":1,"finished_at":2,"failures":[],
            }
            with patch.object(runner,"ROOT",root), \
                 patch.object(runner,"MAX_QUARANTINE_REPORTS",1):
                runner.save_report(report)
            self.assertEqual(len(list((folder/"quarantine").glob("*.json"))),1)

    def test_permanent_report_failure_does_not_starve_later_outbox_entries(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            report=lambda index:{
                "schema":1,"repository":REPO,"pr":14,"head":HEAD,"base":BASE,"merge":MERGE,
                "run_id":f"{index:032x}","state":"failure","phase":"pytest-failed",
                "started_at":1,"finished_at":2,"failures":[],
            }
            with patch.object(runner,"ROOT",root):
                paths=[runner.save_report(report(i)) for i in range(41)]
                failed=paths[0]
                def api(_token,endpoint,data=None):
                    if endpoint.endswith("?per_page=100&page=1"):
                        return []
                    if data and failed.stem in data["body"]:
                        raise OSError("permanent report failure")
                    if data:
                        return {}
                    raise AssertionError(endpoint)
                with patch.object(runner,"api",side_effect=api):
                    self.assertFalse(runner.flush_reports("token"))
                    self.assertTrue(failed.exists())
                    self.assertFalse(runner.flush_reports("token"))
                    self.assertTrue(failed.exists())
                    self.assertFalse(runner.flush_reports("token"))
                self.assertEqual([p.stem for p in (root/"report-outbox").glob("*.json")],[failed.stem])

    def test_receipts_precede_docker_failure(self):
        from unittest.mock import Mock, call
        from contextlib import nullcontext
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "github-token"
            token.write_text("a" * 40)
            token.chmod(0o600)
            events = Mock()
            events.docker.side_effect = RuntimeError("unavailable")
            with patch.object(runner, "ROOT", root), \
                 patch.object(runner, "token_file", return_value=token), \
                 patch.object(runner, "lock", return_value=nullcontext()), \
                 patch.object(runner, "report_base_deployments", events.deploy), \
                 patch.object(runner, "flush_reports", events.flush), \
                 patch.object(runner, "docker_command", events.docker), \
                 patch("sys.argv", ["runner.py"]):
                self.assertEqual(runner.main(), 1)
            self.assertEqual(events.mock_calls, [call.deploy("a"*40), call.docker()])
            events.flush.assert_not_called()

    def test_receipts_only_never_accesses_docker_or_candidates(self):
        from contextlib import nullcontext
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "github-token"
            token.write_text("a"*40)
            token.chmod(0o600)
            with patch.object(runner, "ROOT", root), \
                 patch.object(runner, "token_file", return_value=token), \
                 patch.object(runner, "lock", return_value=nullcontext()), \
                 patch.object(runner, "report_base_deployments", side_effect=OSError("offline")), \
                 patch.object(runner, "flush_reports", return_value=True) as flush, \
                 patch.object(runner, "docker_command") as docker, \
                 patch.object(runner, "test_candidate") as test, \
                 patch("sys.argv", ["runner.py", "--receipts-only"]):
                self.assertEqual(runner.main(), 1)
                flush.assert_not_called()
                docker.assert_not_called()
                test.assert_not_called()


    def test_receipts_only_runs_while_worker_lock_is_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "github-token"
            token.write_text("a"*40)
            token.chmod(0o600)
            with patch.object(runner, "ROOT", root), \
                 patch.object(runner, "token_file", return_value=token), \
                 patch.object(runner, "report_base_deployments", return_value=True) as deploy, \
                 patch.object(runner, "flush_reports", return_value=True) as flush, \
                 patch.object(runner, "docker_command") as docker, \
                 patch("sys.argv", ["runner.py", "--receipts-only"]):
                with runner.lock():
                    self.assertEqual(runner.main(), 0)
                deploy.assert_called_once_with("a"*40)
                flush.assert_not_called()
                docker.assert_not_called()

    def test_concurrent_receipt_sender_defers_without_duplicate_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(runner, "ROOT", Path(tmp)), \
                 patch.object(runner, "report_base_deployments") as deploy, \
                 patch.object(runner, "flush_reports") as flush, \
                 patch.object(runner.time, "sleep") as pause:
                with runner.receipt_lock():
                    self.assertIsNone(runner.deliver_pending_reports("fake"))
                self.assertEqual(pause.call_count, runner.RECEIPT_LOCK_ATTEMPTS - 1)
                deploy.assert_not_called()
                flush.assert_not_called()
                runner.deliver_pending_reports("fake", test_receipts=True)
                deploy.assert_called_once_with("fake")
                flush.assert_not_called()

    def test_receipts_only_yields_when_peer_holds_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "github-token"
            token.write_text("a" * 40)
            token.chmod(0o600)
            with patch.object(runner, "ROOT", root), \
                 patch.object(runner, "token_file", return_value=token), \
                 patch.object(runner, "report_base_deployments") as deploy, \
                 patch.object(runner, "flush_reports") as flush, \
                 patch.object(runner, "docker_command") as docker, \
                 patch.object(runner.time, "sleep"), \
                 patch("sys.argv", ["runner.py", "--receipts-only"]):
                with runner.receipt_lock():
                    self.assertEqual(runner.main(), 0)
                deploy.assert_not_called()
                flush.assert_not_called()
                docker.assert_not_called()

    def test_fetch_drift_does_not_consume_the_fetch_failure_budget(self):
        state, detail = runner.candidate_failure("fetch", RuntimeError("Candidate SHA changed before testing"))
        self.assertEqual((state, detail), ("error", "ref-changed"))
        state, detail = runner.candidate_failure("fetch", subprocess.CalledProcessError(128, ["git"]))
        self.assertEqual((state, detail), ("failure", "fetch-failed"))
        state, detail = runner.candidate_failure("test", subprocess.CalledProcessError(41, ["docker"]))
        self.assertEqual((state, detail), ("failure", "pytest-failed"))

    def test_later_success_supersedes_repeated_schema_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = Path(preview_target(root)["evidence_dir"])
            journal = evidence / "operations.tsv"
            journal.write_text("\n".join([
                f"2026-12-06T12:26:19Z\tupdate_started\t{BASE}",
                f"2026-12-06T12:26:20Z\tupdate_candidate\t{HEAD}",
                f"2026-12-06T12:26:21Z\trollback_ok\t{BASE}",
                f"2026-12-06T12:26:22Z\tupdate_schema_failed\t{HEAD}",
                f"2026-12-06T12:31:22Z\tupdate_started\t{BASE}",
                f"2026-12-06T12:31:23Z\tupdate_candidate\t{HEAD}",
                f"2026-12-06T12:31:24Z\trollback_ok\t{BASE}",
                f"2026-12-06T12:31:25Z\tupdate_schema_failed\t{HEAD}",
                f"2026-12-06T12:59:28Z\tupdate_started\t{BASE}",
                f"2026-12-06T12:59:29Z\tupdate_candidate\t{HEAD}",
                f"2026-12-06T12:59:30Z\tupdate_ok\t{HEAD}",
            ]) + "\n")
            journal.chmod(0o600)
            posted = []

            def api(token, endpoint, data=None):
                if endpoint.endswith("/statuses?per_page=100"):
                    return []
                posted.append((endpoint, None if data is None else data.get("state")))
                return {}

            with patch.object(runner, "preview_target", return_value=preview_target(root)), \
                 patch.object(runner, "api", side_effect=api):
                self.assertTrue(runner.report_base_deployments("fake"))
            self.assertEqual(posted, [(f"/repos/{REPO}/statuses/{HEAD}", "success")])

    def test_gitea_null_pull_request_issue_is_the_deployment_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = Path(preview_target(root)["evidence_dir"])
            journal = evidence / "operations.tsv"
            journal.write_text("\n".join([
                f"2026-11-25T00:00:00Z\tupdate_started\t{BASE}",
                f"2026-11-25T00:00:01Z\tupdate_candidate\t{HEAD}",
                f"2026-11-25T00:00:02Z\tupdate_preflight_failed\t{HEAD}",
                f"2026-11-25T00:00:03Z\tupdate_started\t{BASE}",
                f"2026-11-25T00:00:04Z\tupdate_candidate\t{MERGE}",
                f"2026-11-25T00:00:05Z\tupdate_preflight_failed\t{MERGE}",
            ]) + "\n")
            journal.chmod(0o600)
            head_detail = "update_preflight_failed rollback=unknown at=2026-11-25T00:00:02Z"
            merge_detail = "update_preflight_failed rollback=unknown at=2026-11-25T00:00:05Z"
            posted = []

            def api(token, endpoint, data=None):
                if data is not None:
                    posted.append((endpoint, data.get("title")))
                    return {}
                if endpoint.endswith("/statuses?per_page=50"):
                    sha = endpoint.split("/commits/")[1].split("/")[0]
                    detail = head_detail if sha == HEAD else merge_detail
                    return [{"context": runner.DEPLOY_CONTEXT, "state": None, "status": "failure",
                             "description": detail, "creator": {"login": "layho"}}]
                if "/issues?state=all&" in endpoint:
                    return [
                        {"title": f"[BASE-DEPLOY-FAILURE {HEAD}]", "pull_request": {"html_url": "http://127.0.0.1/pulls/1"}, "user": {"login": "layho"}},
                        {"title": f"[BASE-DEPLOY-FAILURE {HEAD}]", "pull_request": None, "user": {"login": "layho"}},
                        {"title": f"[BASE-DEPLOY-FAILURE {MERGE}]", "pull_request": {"html_url": "http://127.0.0.1/pulls/2"}, "user": {"login": "layho"}},
                    ]
                raise AssertionError(endpoint)

            with patch.dict(os.environ, {"MACCI_FORGE_API": "http://127.0.0.1:3000"}), \
                 patch.object(runner, "preview_target", return_value=preview_target(root)), \
                 patch.object(runner, "api", side_effect=api):
                self.assertTrue(runner.report_base_deployments("fake"))
            self.assertEqual(posted, [(f"/repos/{REPO}/issues", f"[BASE-DEPLOY-FAILURE {MERGE}]")])

    def test_github_backoff_stops_before_the_next_candidate(self):
        from urllib.error import HTTPError
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = Path(preview_target(root)["evidence_dir"])
            journal = evidence / "operations.tsv"
            journal.write_text("\n".join([
                f"2026-11-25T00:00:00Z\tupdate_started\t{BASE}",
                f"2026-11-25T00:00:01Z\tupdate_candidate\t{HEAD}",
                f"2026-11-25T00:00:02Z\tupdate_preflight_failed\t{HEAD}",
                f"2026-11-25T00:00:03Z\tupdate_started\t{BASE}",
                f"2026-11-25T00:00:04Z\tupdate_candidate\t{MERGE}",
                f"2026-11-25T00:00:05Z\tupdate_preflight_failed\t{MERGE}",
            ]) + "\n")
            journal.chmod(0o600)
            calls = []

            def api(token, endpoint, data=None):
                calls.append(endpoint)
                raise HTTPError(endpoint, 403, "Forbidden", {}, None)

            with patch.object(runner, "preview_target", return_value=preview_target(root)), \
                 patch.object(runner, "api", side_effect=api):
                self.assertFalse(runner.report_base_deployments("fake"))
            self.assertEqual(calls, [f"/repos/{REPO}/commits/{HEAD}/statuses?per_page=100"])

    def test_unsafe_receipt_lock_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "other"
            target.write_text("unchanged")
            (root / "receipt-delivery.lock").symlink_to(target)
            with patch.object(runner, "ROOT", root), \
                 patch.object(runner, "report_base_deployments") as deploy, \
                 patch.object(runner, "flush_reports") as flush:
                runner.deliver_pending_reports("fake")
                deploy.assert_not_called()
                flush.assert_not_called()
            self.assertEqual(target.read_text(), "unchanged")


    def test_delivery_status_distinguishes_failure_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(runner, "ROOT", Path(tmp)), \
                 patch.object(runner, "report_base_deployments", side_effect=[False, True]) as deploy, \
                 patch.object(runner, "flush_reports") as flush:
                self.assertFalse(runner.deliver_pending_reports("fake", test_receipts=True))
                self.assertTrue(runner.deliver_pending_reports("fake", test_receipts=True))
                self.assertEqual(deploy.call_count, 2)
                flush.assert_not_called()

    def test_missing_deployment_journal_is_not_delivery_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            # A live pin would select the host evidence journal. Absence is the case under test.
            with patch.object(runner.Path, "home", return_value=Path(tmp)), \
                 patch.object(runner, "PREVIEW_TARGET_CONFIG", Path(tmp) / "absent-macci-target.json"), \
                 patch.object(runner, "api") as api:
                self.assertFalse(runner.report_base_deployments("fake"))
                api.assert_not_called()

    def test_deployment_receipt_failure_does_not_block_later_rows_or_channel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            evidence = Path(preview_target(root)["evidence_dir"])
            journal=evidence/"operations.tsv"
            journal.write_text("\n".join([
                f"2026-11-25T00:00:00Z\tupdate_started\t{BASE}",
                f"2026-11-25T00:00:01Z\tupdate_candidate\t{HEAD}",
                f"2026-11-25T00:00:02Z\tupdate_preflight_failed\t{HEAD}",
                f"2026-11-25T00:00:03Z\tupdate_started\t{BASE}",
                f"2026-11-25T00:00:04Z\tupdate_candidate\t{MERGE}",
                f"2026-11-25T00:00:05Z\tupdate_preflight_failed\t{MERGE}",
            ])+"\n")
            posted=[]
            def api(token, endpoint, data=None):
                if endpoint.endswith("/statuses?per_page=100"):
                    return []
                if endpoint.endswith(f"/statuses/{HEAD}"):
                    raise OSError("first candidate status unavailable")
                if endpoint.endswith(f"/statuses/{MERGE}"):
                    posted.append(("status",MERGE))
                    return {}
                if "/issues?state=all&" in endpoint:
                    return []
                if endpoint.endswith("/issues"):
                    if data["title"].endswith(HEAD+"]"):
                        raise OSError("first candidate issue unavailable")
                    posted.append(("issue",MERGE))
                    return {}
                raise AssertionError(endpoint)
            journal.chmod(0o600)
            with patch.object(runner,"preview_target",return_value=preview_target(root)), \
                 patch.object(runner,"api",side_effect=api):
                self.assertFalse(runner.report_base_deployments("fake"))
            self.assertEqual(posted,[("status",MERGE),("issue",MERGE)])

    def test_outbox_writer_can_run_during_remote_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def report(run_id):
                return {"schema":1,"repository":REPO,"pr":14,"head":HEAD,
                        "base":BASE,"merge":MERGE,"run_id":run_id,
                        "state":"failure","phase":"pytest-failed"}
            with patch.object(runner,"ROOT",root):
                first=runner.save_report(report("1"*32))
                def api(token, endpoint, data=None):
                    if data is None:
                        # Separate descriptor, nonblocking: proves the local
                        # queue lock was released before the remote request.
                        import fcntl
                        with (root/"report-outbox.lock").open("r+") as lock:
                            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                        runner.save_report(report("2"*32))
                        return []
                    return {}
                with patch.object(runner,"api",side_effect=api):
                    self.assertFalse(runner.flush_reports("token"))
                self.assertFalse(first.exists())
                self.assertTrue((root/"report-outbox"/("2"*32+".json")).exists())

    def test_delivery_does_not_unlink_replaced_queue_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            report={"schema":1,"repository":REPO,"pr":14,"head":HEAD,
                    "base":BASE,"merge":MERGE,"run_id":"3"*32,
                    "state":"failure","phase":"pytest-failed"}
            with patch.object(runner,"ROOT",root):
                path=runner.save_report(report)
                def api(token,endpoint,data=None):
                    if data is None:
                        return []
                    with runner.outbox_lock():
                        path.rename(path.with_suffix(".old"))
                        runner._save_report({**report,"pr":15})
                    return {}
                with patch.object(runner,"api",side_effect=api):
                    self.assertFalse(runner.flush_reports("token"))
                self.assertTrue(path.exists())
                self.assertIn('"pr":15',path.read_text())



class ProgressTerminalTests(unittest.TestCase):
    def test_terminal_context_is_separate(self):
        with patch.object(runner,"api") as api:
            runner.finish_progress("fake",REPO,HEAD,BASE,MERGE,"success")
            self.assertEqual(api.call_args.args[2],{"state":"success","context":runner.PROGRESS_CONTEXT,"description":runner.description(BASE,MERGE,"finished")})
    def test_reconcile_only_exact_trusted_receipt(self):
        receipt={"context":runner.CONTEXT,"state":"success","creator":{"login":"layho"},"description":runner.description(BASE,MERGE,"passed")}
        progress={"context":runner.PROGRESS_CONTEXT,"state":"pending","creator":{"login":"layho"},"description":runner.description(BASE,MERGE,"test")}
        with patch.object(runner,"finish_progress") as finish:
            runner.reconcile_progress("fake",REPO,HEAD,BASE,MERGE,[receipt,progress])
            finish.assert_called_once_with("fake",REPO,HEAD,BASE,MERGE,"success")
            finish.reset_mock()
            runner.reconcile_progress("fake",REPO,HEAD,BASE,MERGE,[{**receipt,"creator":{"login":"other"}},progress])
            runner.reconcile_progress("fake",REPO,HEAD,BASE,MERGE,[receipt,{**progress,"description":runner.description(BASE,HEAD,"test")}])
            runner.reconcile_progress("fake",REPO,HEAD,BASE,MERGE,[{**receipt,"state":"pending"},receipt,progress])
            finish.assert_not_called()

def test_coordinator_wait_covers_the_shared_budget(tmp_path, monkeypatch):
    import merge_preview as preview
    source = Path(runner.__file__).read_text()
    assert "timeout=180)" not in source
    assert source.count("run_process_group(") >= 3
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    with patch.object(runner, "run_process_group", return_value=0) as run:
        assert runner.advance_preview_before_test() is True
    assert run.call_args.args[1] == preview.COORDINATOR_TIMEOUT_SECONDS
    assert run.call_args.kwargs.get("check") is False
    assert os.environ["HOME"] == str(tmp_path)
    assert preview.COORDINATOR_TIMEOUT_SECONDS > preview.COORDINATOR_BUDGET_SECONDS


def test_script_deadline_blocks_a_fetch_that_cannot_finish(tmp_path, monkeypatch):
    import merge_preview as preview
    monkeypatch.setattr(preview, "_advance_deadline", time.monotonic() + 10)
    monkeypatch.setattr(runner, "run", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("started")))
    try:
        with pytest.raises(preview.GitCallRefused):
            with (tmp_path / "log").open("w") as handle:
                runner.github_fetch(tmp_path, "layho/web-app-init-base-env", ["refs/pull/7/merge"], handle, {})
    finally:
        preview._clear_advance_budget()


def test_running_script_deadline_is_the_fetch_budget(tmp_path, monkeypatch):
    """merge_preview.py runs as __main__. Its deadline is not the imported copy."""
    import sys
    import types
    import merge_preview as preview
    monkeypatch.setattr(preview, "_advance_deadline", None)
    script = types.ModuleType("macci_coordinator_script")
    script._advance_deadline = time.monotonic() + 5
    script._git_groups = []
    script.GIT_TIMEOUT_SECONDS = preview.GIT_TIMEOUT_SECONDS

    def fits(calls):
        return False

    class Refused(subprocess.SubprocessError):
        def __init__(self, args):
            self.cmd = ("git", *args)
            super().__init__("shared budget cannot finish this git call")

    script._network_budget_fits = fits
    script.GitCallRefused = Refused
    previous = sys.modules["__main__"]
    sys.modules["__main__"] = script
    monkeypatch.setattr(runner, "run", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("started")))
    try:
        with pytest.raises(Refused):
            with (tmp_path / "log").open("w") as handle:
                runner.github_fetch(tmp_path, "layho/web-app-init-base-env", ["refs/pull/7/merge"], handle, {})
    finally:
        sys.modules["__main__"] = previous


def test_fetch_session_is_recorded_on_the_running_script(tmp_path, monkeypatch):
    import sys
    import types
    import merge_preview as preview
    script = types.ModuleType("macci_coordinator_script")
    script._advance_deadline = time.monotonic() + 1000
    seen = []

    class Tracking(list):
        def append(self, item):
            seen.append(item)
            super().append(item)

    script._git_groups = Tracking()
    previous = sys.modules["__main__"]
    sys.modules["__main__"] = script

    class Proc:
        pid = 4242
        returncode = 0

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Proc())
    try:
        with (tmp_path / "log").open("w") as handle:
            runner.run(["git", "fetch"], handle, timeout=5, own_session=True)
    finally:
        sys.modules["__main__"] = previous
    assert seen == [4242]
    assert script._git_groups == []
    assert 4242 not in preview._git_groups


def test_budget_refusal_is_not_cached_as_a_failed_refresh(monkeypatch):
    import merge_preview as preview
    import merge_refresh
    merge_refresh.clear_cache()

    def boom(*args, **kwargs):
        raise preview.GitCallRefused(("fetch",))

    monkeypatch.setattr(runner, "github_fetch", boom)
    with pytest.raises(preview.GitCallRefused):
        runner.refresh_candidate_merge(
            "layho/web-app-init-base-env", 7, "preview", "a" * 40, "b" * 40)
    assert merge_refresh._CACHE == {}


def test_coordinator_session_is_on_the_worker_reap_list(monkeypatch):
    class Proc:
        pid = 9090
        returncode = 0

        def wait(self, timeout=None):
            assert 9090 in runner._fetch_groups
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Proc())
    runner.run_process_group(["python", "merge_preview.py"], 5)
    assert 9090 not in runner._fetch_groups


def test_worker_term_reaps_a_fetch_session():
    proc = subprocess.Popen(["sleep", "120"], start_new_session=True)
    runner._fetch_groups.append(proc.pid)
    try:
        with pytest.raises(SystemExit):
            runner._stop_fetch_sessions(signal.SIGTERM, None)
        deadline = time.time() + 2
        while time.time() < deadline:
            try:
                os.kill(proc.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        raise AssertionError("fetch session still alive")
    finally:
        try:
            runner._fetch_groups.remove(proc.pid)
        except ValueError:
            pass
        try:
            os.kill(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_worker_term_lets_the_coordinator_reap_its_fetch(tmp_path):
    grandchild = tmp_path / "grandchild"
    script = tmp_path / "coordinator.py"
    script.write_text(
        "import os, signal, subprocess, sys, time\n"
        "proc = subprocess.Popen(['sleep', '120'], start_new_session=True)\n"
        "open(sys.argv[1], 'w').write(str(proc.pid))\n"
        "def stop(signum, frame):\n"
        "    os.killpg(proc.pid, signal.SIGKILL)\n"
        "    raise SystemExit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "time.sleep(120)\n")
    proc = subprocess.Popen([sys.executable, str(script), str(grandchild)], start_new_session=True)
    deadline = time.time() + 2
    while not grandchild.exists() and time.time() < deadline:
        time.sleep(0.05)
    runner._fetch_groups.append(proc.pid)
    try:
        with pytest.raises(SystemExit):
            runner._stop_fetch_sessions(signal.SIGTERM, None)
        pid = int(grandchild.read_text())
        deadline = time.time() + 2
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        raise AssertionError("coordinator fetch still alive")
    finally:
        try:
            runner._fetch_groups.remove(proc.pid)
        except ValueError:
            pass
        for pid in (proc.pid, int(grandchild.read_text()) if grandchild.exists() else 0):
            if not pid:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_direct_child_timeout_stays_in_the_parent_group(tmp_path):
    with (tmp_path / "log").open("w") as handle:
        with pytest.raises(subprocess.TimeoutExpired):
            runner.run(["sleep", "30"], handle, timeout=0.2)
    assert os.getpid() > 0


def test_failed_merge_fetch_drops_the_shallow_lock(tmp_path):
    import merge_preview as preview
    gitdir = tmp_path / "repo.git"
    gitdir.mkdir()
    lock = gitdir / "shallow.lock"
    lock.write_text("stale")
    outside = tmp_path / "secret"
    outside.write_text("no")
    linked = tmp_path / "linked.git"
    linked.mkdir()
    (linked / "shallow.lock").symlink_to(outside)
    log = tmp_path / "fetch.log"

    def fail(args, log, timeout=300, **kwargs):
        assert timeout == preview.GIT_TIMEOUT_SECONDS
        raise subprocess.TimeoutExpired(args, timeout)

    with patch.object(runner.time, "sleep"), patch.object(runner, "run", side_effect=fail):
        with log.open("w") as handle:
            with pytest.raises(subprocess.TimeoutExpired):
                runner.github_fetch(
                    gitdir, "layho/web-app-init-base-env", ["refs/pull/7/merge"], handle, {})
    assert not lock.exists()
    runner._release_fetch_lock(linked)
    assert (linked / "shallow.lock").is_symlink()
    assert outside.read_text() == "no"
    text = log.read_text()
    assert text.count("Merge ref fetch unavailable") == 2
    assert "git@github.com:layho/web-app-init-base-env.git" not in text or "refs/pull/7/merge" in text


def test_coordinator_timeout_reaps_a_grandchild(tmp_path):
    child_file = tmp_path / "child"
    script = tmp_path / "hold.py"
    script.write_text(
        "import os, signal, subprocess, sys, time\n"
        "proc = subprocess.Popen(['sleep', '120'], start_new_session=True)\n"
        "open(sys.argv[1], 'w').write(str(proc.pid))\n"
        "def stop(signum, frame):\n"
        "    os.killpg(proc.pid, signal.SIGKILL)\n"
        "    raise SystemExit(1)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "time.sleep(120)\n")
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            runner.run_process_group([sys.executable, str(script), str(child_file)], 1)
        pid = int(child_file.read_text())
        deadline = time.time() + 2
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(pid, signal.SIGKILL)
        raise AssertionError("grandchild still alive")
    except Exception:
        if child_file.exists():
            try:
                os.kill(int(child_file.read_text()), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass
        raise


if __name__ == "__main__":
    unittest.main()


def test_installed_runner_embeds_the_helper_sources():
    import types
    from pathlib import Path
    import runner
    refresh_module = None
    cache_module = None
    for name in ("merge_refresh", "github_read_cache"):
        source = Path(name + ".py").read_text(encoding="utf-8")
        assert runner._EMBEDDED_HELPERS[name] == source
        module = types.ModuleType(name + "_embed_check")
        exec(compile(source, name + ".py", "exec"), module.__dict__)
        if name == "merge_refresh":
            refresh_module = module
        else:
            cache_module = module
    assert callable(refresh_module.deterministic_merge)
    assert callable(refresh_module.cached_merge)
    assert cache_module.allows_ttl("https://api.github.com/repos/a/b/commits/abc") is True
    assert cache_module.allows_ttl("https://api.github.com/repos/a/b/statuses/1") is False
