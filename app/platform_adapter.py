"""PlatformAdapter: unified, validated external-command contract (Quality Guard QG01).

Purpose
-------
Concentrate external commands that differ between BSD/Darwin and GNU/Linux so
that installation, upgrade, recovery, acceptance and HostOps paths share one
failure classification and one output contract. The adapter never invokes a
shell, never accepts caller-controlled format strings for ``ps``, and rejects
GNU-only syntax that macOS BSD ``ps`` does not implement.

Reproduced incident (real Mac mini, Darwin 24.6.0, Apple M4, 2026-12-05):

    ps axww -o 'user:32=,command='   -> exit 1, stderr "ps: user:32: keyword not found"

The GNU field-width modifier ``user:32`` is not a BSD keyword. The portable
form ``ps axww -o 'user=,command='`` exits 0 on both platforms and is the only
form this module emits.

Gradual convergence: existing call sites are inventoried in
docs/v080/01-w01-platform-commands.md and enforced by
tests/test_platform_registry.py; they are migrated to this adapter by their
owning work packages. This module does not rewrite app-init or maintenance
entry points by itself.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from typing import Iterable, Optional, Sequence

MIN_PATH = "/usr/bin:/bin"
MIN_ENV = {"PATH": MIN_PATH, "LC_ALL": "C", "LANG": "C"}
CLASSIFICATIONS = ("os_error", "permission", "timeout", "nonzero", "parse", "output_drift")
PS_FIELD = re.compile(r"[a-z][a-z0-9_]*=?")
PERMISSION_MARKERS = (b"permission denied", b"operation not permitted", b"eacces")


class CommandFailure(RuntimeError):
    """A classified external-command failure; never a raw OSError passthrough."""

    def __init__(self, classification, message, *, returncode=None, stderr=""):
        if classification not in CLASSIFICATIONS:
            raise ValueError("unknown failure classification: " + str(classification))
        super().__init__(message)
        self.classification = classification
        self.returncode = returncode
        self.stderr = stderr if isinstance(stderr, str) else str(stderr)


def platform_name() -> str:
    """Return the executing platform family: darwin or linux."""
    return "darwin" if sys.platform == "darwin" else "linux"


def validate_ps_fields(fields: Sequence[str]) -> list[str]:
    """Only BSD-compatible ps keywords; GNU width modifiers (user:32=) are rejected."""
    cleaned = []
    for raw in fields:
        if not isinstance(raw, str) or not PS_FIELD.fullmatch(raw):
            raise CommandFailure(
                "parse", "unsupported ps field specifier: " + repr(raw),
                stderr="GNU ps field widths (e.g. 'user:32=') are not portable; use 'user='")
        cleaned.append(raw)
    if not cleaned:
        raise CommandFailure("parse", "ps fields must not be empty")
    return cleaned


def run(argv: Sequence[str], *, timeout: float = 15, cwd: Optional[str] = None,
        env: Optional[dict] = None, text: bool = True, check: bool = True,
        stdin=subprocess.DEVNULL):
    """Execute a fixed argv list and classify every failure uniformly.

    Never passes shell=True; callers cannot smuggle pipes or quoting into the
    command. On nonzero exits the raised CommandFailure carries the exit code
    and a bounded stderr tail for diagnostics without leaking full output.
    """
    try:
        completed = subprocess.run(
            [str(item) for item in argv], cwd=cwd, env=env, text=text,
            capture_output=True, timeout=timeout, stdin=stdin, check=False)
    except subprocess.TimeoutExpired as error:
        raise CommandFailure("timeout", f"{argv[0]} timed out after {timeout}s",
                             stderr=error.stderr or "") from None
    except PermissionError as error:
        raise CommandFailure("permission", f"cannot execute {argv[0]}: {error}") from None
    except OSError as error:
        raise CommandFailure("os_error", f"cannot execute {argv[0]}: {error}") from None
    if completed.returncode and check:
        lowered = (completed.stderr or "").encode("utf-8", "replace").lower()
        classification = "permission" if any(marker in lowered for marker in PERMISSION_MARKERS) else "nonzero"
        tail = (completed.stderr or "")[-400:]
        raise CommandFailure(classification, f"{argv[0]} exited {completed.returncode}",
                             returncode=completed.returncode, stderr=tail)
    return completed


def ps_snapshot(*, pid: Optional[int] = None, fields: Sequence[str] = ("user", "pid", "command"),
                all_processes: bool = True, timeout: float = 10):
    """Portable ps snapshot; GNU width specifiers raise CommandFailure('parse').

    Returns a list of rows; ``uid`` is parsed to int or None, every other value
    stays text. Uses only BSD-compatible options shared by Darwin ps and Linux
    procps: ``-axww -o ...`` plus optional ``-p <pid>``.
    """
    validated = validate_ps_fields(fields)
    argv = ["/bin/ps"]
    if pid is not None:
        if not isinstance(pid, int) or not 0 < pid < 2**32:
            raise CommandFailure("parse", f"invalid pid {pid!r}")
        argv += ["-p", str(pid)]
    if all_processes and pid is None:
        argv += ["axww"]
    # The trailing '=' suppresses the header line on BSD and GNU ps alike;
    # callers always request keywords without format syntax.
    argv += ["-o", ",".join(name if name.endswith("=") else name + "=" for name in validated)]
    completed = run(argv, timeout=timeout, env=MIN_ENV, check=False)
    if completed.returncode:
        classification = "permission" if any(
            marker in (completed.stderr or "").lower() for marker in ("permission denied", "operation not permitted")) \
            else "nonzero"
        raise CommandFailure(classification, f"ps exited {completed.returncode}",
                             returncode=completed.returncode, stderr=(completed.stderr or "")[-400:])
    lines = [line.rstrip("\n") for line in (completed.stdout or "").splitlines() if line.strip()]
    if not lines:
        return []
    rows = []
    try:
        for line in lines:
            parts = line.split(None, len(fields) - 1)
            if len(parts) != len(fields):
                raise CommandFailure("output_drift", f"unexpected ps column count in {line[:120]!r}")
            row = {}
            for name, value in zip(fields, parts):
                key = name.rstrip("=")
                if key == "uid":
                    row[key] = int(value) if value.isdigit() else None
                else:
                    row[key] = value
            rows.append(row)
    except (ValueError, CommandFailure):
        raise CommandFailure("parse", "ps output did not match the requested fields",
                             stderr=(completed.stdout or "")[-200:]) from None
    return rows


def process_identity(pid: int, *, timeout: float = 10):
    """uid and started timestamp for one pid, in the preview_observer shape.

    The ``lstart`` column keeps the full date; ``uid`` is numeric. On Darwin
    this is the BSD-safe replacement for the GNU 'user:32=' incident.
    """
    rows = ps_snapshot(pid=pid, fields=("uid", "lstart"), all_processes=False, timeout=timeout)
    if len(rows) != 1 or rows[0].get("uid") is None:
        raise CommandFailure("output_drift", f"ps returned no identity row for pid {pid}")
    return rows[0]["uid"], rows[0]["lstart"]


def minimal_env(**extra) -> dict:
    env = dict(MIN_ENV)
    env.update({key: str(value) for key, value in extra.items() if value is not None})
    return env


__all__ = ["CLASSIFICATIONS", "CommandFailure", "MIN_ENV", "MIN_PATH", "minimal_env",
           "platform_name", "process_identity", "ps_snapshot", "run", "validate_ps_fields"]
