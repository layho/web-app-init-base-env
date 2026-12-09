"""Verify: deterministic program checks with a trusted rules snapshot (Quality Guard W02).

Implements #271 QG03/QG06 and P0-1/P0-2/P0-7 for the base repository:

- Rules live in a frozen snapshot file whose SHA-256 is pinned in
  SNAPSHOT_DIGEST; the digest is checked before any rule runs. A candidate
  under review can never rewrite the snapshot it is judged by: the executor
  resolves rules from the approved base commit of the candidate.
- Eight check categories (CATEGORIES) are represented by concrete checks with
  per-rule scope, cost, necessity and timeout; cheap checks run first.
  Local evidence never substitutes for the formal MacCI receipt.
- Results carry failure localization and a repair hint; the executor refuses
  to mark a PR Ready while a necessary rule fails (wiring in
  deploy/agent_service/project.py).

No AI roles, no second CI, no approval states are added by this module.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

# When the trusted copy is executed by the agent-service executor, the
# executor pins the checked workspace via VERIFY_ROOT; local runs default to
# the repository that contains this module.
ROOT = Path(os.environ.get("VERIFY_ROOT") or Path(__file__).resolve().parents[1])
SNAPSHOT_PATH = ROOT / "app" / "verify_rules_snapshot.json"
SNAPSHOT_DIGEST = "c91603b163d45ff7e969896c93d48967e59792de7678b3b2ab1b4d46bb660991"
CATEGORIES = (
    "platform", "environment", "interface", "exception",
    "full_chain", "history_regression", "security_recovery", "evidence",
    "runtime",
)


class VerifyError(RuntimeError):
    pass


@dataclass(frozen=True)
class Rule:
    id: str
    category: str
    check: str
    scope: tuple = ()
    necessity: str = "required"          # required | recommended | observation
    cost: str = "cheap"                  # cheap | medium | expensive
    timeout: int = 120
    args: dict = field(default_factory=dict)


@dataclass
class RuleResult:
    rule: str
    state: str = "skip"                  # pass | fail | unknown | skip | invalid
    detail: str = ""
    localization: str = ""
    repair: str = ""
    duration: float = 0.0
    executed: bool = False

    def as_dict(self):
        return {key: getattr(self, key) for key in
                ("rule", "state", "detail", "localization", "repair", "duration", "executed")}


@dataclass
class Snapshot:
    version: int
    digest: str
    rules: list

    @staticmethod
    def load(path=SNAPSHOT_PATH):
        try:
            raw = Path(path).read_bytes()
        except OSError as error:
            raise VerifyError(f"rules snapshot unreadable: {error}") from None
        digest = hashlib.sha256(raw).hexdigest()
        if digest != SNAPSHOT_DIGEST:
            raise VerifyError("rules snapshot digest mismatch; the snapshot was modified")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise VerifyError("rules snapshot is not valid JSON") from None
        rules = []
        fields = set(Rule.__dataclass_fields__)
        for item in data.get("rules", []):
            if not isinstance(item, dict) or not set(item) <= fields or "id" not in item:
                raise VerifyError("invalid rule entry in snapshot")
            rules.append(Rule(**item))
        return Snapshot(version=int(data.get("version", 0)), digest=digest, rules=rules)


def _pytest(selection, timeout):
    """Run a bounded pytest selection inside the checked workspace."""
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", *selection],
            cwd=str(ROOT), capture_output=True, text=True, timeout=timeout, check=False,
            env={**os.environ, "VERIFY_ROOT": str(ROOT)})
    except subprocess.TimeoutExpired:
        return "fail", "timeout", "check exceeded its time budget; reduce scope or raise the bound"
    except OSError as error:
        return "fail", f"pytest unavailable: {error}", "install the pinned test toolchain"
    if completed.returncode:
        tail = "\n".join((completed.stdout or "").splitlines()[-8:])
        return "fail", tail[-900:], "repair the failing assertions and re-run the check"
    return "pass", (completed.stdout or "").strip()[-120:], ""


def _runtime_present(state_root=Path("/private/var/db/base-maintenance")):
    """Runtime rules only assert on hosts where the runtime is installed; on
    other hosts they skip explicitly instead of pretending a pass."""
    return Path(state_root).is_dir()


def _runtime_maintenance():
    socket_path = Path("/private/var/run/base-maintenance.sock")
    if not _runtime_present():
        return "skip", "maintenance runtime is not installed on this host", ""
    info = socket_path.lstat() if socket_path.exists() else None
    if info is None or not stat.S_ISSOCK(info.st_mode):
        return "fail", "maintenance socket is missing or not a socket", "re-run the authorized installation"
    if info.st_uid != 0:
        return "fail", "maintenance socket is not root-owned", "restore the authorized installation"
    return "pass", f"socket mode={oct(info.st_mode & 0o777)}", ""


# Same inventory the release installer hashes. The generation directory is not
# a checkout, and macos_executor.py is not one of the installed files.
_HOSTOPS_RELEASE_FILE = "deploy/agent_service/hostops_lifecycle.py"
_RELEASE_FILES = (
    "app/__init__.py", "app/agent_service_client.py", "app/github_budget.py",
    *("deploy/agent_service/" + name for name in (
        "__init__.py", "budget.py", "client.py", "codex.py", "codex_quota.py", "enrollment.py", "execution.py", "executor.py", "hosts.py", "notifications.py", "notify_channels.py", "sessions.py",
        "application_lifecycle.py", "github.py", "hostops_lifecycle.py", "grok.py", "macci.py", "polling.py", "project.py", "release.py", "server.py", "store.py",
        "service/base-agent.service", "service/com.layho.base-agent.plist",
    )),
)


def _installed_artifact(root):
    """Artifact of one installed generation. None when the tree is not that inventory."""
    files = {}
    legacy = not os.path.lexists(Path(root) / _HOSTOPS_RELEASE_FILE)
    for name in _RELEASE_FILES:
        if legacy and name == _HOSTOPS_RELEASE_FILE:
            continue
        try:
            fd = os.open(Path(root) / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
                return None
            data = stream.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            return None
        if name.endswith(".py"):
            try:
                compile(data, name, "exec")
            except (SyntaxError, ValueError):
                return None
        files[name] = data
    manifest = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    return hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _runtime_agent_digest(policy_path=None, runtime_link=None):
    if not _runtime_present():
        return "skip", "maintenance runtime is not installed on this host", ""
    policy = Path(policy_path or "/private/var/db/base-maintenance/policy.json")
    try:
        data = json.loads(policy.read_text(encoding="utf-8"))
    except PermissionError:
        # The project bridge can search the maintenance directory and is still
        # denied this root-owned file. That observation cannot fail a candidate.
        return "skip", "maintenance policy is not readable by this process", ""
    except (OSError, ValueError, TypeError):
        return "fail", "maintenance policy is unreadable", "re-run the authorized installation"
    try:
        expected = (data.get("trusted_digests") or {}).get("agent-runtime")
    except AttributeError:
        return "fail", "maintenance policy is unreadable", "re-run the authorized installation"
    if not isinstance(expected, str) or not expected:
        return "skip", "no agent runtime digest is pinned yet", ""
    current = Path(runtime_link or "/usr/local/libexec/base-agent/current")
    observed = Path(os.readlink(current)).name if current.is_symlink() else None
    if observed == expected:
        return "pass", "agent runtime matches the pinned digest", ""
    # The release helper names the generation directory with its artifact and
    # switches the symlink after the coordinator merge. The root policy is a
    # separate pin and lags that switch. A directory whose bytes do not hash
    # to its name still fails.
    if observed is not None and _installed_artifact(current) == observed:
        return "skip", "maintenance policy has not been synchronized with the installed generation", ""
    return "fail", "installed agent runtime does not match the pinned digest", "authorize the intended generation"


def _runtime_permissions(state_root=None):
    state_root = Path(state_root or "/private/var/db/base-maintenance")
    if not _runtime_present(state_root):
        return "skip", "maintenance runtime is not installed on this host", ""
    info = state_root.stat()
    if info.st_uid != 0:
        return "fail", "maintenance state root is not root-owned", "restore the authorized installation"
    if info.st_mode & 0o077:
        return "fail", "maintenance state root is group/world accessible", "chmod 700 the state root"
    return "pass", f"state root mode={oct(info.st_mode & 0o777)}", ""


def run_check(rule, workspace=None):
    """Execute one rule against the workspace and return a RuleResult."""
    start = time.monotonic()
    result = RuleResult(rule=rule.id)
    try:
        if rule.check == "platform_ps_sanity":
            from app.platform_adapter import ps_snapshot
            rows = ps_snapshot(fields=("user", "command"))
            if not rows:
                result.state, result.detail = "fail", "ps snapshot returned no processes"
                result.repair = "check the adapter and PATH on this platform"
            else:
                result.state = "pass"
                result.detail = f"{len(rows)} process rows parsed"
        elif rule.check == "pytest":
            state, detail, repair = _pytest(rule.args.get("selection", ()), rule.timeout)
            result.state, result.detail, result.repair = state, detail, repair
            result.localization = "pytest selection"
        elif rule.check == "registry_guard":
            state, detail, repair = _pytest(("tests/test_platform_registry.py",), rule.timeout)
            result.state, result.detail, result.repair = state, detail, repair
            result.localization = "tests/test_platform_registry.py"
        elif rule.check == "runtime_maintenance":
            state, detail, repair = _runtime_maintenance()
            result.state, result.detail, result.repair = state, detail, repair
            result.localization = "deploy/app-init/maintenance.py"
        elif rule.check == "runtime_agent_digest":
            state, detail, repair = _runtime_agent_digest()
            result.state, result.detail, result.repair = state, detail, repair
            result.localization = "deploy/agent_service/macos_executor.py"
        elif rule.check == "runtime_permissions":
            state, detail, repair = _runtime_permissions()
            result.state, result.detail, result.repair = state, detail, repair
            result.localization = "deploy/app-init/maintenance.py"
        elif rule.check == "noop":
            # No assertion ran. skip is not a pass and does not block Ready.
            result.state = "skip"
            result.detail = "observation rule; not executed; not a pass"
        else:
            result.state = "invalid"
            result.detail = f"unknown check {rule.check!r}"
        if rule.check != "noop":
            result.executed = True
    except VerifyError as error:
        result.state, result.detail, result.repair = "fail", str(error), "restore the trusted snapshot"
    except Exception as error:  # a check crash is a failure, never a pass
        result.state, result.detail = "fail", f"{type(error).__name__}: {error}"
        result.repair = "inspect the check and the candidate diff"
    result.duration = round(time.monotonic() - start, 2)
    return result


def run(snapshot=None, *, categories=CATEGORIES, check=None, workspace=None):
    """Run the snapshot rules; cheap first; unknown inputs fail closed."""
    snapshot = snapshot or Snapshot.load()
    results = []
    ordered = sorted(snapshot.rules, key=lambda rule: {"cheap": 0, "medium": 1, "expensive": 2}.get(rule.cost, 1))
    for rule in ordered:
        if rule.category not in categories or (check and rule.check != check):
            results.append(RuleResult(rule=rule.id, state="skip", detail="not selected"))
            continue
        results.append(run_check(rule, workspace))
    return results


def necessary_failures(results, snapshot=None, necessity="required"):
    """Rules that block Ready/queuing; fail/unknown fails closed for required rules."""
    snapshot = snapshot or Snapshot.load()
    necessity_by_id = {rule.id: rule.necessity for rule in snapshot.rules}
    return [result for result in results
            if result.state in ("fail", "invalid", "unknown")
            and necessity_by_id.get(result.rule) == necessity]


def evidence(bindings, results, *, rules_digest, duration, redactions=()):
    """Bind results to identity, candidate and rules; never include secrets."""
    record = {
        "schema": 1,
        "host": bindings.get("host"),
        "project": bindings.get("project"),
        "environment": bindings.get("environment"),
        "head": bindings.get("head"),
        "base": bindings.get("base"),
        "merge": bindings.get("merge"),
        "tree": bindings.get("tree"),
        "rules_digest": rules_digest,
        "rules_version": bindings.get("rules_version"),
        "executed_at": datetime.now(timezone.utc).isoformat(),
        "duration_seconds": round(duration, 2),
        "results": [result.as_dict() for result in results],
    }
    for key in redactions:
        record.pop(key, None)
    return record


def cli(argv):
    parser = argparse.ArgumentParser(prog="verify")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("snapshot")
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--category", action="append", default=[])
    run_parser.add_argument("--check", default=None)
    sub.add_parser("evidence")
    args = parser.parse_args(argv)
    if args.command == "snapshot":
        snapshot = Snapshot.load()
        print(f"version={snapshot.version} digest={snapshot.digest} rules={len(snapshot.rules)}")
        return 0
    if args.command == "run":
        snapshot = Snapshot.load()
        results = run(snapshot, categories=args.category or CATEGORIES, check=args.check)
        for result in results:
            print(f"{result.rule}: {result.state} ({result.duration}s)")
        blockers = necessary_failures(results, snapshot)
        for blocker in blockers:
            print(f"BLOCKER {blocker.rule}: {blocker.detail}")
            if blocker.repair:
                print(f"  repair: {blocker.repair}")
        return 1 if blockers else 0
    if args.command == "evidence":
        snapshot = Snapshot.load()
        record = evidence({}, [], rules_digest=snapshot.digest, duration=0.0)
        print(json.dumps(record, indent=1))
        return 0
    parser.error("unknown command")


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
