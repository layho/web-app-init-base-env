"""Shared, instance-scoped manual PR actions through the already trusted MacCI workers.

No direct merges, deployments, arbitrary commands, user-supplied repositories,
or web-facing GitHub tokens. A 202 response means triggered, not succeeded.
"""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
import pwd
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import uuid

from . import pr_tracking, release_acceptance, preview_macci_target

REPO = "layho/web-app-init-base-env"
SHA = re.compile(r"[0-9a-f]{40}\Z")
ROOT = Path.home() / ".local/share/macmini-pr-tests"
TEST_RUNNER = ROOT / "runner.py"
MERGE_LABEL = "com.layho.delivery.preview-merge"
APP_MERGE_LABEL = "com.layho.macci-app-main-panel"
APP_MAIN_PUBLISHERS = frozenset({"layho/macmini-office-app-panel"})
CONTEXT = "macmini/isolated-tests-v1"


class ManualActionError(Exception):
    pass


def action_scope():
    """Server-trusted installation, never user-selected repo or branch."""
    scope = pr_tracking.target()
    if (scope == (REPO, "preview") and os.getenv("APP_BASE_PREVIEW") == "1"
            and os.getenv("APP_PUBLIC_ORIGIN") == "https://base.layho.com"):
        return scope
    if (scope and scope[0] in APP_MAIN_PUBLISHERS and scope[1] == "main"
            and os.getenv("APP_BASE_PREVIEW") != "1"):
        return scope
    return None


def configured():
    return action_scope() is not None


def api(path):
    scope = action_scope()
    if scope is None:
        raise ManualActionError("当前应用没有经过授权的本机 Gitea Actions 协调器")
    try:
        if scope == (REPO, "preview"):
            return release_acceptance.api(path)
        return release_acceptance.github("/repos/" + scope[0] + path)
    except (release_acceptance.AcceptanceError, KeyError, ValueError, TypeError):
        raise ManualActionError("暂时无法读取 GitHub 最新状态，操作未执行") from None


def current_pr(number, head, base):
    if not configured():
        raise ManualActionError("当前应用未授权执行基座 CI 操作")
    if (type(number) is not int or not 1 <= number <= 1000000
            or not all(isinstance(x, str) and SHA.fullmatch(x) for x in (head, base))):
        raise ManualActionError("PR 参数无效，请刷新页面")
    repo, branch_name = action_scope()
    branch = api("/branches/" + branch_name)["commit"]["sha"]
    pr = api(f"/pulls/{number}")
    if branch != base or pr.get("head", {}).get("sha") != head:
        raise ManualActionError("代码或目标版本已变化，请刷新后重试")
    if (pr.get("state") != "open" or pr.get("base", {}).get("ref") != branch_name
            or (pr.get("head", {}).get("repo") or {}).get("full_name") != repo
            or pr.get("user", {}).get("login") != "layho"):
        raise ManualActionError("PR 状态或所属仓库不符合安全要求")
    if pr.get("mergeable") is not True or pr.get("mergeable_state") not in {"clean", "unstable"}:
        raise ManualActionError("存在代码冲突或 GitHub 尚未确认可以测试，请先处理冲突")
    merge_sha = pr.get("merge_commit_sha")
    if not isinstance(merge_sha, str) or not SHA.fullmatch(merge_sha):
        raise ManualActionError("GitHub 测试候选尚未就绪，请刷新后重试")
    commit = api("/git/commits/" + merge_sha)
    parents = [p.get("sha") for p in commit.get("parents", [])]
    if parents != [base, head]:
        if len(parents) == 2 and parents[1] == head:
            raise ManualActionError(
                "GitHub 合并候选仍基于旧 preview（候选基线 " + str(parents[0])[:12] +
                "，当前基线 " + base[:12] + "）。"
                "刷新页面不会重新生成合并候选；请先安全更新 PR 开发分支到当前 preview，"
                "再对新的 HEAD/base/merge 执行 Gitea Actions。旧测试结果不得复用。"
            )
        raise ManualActionError(
            "GitHub 合并候选的父提交与当前 HEAD/base 不匹配；未触发测试。"
            "请核对 PR mergeability 和当前分支，禁止复用旧 Gitea Actions 回执。"
        )
    return pr, merge_sha


