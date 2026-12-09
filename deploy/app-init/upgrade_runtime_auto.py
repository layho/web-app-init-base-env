"""Opt-in, fail-closed runtime updater for the Mac mini foundation scheduler.

Only an explicitly enabled, private scheduler installation may run this.
A missing receipt does not clone or run the installer.
"""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

import upgrade_pr as upgrade
import upgrade_scheduler as scheduler

OFFICIAL = upgrade.SOURCE_URL
_UPGRADE_BASE = upgrade.forge_settings()[1]
API = _UPGRADE_BASE + "/repos/layho/web-app-init-base-env/issues"
OPT_IN = scheduler.ROOT / "runtime-auto-update.enabled"
INSTALLED = scheduler.ROOT / "runtime-installed-sha"
PANEL = "layho/macmini-office-app-panel"
_CHECK_REPO = "layho/xz-ti-hunter" if upgrade.is_gitea() else PANEL
SHA = re.compile(r"[0-9a-f]{40}\Z")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def private_value(path):
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 256):
            raise ValueError("Unsafe runtime update control file")
        return path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None


def _acceptance_issue(issue, sha, *, gitea):
    """Owner acceptance. Gitea has no closed_by field; the author must still be layho."""
    if not isinstance(issue, dict):
        return False
    if (issue.get("title") != f"[BASE-ACCEPTANCE {sha}]"
            or issue.get("state") != "closed"
            or (issue.get("user") or {}).get("login") != "layho"
            or issue.get("pull_request")):
        return False
    if not gitea and (issue.get("closed_by") or {}).get("login") != "layho":
        return False
    body = issue.get("body") or ""
    if not isinstance(body, str) or not body.startswith("[BASE_ACCEPTANCE] "):
        return False
    try:
        data = json.loads(body[len("[BASE_ACCEPTANCE] "):])
    except ValueError:
        return False
    return (isinstance(data, dict) and data.get("schema") == 1
            and data.get("candidate_sha") == sha
            and data.get("tested_merge") == sha
            and SHA.fullmatch(data.get("expected_main_sha") or "")
            and SHA.fullmatch(data.get("test_head") or "")
            and SHA.fullmatch(data.get("tree") or ""))


def candidate_accepted(sha):
    """The release was accepted, not merely pushed to the official branch."""
    if not SHA.fullmatch(sha):
        return False
    token = upgrade.read_token()
    if upgrade.is_gitea():
        def fetch(page):
            req = Request(
                API + f"?state=closed&limit=50&page={page}",
                headers={"Authorization": "token " + token, "Accept": "application/json",
                         "User-Agent": "foundation-runtime-updater"},
            )
            opener = build_opener(ProxyHandler({}), NoRedirect())
            with upgrade.github_open(req, lambda outbound: opener.open(outbound, timeout=20)) as response:
                header = response.headers.get("X-Total-Count")
                total = int(header) if isinstance(header, str) and header.isdigit() else None
                rows = json.load(response)
            return rows, total

        rows = upgrade.complete_pages(fetch, limit=50, max_pages=8)
        if rows is None:
            raise ValueError("Invalid acceptance issue listing")
        return any(_acceptance_issue(issue, sha, gitea=True) for issue in rows)
    for page in range(1, 11):
        req = Request(
            API + f"?state=closed&per_page=100&page={page}",
            headers={"Authorization": "Bearer " + token,
                     "Accept": "application/vnd.github+json",
                     "User-Agent": "foundation-runtime-updater"},
        )
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with upgrade.github_open(req, lambda outbound: opener.open(outbound, timeout=20)) as response:
            rows = json.load(response)
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError("Invalid acceptance issue listing")
        if any(_acceptance_issue(issue, sha, gitea=False) for issue in rows):
            return True
        if len(rows) < 100:
            return False
    raise ValueError("Invalid acceptance issue listing")


