"""Non-interactive Codex execution in a provisioned task worktree."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from selectors import DefaultSelector, EVENT_READ
import signal
import subprocess
from tempfile import TemporaryFile
import time
from urllib.parse import urlsplit
from uuid import UUID

MAX_EVENT = 1024 * 1024
MAX_PROMPT = 32_768
ENV_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
EFFORT = {"none", "minimal", "low", "medium", "high", "xhigh"}


def provider_path(home):
    """Put this provider's read-only git wrapper ahead of the system git."""
    try:
        bindir = Path(home) / "bin"
        wrapper = bindir / "git"
        if bindir.is_symlink() or wrapper.is_symlink() or not wrapper.is_file() or bindir.resolve() != bindir:
            return ENV_PATH
    except OSError:
        return ENV_PATH
    return str(bindir) + os.pathsep + ENV_PATH


class TurnError(RuntimeError):
    def __init__(self, reason, session=None, *, category=None):
        super().__init__(reason)
        self.session = session
        self.category = category


@dataclass(frozen=True)
class Turn:
    session: str
    reply: str | None
    usage: dict | None


def session_id(value):
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise TurnError("invalid Codex session ID") from None


def command(binary, prompt_from_stdin, *, model, effort, session):
    args = [str(binary), "-a", "never", "-s", "workspace-write", "-c",
            "sandbox_workspace_write.network_access=false", "-c",
            'shell_environment_policy.include_only=["PATH","HOME","LANG","GIT_TERMINAL_PROMPT","DEEPSEEK_API_KEY"]',
            "exec", "--json"]
    if model is not None:
        if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", model):
            raise TurnError("invalid Codex model")
        args.extend(("--model", model))
    if effort is not None:
        if effort not in EFFORT:
            raise TurnError("invalid Codex reasoning effort")
        args.extend(("-c", "model_reasoning_effort=" + json.dumps(effort)))
    if session:
        args.extend(("resume", session_id(session)))
    args.append(prompt_from_stdin)
    return args