def trusted_runner(path):
    # Only fixed files under the service user's protected MacCI directory.
    try:
        root = ROOT.lstat()
        info = path.lstat()
        if (not stat.S_ISDIR(root.st_mode) or root.st_uid != os.getuid()
                or root.st_mode & 0o022 or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid() or info.st_mode & 0o022):
            raise ManualActionError("本机测试程序权限异常，已停止")
    except OSError:
        raise ManualActionError("本机测试程序尚未安装，无法立即运行") from None


def runner_supports_lock_handoff(path):
    """Recognize protocol support in the active generation, never in its shim.

    Generation dispatchers are deliberately capability-neutral: rollback may
    select a legacy generation. Resolve the protected active pointer and inspect
    that generation's runner instead of putting a permanent capability marker
    on the stable shim.
    """
    try:
        if (_trusted_directory(path.parent) is None
                or _trusted_regular(path) is None):
            return False
        source = path.read_bytes()
        if source == (b"from _runtime_dispatch import execute as _execute_runtime\n"
                     b"_execute_runtime(globals())\n"):
            root = path.parent
            if _trusted_directory(root) is None:
                return False
            pointer_path = root / "runtime-active.json"
            if _trusted_regular(pointer_path, 4096) is None:
                return False
            pointer = json.loads(pointer_path.read_bytes())
            if (not isinstance(pointer, dict)
                    or set(pointer) != {"active", "previous"}
                    or not isinstance(pointer["active"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", pointer["active"])
                    or (pointer["previous"] is not None
                        and (not isinstance(pointer["previous"], str)
                             or not re.fullmatch(r"[0-9a-f]{64}", pointer["previous"])) )):
                return False
            store = root / "runtime-generations"
            if _trusted_directory(store) is None:
                return False
            generation = store / pointer["active"]
            if _trusted_directory(generation) is None:
                return False
            modules = {}
            for module_path in generation.iterdir():
                if (module_path.name not in {"runner.py", "merge_preview.py",
                                             "preview_journal.py"}
                        or _trusted_regular(module_path, 1024 * 1024) is None):
                    return False
                modules[module_path.name] = module_path.read_bytes()
            if not {"runner.py", "merge_preview.py"} <= modules.keys():
                return False
            manifest = {name: hashlib.sha256(body).hexdigest()
                        for name, body in modules.items()}
            generation_id = hashlib.sha256(
                json.dumps(manifest, sort_keys=True).encode("ascii")).hexdigest()
            if generation_id != pointer["active"]:
                return False
            source = modules["runner.py"]
        if len(source) > 512 * 1024:
            return False
        return re.search(r"(?m)^LOCK_HANDOFF_PROTOCOL = 1(?:[ \t]*#.*)?$",
                         source.decode("utf-8")) is not None
    except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
        return False


def _trusted_directory(path):
    try:
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022):
            return None
        return info
    except OSError:
        return None


def _trusted_regular(path, max_size=None):
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022
                or (max_size is not None and info.st_size > max_size)):
            return None
        return info
    except OSError:
        return None