def _install(remote, ref):
    """Clone one exact ref and hand it to the reviewed installer. No other ref."""
    with TemporaryDirectory(prefix="foundation-runtime-") as folder:
        root = Path(folder) / "source"
        subprocess.run(["git", *upgrade.git_network_config(), "clone", "--quiet", "--single-branch",
                        "--branch", ref, OFFICIAL, str(root)],
                       env=upgrade.git_network_env(), check=True, timeout=120)
        observed = upgrade.line(root, "rev-parse", "HEAD")
        if observed != remote or upgrade.line(root, "status", "--porcelain", "--untracked-files=normal"):
            raise ValueError("Foundation main advanced during runtime check")
        if upgrade.remote_ref(OFFICIAL, "refs/heads/" + ref) != remote:
            raise ValueError("Foundation changed; retry next tick")
        installer = root / "deploy/app-init/install-upgrade-scheduler.py"
        if not installer.is_file() or installer.is_symlink():
            raise ValueError("Reviewed installer unavailable")
        command = [sys.executable, "-B", str(installer),
                   "--sha", remote, "--check-repo", _CHECK_REPO,
                   "--apply", "--upgrade"]
        if ref != "main":
            command.extend(["--source-ref", ref])
        subprocess.run(command, check=True, timeout=300, env={
                           **os.environ, "GIT_TERMINAL_PROMPT": "0",
                           "GH_PROMPT_DISABLED": "1",
                           "GIT_SSH_COMMAND": "ssh -o BatchMode=yes",
                       })
    return "upgraded" if ref == "main" else "preview_upgraded"


def _is_ancestor(ancestor, descendant):
    """True when merge-base proves ancestor is contained in descendant.

    A fetch that does not complete raises, so the caller retries. A finished
    merge-base that exits non-zero is a proved non-ancestor. This is the same
    check the preview installer uses before it replaces the host runtime.
    """
    if (not isinstance(ancestor, str) or not isinstance(descendant, str)
            or not SHA.fullmatch(ancestor) or not SHA.fullmatch(descendant)):
        return False
    if ancestor == descendant:
        return True
    with TemporaryDirectory(prefix="foundation-runtime-ancestor-") as folder:
        root = Path(folder)
        try:
            upgrade.git(root, "init", "--bare", "--quiet")
            upgrade.git(root, "fetch", "--quiet", OFFICIAL, descendant)
        except (OSError, subprocess.SubprocessError, ValueError):
            raise ValueError("Runtime ancestry unavailable") from None
        try:
            upgrade.line(root, "merge-base", "--is-ancestor", ancestor, descendant)
        except subprocess.CalledProcessError:
            return False
    return True


def _newer_tested_preview(current, remote):
    """Authorized preview strictly ahead of both the installed runtime and main."""
    preview = upgrade.remote_ref(OFFICIAL, "refs/heads/preview")
    if (not isinstance(preview, str) or not SHA.fullmatch(preview)
            or preview == remote or preview == current):
        return None
    if not upgrade.preview_tip_authorized(preview):
        return None
    if not _is_ancestor(remote, preview):
        return None
    if current is not None and current != remote and not _is_ancestor(current, preview):
        return None
    return preview


def run_once():
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    os.environ["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    os.environ["GH_PROMPT_DISABLED"] = "1"
    scheduler.private_root()
    if private_value(OPT_IN) != "enabled":
        return "disabled"
    current = private_value(INSTALLED)
    if current is not None and not SHA.fullmatch(current):
        raise ValueError("Invalid installed runtime SHA record")
    remote = upgrade.remote_ref(OFFICIAL, "refs/heads/main")
    if not remote or not SHA.fullmatch(remote):
        raise ValueError("No exact official main SHA")
    # Matching main must not hide a newer tested preview. That is how the
    # host scheduler follows foundation code before the next main publication.
    if current == remote:
        preview = _newer_tested_preview(current, remote)
        if preview is not None:
            return _install(preview, "preview")
        return "current"
    # The installed preview already contains this accepted main. Installing
    # main again would replace that preview on the next tick.
    accepted = candidate_accepted(remote)
    if accepted and not _is_ancestor(remote, current):
        return _install(remote, "main")
    preview = _newer_tested_preview(current, remote)
    if preview is None:
        return "current" if accepted else "unaccepted"
    return _install(preview, "preview")


def main():
    if sys.platform != "darwin":
        return 1
    try:
        state = run_once()
        if state == "upgraded":
            print("Official accepted foundation scheduler runtime upgraded")
        elif state == "preview_upgraded":
            print("Tested preview foundation scheduler runtime upgraded")
        return 0
    except (OSError, ValueError, subprocess.SubprocessError, TypeError):
        # Host scheduler continues its normal work; the updater will retry
        # without printing token, remote stderr or untrusted raw content.
        print("Runtime update unavailable; no override", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
