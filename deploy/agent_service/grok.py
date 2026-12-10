"""Grok Build headless turns with a dedicated provider home."""

import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile
import time
from urllib.parse import urlsplit
from uuid import uuid4

from .codex import EFFORT, MAX_PROMPT, Turn, TurnError, events, provider_path, session_id, stop_group


def invoke(binary, worktree, home, grok_home, prompt, *, model=None, effort=None,
           session=None, timeout=1200, provider_proxy=None, cancelled=None,
           on_session=lambda _session: None, guard_fd=None):
    binary, worktree, home, grok_home = map(Path, (binary, worktree, home, grok_home))
    if (not binary.is_absolute() or not binary.is_file()
            or not all(path.is_absolute() and path.is_dir() for path in (worktree, home, grok_home))
            or not (worktree / ".git").exists()):
        raise TurnError("Grok binary, task worktree and provisioned home are required")
    if not prompt or len(prompt.encode("utf-8")) > MAX_PROMPT:
        raise TurnError("Grok prompt exceeds the allowed bounds")
    if model is not None and (not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", model)):
        raise TurnError("invalid Grok model")
    if effort is not None and effort not in EFFORT:
        raise TurnError("invalid Grok reasoning effort")

    expected = session_id(session) if session else str(uuid4())
    args = [str(binary), "--output-format", "stream-json", "--no-auto-update",
            "--disable-web-search", "--no-memory", "--no-subagents",
            # `strict` refuses to start when a runtime-socket path (for example
            # /var/run/docker.sock) resolves through another user's locked home.
            # The trusted worker still limits Grok to file tools below.
            "--sandbox", "workspace", "--permission-mode", "acceptEdits",
            # Grok's macOS sandbox does not block child network access. Limit
            # both platforms to file tools and let the trusted worker run tests.
            "--tools", "Read,Grep,Glob,StrReplace,EditNotebook,read_file,grep,list_dir,write,search_replace",
            "--disallowed-tools", "CallMcpTool,FetchMcpResource,ListMcpResources",
            "--allow", "Write(**)", "--allow", "Edit(**)",
            "--deny", "mcp__*", "--deny", "Edit(.git/**)", "--deny", "Write(.git/**)",
            "--resume" if session else "--session-id", expected]
    if model:
        args.extend(("--model", model))
    if effort:
        args.extend(("--effort", effort))
    env = {"PATH": provider_path(home), "HOME": str(home), "GROK_HOME": str(grok_home), "LANG": "en_US.UTF-8",
           "GIT_TERMINAL_PROMPT": "0"}
    if provider_proxy is not None:
        try:
            proxy = urlsplit(provider_proxy)
            valid = (proxy.scheme in {"http", "https", "socks5", "socks5h"} and proxy.hostname and proxy.port
                     and proxy.username is None and proxy.password is None and proxy.path in ("", "/")
                     and not proxy.query and not proxy.fragment)
        except (ValueError, TypeError, AttributeError):
            valid = False
        if not valid:
            raise TurnError("invalid configured Grok provider proxy")
        env.update({key: provider_proxy for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")})

    opened = False
    terminal = None
    # Keep the prompt outside the Git tree even if the executing worker dies.
    with NamedTemporaryFile(prefix="base-agent-grok-") as prompt_file:
        prompt_file.write(prompt.encode("utf-8"))
        prompt_file.flush()
        with subprocess.Popen([*args, "--prompt-file", prompt_file.name], cwd=worktree, env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, start_new_session=True,
                              pass_fds=(guard_fd,) if guard_fd is not None else ()) as process:
            deadline = time.monotonic() + timeout
            try:
                for event in events(process, deadline, cancelled):
                    kind = (event.get("type"), event.get("subtype"))
                    if kind == ("system", "init"):
                        if opened or session_id(event.get("session_id")) != expected:
                            raise TurnError("Grok reported an unexpected session")
                        on_session(expected)
                        opened = True
                    elif kind[0] == "result":
                        if terminal is not None or not opened or session_id(event.get("session_id")) != expected:
                            raise TurnError("Grok reported an unexpected result")
                        terminal = event
                    elif kind[0] == "error" and isinstance(event.get("error"), dict):
                        error = event["error"]
                        if error.get("type") in {"rate_limit_error", "quota_exceeded"} or error.get("status") == 429:
                            raise TurnError("Grok provider quota exhausted", category="provider_quota")
                status = process.wait(timeout=max(0, deadline - time.monotonic()))
                if (status != 0 or terminal is None or terminal.get("subtype") != "success"
                        or terminal.get("is_error") is not False
                        or terminal.get("stop_reason") not in {None, "end_turn", "stop_sequence"}):
                    raise TurnError(f"Grok exited without a completed turn (exit {status})")
            except (TimeoutError, subprocess.TimeoutExpired) as error:
                stop_group(process)
                raise TurnError("Grok turn timed out", expected if opened else session,
                                category="executor_interrupted") from error
            except TurnError as error:
                stop_group(process)
                raise TurnError(str(error), expected if opened else session,
                                category=error.category or "executor_interrupted") from error
            except BaseException:
                stop_group(process)
                raise
    reply, usage = terminal.get("result"), terminal.get("usage")
    return Turn(expected, reply[:MAX_PROMPT] if isinstance(reply, str) else None,
                usage if isinstance(usage, dict) else None)