def events(process, deadline, cancelled):
    """Yield complete JSONL events without unbounded waits or buffers."""
    buffer = bytearray()
    fd = process.stdout.fileno()
    with DefaultSelector() as selector:
        selector.register(fd, EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if cancelled is not None and cancelled.is_set():
                raise TurnError("Codex execution lease was lost")
            if remaining <= 0:
                raise TimeoutError("Codex turn timed out")
            if not selector.select(min(remaining, 1)):
                continue
            chunk = os.read(fd, 8192)
            if not chunk:
                if buffer:
                    raise TurnError("unterminated Codex event")
                return
            buffer.extend(chunk)
            while (end := buffer.find(b"\n")) >= 0:
                if end > MAX_EVENT:
                    raise TurnError("Codex event exceeds size limit")
                line = bytes(buffer[:end])
                del buffer[:end + 1]
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    raise TurnError("invalid Codex JSON event") from None
                if not isinstance(event, dict):
                    raise TurnError("invalid Codex event shape")
                yield event
            if len(buffer) > MAX_EVENT:
                raise TurnError("Codex event exceeds size limit")


def stop_group(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    # The leader may have exited while a command in the same group survived.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=3)


def is_provider_quota(event):
    codes = {"usage_limit_exceeded", "usage_limit_reached", "rate_limit_exceeded",
             "insufficient_quota", "quota_exceeded"}
    error = event.get("error")
    if isinstance(error, dict):
        fields = error
    else:
        fields = event
    if any(isinstance(fields.get(key), str) and fields[key] in codes
           for key in ("code", "codex_error_info")):
        return True
    message = fields.get("message")
    if not isinstance(message, str):
        message = error if isinstance(error, str) else ""
    normalized = message.lower().replace("’", "'").replace("‘", "'").strip()
    return (normalized.startswith(("you've hit your usage limit", "usage limit reached"))
            or "insufficient_quota" in normalized
            or "insufficient balance" in normalized
            or "insufficient_balance" in normalized
            or "payment required" in normalized
            or fields.get("status") == 429)


def invoke(binary, worktree, home, codex_home, prompt, *, model=None, effort=None,
           session=None, timeout=1200, provider_proxy=None, cancelled=None, on_session=lambda _session: None, guard_fd=None):
    """Return provider evidence. Callers must independently run local tests."""
    binary, worktree, home, codex_home = map(Path, (binary, worktree, home, codex_home))
    if (not binary.is_absolute() or not binary.is_file()
            or not all(path.is_absolute() and path.is_dir() for path in (worktree, home, codex_home))
            or not (worktree / ".git").exists()):
        raise TurnError("Codex binary, task worktree and provisioned home are required")
    prompt = prompt.encode("utf-8")
    if not prompt or len(prompt) > MAX_PROMPT:
        raise TurnError("Codex prompt exceeds the allowed bounds")
    args = command(binary, "-", model=model, effort=effort, session=session)
    env = {"PATH": provider_path(home), "HOME": str(home), "CODEX_HOME": str(codex_home), "LANG": "en_US.UTF-8",
           "GIT_TERMINAL_PROMPT": "0"}
    # Env-key providers (DeepSeek through the Codex Responses provider) need the
    # key in the child environment; it is already root-provisioned in the
    # executor's own environment and never stored in the task worktree.
    provider_key = os.environ.get("DEEPSEEK_API_KEY")
    if provider_key:
        env["DEEPSEEK_API_KEY"] = provider_key
    if provider_proxy is not None:
        try:
            proxy = urlsplit(provider_proxy)
            valid_proxy = (proxy.scheme in {"http", "https", "socks5", "socks5h"}
                           and proxy.hostname and proxy.port and proxy.username is None
                           and proxy.password is None and proxy.path in ("", "/")
                           and not proxy.query and not proxy.fragment)
        except (ValueError, AttributeError, TypeError):
            valid_proxy = False
        if not valid_proxy:
            raise TurnError("invalid configured Codex provider proxy")
        for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            env[name] = provider_proxy
    current_session = session_id(session) if session else None
    reply = usage = None
    done = False
    quota = False
    with TemporaryFile(dir=home) as stdin:
        stdin.write(prompt)
        stdin.seek(0)
        with subprocess.Popen(args, cwd=worktree, env=env, stdin=stdin,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              start_new_session=True, pass_fds=(guard_fd,) if guard_fd is not None else ()) as process:
            deadline = time.monotonic() + timeout
            try:
                for event in events(process, deadline, cancelled):
                    kind = event.get("type")
                    if kind == "thread.started":
                        observed = session_id(event.get("thread_id"))
                        if current_session and current_session != observed:
                            raise TurnError("Codex opened a different session")
                        current_session = observed
                        on_session(observed)
                    elif kind == "item.completed":
                        item = event.get("item", {})
                        if isinstance(item, dict) and item.get("type") == "agent_message":
                            if isinstance(item.get("text"), str):
                                reply = item["text"][:MAX_PROMPT]
                    elif kind == "turn.completed":
                        done = True
                        usage = event.get("usage") if isinstance(event.get("usage"), dict) else None
                    elif kind in ("turn.failed", "error"):
                        quota = quota or is_provider_quota(event)
                        if kind == "turn.failed":
                            raise TurnError(
                                "Codex provider quota exhausted" if quota else "Codex reported a failed turn",
                                category="provider_quota" if quota else "executor_interrupted",
                            )
                status = process.wait(timeout=max(0, deadline - time.monotonic()))
                if status != 0 or not done or not current_session:
                    raise TurnError(
                        "Codex provider quota exhausted" if quota else f"Codex exited without a completed turn (exit {status})",
                        category="provider_quota" if quota else "executor_interrupted",
                    )
            except (TimeoutError, subprocess.TimeoutExpired) as error:
                stop_group(process)
                raise TurnError("Codex turn timed out", current_session, category="executor_interrupted") from error
            except TurnError as error:
                stop_group(process)
                raise TurnError(str(error), current_session, category=error.category) from error
            except BaseException:
                stop_group(process)
                raise
    return Turn(current_session, reply, usage)