def request_test(number, head, base):
    if release_acceptance.forge_provider() == "gitea":
        raise ManualActionError("Gitea 模式由 Actions 精确候选测试，不启动旧 MacCI 测试执行器")
    if action_scope() == (REPO, "preview"):
        target_path = preview_macci_target.CONFIG
        if os.path.lexists(target_path):
            try:
                target = preview_macci_target.read_target()
            except preview_macci_target.PreviewTargetError:
                raise ManualActionError("Preview 与 MacCI 的管理员目标配置无效，未提交测试") from None
            if os.getuid() == target["service_uid"]:
                return queue_preview_test(number, head, base, target)
            if os.getuid() != target["reader_uid"]:
                raise ManualActionError("当前服务身份不在 Preview/CI 目标配置中")
        else:
            try:
                account = pwd.getpwuid(os.getuid()).pw_name
            except KeyError:
                raise ManualActionError("无法确认本机 Preview 服务身份") from None
            if account in {"_basepreview", "basepreview"}:
                raise ManualActionError("跨 UID CI 请求通道尚未配置，未提交测试")
    _, merge = current_pr(number, head, base)
    repo, _ = action_scope()
    trusted_runner(TEST_RUNNER)
    lockfile = ROOT / "worker.lock"
    command = [sys.executable, str(TEST_RUNNER), "--repo", repo,
               "--pr", str(number), "--force"]
    spawn_options = {
        "stdin": subprocess.DEVNULL, "start_new_session": True, "close_fds": True,
        "env": {key: value for key, value in os.environ.items()
                if key in {"PATH", "HOME", "TMPDIR", "LANG", "LC_ALL",
                           "SSH_AUTH_SOCK", "DOCKER_HOST"}} |
               {"PYTHONDONTWRITEBYTECODE": "1"},
    }
    try:
        with lockfile.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ManualActionError("已有测试正在运行，请在其结束后点击重新测试") from None
            # Generation activation and rollback take this same worker lock.
            # Resolve the protocol only after acquiring it, so the capability
            # decision cannot race an active-pointer change before spawn.
            handoff = runner_supports_lock_handoff(TEST_RUNNER)
            if handoff:
                # The same file description remains locked in the child.
                # No gap exists between the test for a busy runner and spawn.
                with (ROOT / "manual-test-request.log").open("ab") as out:
                    subprocess.Popen(command + ["--lock-fd", str(lock.fileno())],
                                     stdout=out, stderr=out,
                                     pass_fds=(lock.fileno(),), **spawn_options)
        if not handoff:
            # A separately installed host worker may still be on the old
            # protocol. Preserve its old invocation until reviewed upgrade.
            # This legacy path retains the old scheduling race.
            with (ROOT / "manual-test-request.log").open("ab") as out:
                subprocess.Popen(command, stdout=out, stderr=out, **spawn_options)
    except OSError:
        raise ManualActionError("本机测试程序启动失败，未受理此次操作") from None
    return {"accepted": True, "action": "test", "number": number,
            "head": head, "base": base, "candidate": merge,
            "requested_at": datetime.now(timezone.utc).isoformat(),
            "lock_handoff": handoff,
            "message": ("已向本机测试程序发起指定 PR 的执行请求，请刷新确认实际 Gitea Actions 回执"
                        if handoff else
                        "已调用旧版 MacCI Runner（兼容模式，可能被并行测试抢锁），"
                        "请升级本机 Runner 并核对实际测试回执")}


def manual_request_started(path, reader_uid, request):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != reader_uid
                    or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > 2048):
                return False
            marker = json.loads(stream.read(2049))
    except (OSError, ValueError):
        return False
    return (isinstance(marker, dict) and marker.get("schema") == 2
            and marker.get("request_id") == request["request_id"]
            and marker.get("created_at") == request.get("created_at")
            and marker.get("state") == "started"
            and isinstance(marker.get("candidate"), list)
            and marker["candidate"][:2] == [request["head"], request["base"]])


def queue_preview_test(number, head, base, target):
    """Queue exact refs for MacCI to revalidate with its own private credential."""
    if (type(number) is not int or not 1 <= number <= 1000000
            or not all(isinstance(ref, str) and SHA.fullmatch(ref) for ref in (head, base))):
        raise ManualActionError("PR 参数无效，请刷新页面")
    checkout = Path(__file__).resolve().parents[1]
    if checkout != Path(target["checkout"]):
        raise ManualActionError("Preview Web checkout does not match the administrator-pinned target")
    try:
        evidence = preview_macci_target.checked_evidence_dir(target)
        results = preview_macci_target.checked_result_dir(target)
        queue = evidence / "manual-requests"
        info = queue.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != target["service_uid"]
                or info.st_mode & 0o022):
            raise ValueError("unsafe manual request queue")
        lock_path = queue / ".writer.lock"
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW |
                          os.O_NONBLOCK, 0o600)
        with os.fdopen(lock_fd, "a+b") as lock_stream:
            lock_info = os.fstat(lock_stream.fileno())
            if (not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != target["service_uid"]
                    or lock_info.st_mode & 0o022):
                raise ValueError("unsafe manual request lock")
            fcntl.flock(lock_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            now = int(time.time())
            request_files = []
            for path in queue.iterdir():
                if not re.fullmatch(r"[0-9a-f]{32}\.json", path.name):
                    continue
                info = path.lstat()
                if (stat.S_ISREG(info.st_mode) and info.st_uid == target["service_uid"]
                        and info.st_nlink == 1 and info.st_mtime < now - 1800):
                    path.unlink()
                else:
                    request_files.append(path)
            started = False
            for existing in request_files:
                if not re.fullmatch(r"[0-9a-f]{32}\.json", existing.name):
                    continue
                existing_info = existing.lstat()
                if (not stat.S_ISREG(existing_info.st_mode)
                        or existing_info.st_uid != target["service_uid"]
                        or existing_info.st_nlink != 1 or existing_info.st_mode & 0o022
                        or existing_info.st_size > 2048):
                    continue
                read_fd = os.open(existing, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(read_fd, "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if (opened.st_dev, opened.st_ino) != (existing_info.st_dev, existing_info.st_ino):
                        continue
                    old = json.loads(stream.read(2049))
                if (isinstance(old, dict) and old.get("schema") == 1
                        and old.get("request_id") == existing.stem
                        and old.get("repository") == REPO
                        and old.get("environment") == "preview"
                        and old.get("host_id") == target["host_id"]
                        and old.get("pr") == number and old.get("head") == head
                        and old.get("base") == base and type(old.get("expires_at")) is int
                        and old["expires_at"] > now):
                    result_path = results / (old["request_id"] + ".json")
                    if os.path.lexists(result_path):
                        started = manual_request_started(result_path, target["reader_uid"], old)
                        if not started:
                            continue
                    request_id = old["request_id"]
                    break
            else:
                if len(request_files) >= 100:
                    raise ValueError("manual request queue is full")
                request_id = uuid.uuid4().hex
                payload = {
                    "schema": 1, "request_id": request_id,
                    "repository": REPO, "environment": "preview",
                    "host_id": target["host_id"], "pr": number,
                    "head": head, "base": base,
                    "created_at": now, "expires_at": now + 900,
                }
                request_path = queue / (request_id + ".json")
                fd = os.open(request_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                             os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii"))
                    stream.flush()
                    os.fsync(stream.fileno())
    except (OSError, ValueError, TypeError, KeyError):
        raise ManualActionError("Preview 手动测试请求通道不可用，未提交测试") from None
    return {
        "accepted": True, "action": "manual-test-queued",
        "request_id": request_id, "head": head, "base": base,
        "lock_handoff": None, "queue_state": "started" if started else "queued",
        "message": ("MacCI 已开始处理该候选；中断时会自动重试一次。请刷新查看正式回执。"
                    if started else "请求已排队。MacCI 将重新核对精确候选并执行；请求有效期为 15 分钟。"
                    "请刷新查看正式回执。"),
    }


def latest_status(head):
    statuses = api("/commits/" + head + "/statuses?per_page=100")
    return next((s for s in statuses if s.get("context") == CONTEXT), None)


def published_preview_equivalent(read, preview, main):
    """Recognize an exact, officially merged preview-to-main release.

    Equal trees alone are not publication evidence. Only an actual GitHub
    release merge with the preview as a parent and matching PR is accepted.
    A missing or inconsistent receipt leaves the candidate frozen.
    """
    if not all(isinstance(x, str) and SHA.fullmatch(x) for x in (preview, main)):
        return False
    if preview == main:
        return True
    published = read("/git/commits/" + main)
    candidate = read("/git/commits/" + preview)
    if not isinstance(published, dict) or not isinstance(candidate, dict):
        return False
    if published.get("sha") != main or candidate.get("sha") != preview:
        return False
    tree = (candidate.get("tree") or {}).get("sha")
    parents = published.get("parents")
    if (not isinstance(tree, str) or not SHA.fullmatch(tree)
            or (published.get("tree") or {}).get("sha") != tree
            or not isinstance(parents, list) or len(parents) != 2
            or not all(isinstance(p, dict) for p in parents)
            or parents[1].get("sha") != preview):
        return False
    message = published.get("message")
    match = re.match(r"Merge pull request #([1-9][0-9]{0,8}) from layho/preview(?:\\n|$)",
                     message) if isinstance(message, str) else None
    if not match:
        return False
    release = read("/pulls/" + match.group(1))
    if not isinstance(release, dict):
        return False
    source, target = release.get("head") or {}, release.get("base") or {}
    return (release.get("merged") is True and release.get("state") == "closed"
            and release.get("merge_commit_sha") == main
            and source.get("sha") == preview and source.get("ref") == "preview"
            and target.get("ref") == "main"
            and (source.get("repo") or {}).get("full_name") == REPO
            and (target.get("repo") or {}).get("full_name") == REPO)


def signal_preview_merge():
    """Wake the existing coordinator without giving Web control of its GUI job."""
    try:
        target = preview_macci_target.read_target(role="service")
        if Path(__file__).resolve().parents[1] != Path(target["checkout"]):
            raise ValueError("unexpected Preview checkout")
        evidence = preview_macci_target.checked_evidence_dir(target)
        # The administrator provisions this file and the coordinator's
        # WatchPaths wiring. A wake carries no candidate or release authority.
        fd = os.open(evidence / "merge-request", os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != target["service_uid"]
                    or info.st_nlink != 1 or info.st_mode & 0o022):
                raise ValueError("unsafe Preview merge wake file")
            os.pwrite(fd, b"1", 0)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        raise ManualActionError("Preview 合并请求通道尚未配置或不可用") from None


def request_merge(number, head, base):
    if release_acceptance.forge_provider() == "gitea":
        raise ManualActionError("Gitea 模式由 Actions 精确候选和协调器推进 Preview，不使用旧 MacCI 合并判断")
    pr, merge = current_pr(number, head, base)
    if pr.get("draft"):
        raise ManualActionError("PR 尚未解除草稿，请先完成审查并解除 Draft")
    if pr.get("mergeable_state") not in {"clean", "unstable"}:
        raise ManualActionError("GitHub 合并状态为 " + ("unstable（存在未完成或未通过的状态检查）" if pr.get("mergeable_state") == "unstable" else "非 clean") + "；安全合并门禁尚未满足，请核对状态检查")
    status = latest_status(head)
    if (not isinstance(status, dict) or status.get("state") != "success"
            or status.get("description") != f"base={base} merge={merge} passed"):
        raise ManualActionError("最新版本的 MacCI 尚未通过，不能合并")
    # The independent host worker always rechecks exact candidate, MacCI,
    # OWNER review and expected main/preview before any non-force push.
    scope = action_scope()
    if scope == (REPO, "preview"):
        main = api("/branches/main")["commit"]["sha"]
        if not published_preview_equivalent(api, base, main):
            raise ManualActionError("当前候选版本尚未完成正式验收，合并已冻结")
        if (api("/branches/main")["commit"]["sha"] != main
                or api("/branches/preview")["commit"]["sha"] != base):
            raise ManualActionError("代码或目标版本已变化，请刷新后重试")
        label = MERGE_LABEL
    else:
        label = APP_MERGE_LABEL
    message = "已唤醒实例专属安全合并程序，仍须核验 OWNER 审查和实际合并回执"
    if scope == (REPO, "preview") and pwd.getpwuid(os.getuid()).pw_name == "_basepreview":
        signal_preview_merge()
        message = "已提交 Preview 合并检查请求，请核对实际协调器和合并回执"
    else:
        try:
            subprocess.run(["/bin/launchctl", "kickstart",
                            f"gui/{os.getuid()}/{label}"],
                           check=True, timeout=6, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            raise ManualActionError("合并服务未启动或无法唤醒，请检查 MacCI 服务状态") from None
    return {"accepted": True, "action": "merge-check", "number": number,
            "head": head, "base": base,
            "requested_at": datetime.now(timezone.utc).isoformat(),
            "message": message}
