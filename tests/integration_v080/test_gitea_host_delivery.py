"""Opt-in integration with the dedicated Gitea contract test repository on macOS."""

import base64
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys

import pytest

from app.forge_provider import Binding, Credential, ForgeProvider


@pytest.mark.skipif(os.getenv("V080_GITEA_REAL_TEST") != "1", reason="requires authorized Gitea test repository")
def test_real_gitea_issue_to_verified_git_delivery(tmp_path):
    credential_path = Path.home() / ".config/v080-gitea/token"
    fd = os.open(credential_path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        assert stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
        token = stream.read(1024).strip()
    repository = "layho/v080-gitea-contract-test"
    origin = "http://127.0.0.1:3000"
    binding = Binding("layho-local", "gitea", repository, "preview", "gitea-contract",
                      "https://git.layho.com", loopback_origin=origin)
    provider = ForgeProvider(binding, Credential(binding, token))
    assert provider.repository().identity == ("layho-local", repository)

    run = "c4-" + secrets.token_hex(5)
    main, preview, topic = (run + "-" + phase for phase in ("main", "preview", "topic"))
    work = tmp_path / "work"
    work.mkdir()
    remote = f"{origin}/{repository}.git"
    # Authenticated Git is restricted to the loopback fixture and never receives
    # ambient proxy, remote helpers, or an account's global Git configuration.
    encoded = base64.b64encode(("layho:" + token).encode()).decode()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
           "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "http.extraHeader",
           "GIT_CONFIG_VALUE_0": "Authorization: Basic " + encoded,
           "GIT_CONFIG_KEY_1": "http.followRedirects", "GIT_CONFIG_VALUE_1": "false"}

    def git(*args):
        completed = subprocess.run(["/usr/bin/git", "-C", str(work), *args], env=env, capture_output=True,
                                   text=True, timeout=20)
        assert completed.returncode == 0, f"fixture git {args[0]} failed ({completed.returncode})"
        return completed.stdout.strip()

    def push(sha, branch):
        assert branch in {main, preview, topic}
        git("push", remote, f"{sha}:refs/heads/{branch}")

    git("init", "-b", main)
    git("config", "user.name", "C4 isolated fixture")
    git("config", "user.email", "fixture@example.invalid")
    (work / "test_candidate.py").write_text("def test_selected_artifact():\n    assert 'previous' != 'candidate'\n")
    git("add", ".")
    git("commit", "-m", "isolated baseline")
    base = git("rev-parse", "HEAD")
    push(base, main)
    push(base, preview)
    issue = provider.create_issue_once(run + " issue", "Gitea C4 dedicated integration fixture")
    number = issue.identity[-1]
    assert provider.comment_once(number, "The isolated task was created.") > 0

    git("switch", "-c", topic)
    (work / "artifact.txt").write_text(run + "\n")
    (work / "test_candidate.py").write_text(
        "from pathlib import Path\n\ndef test_selected_artifact():\n"
        f"    assert Path('artifact.txt').read_text().strip() == {run!r}\n"
    )
    git("add", ".")
    git("commit", "-m", f"Implement fixture issue {number}")
    head = git("rev-parse", "HEAD")
    push(head, topic)
    pr = provider.create_pull_once(head=topic, base=preview, title=run + " pull", body=f"Issue #{number}")

    # Obtain exact verified parents from the two live refs. This test builds
    # its own test merge for the isolated branches, not a production MacCI receipt.
    git("fetch", "--no-tags", remote, f"refs/heads/{preview}:refs/c4/base", f"refs/heads/{topic}:refs/c4/head")
    assert git("rev-parse", "refs/c4/base", "refs/c4/head").splitlines() == [base, head]
    git("switch", "-c", "tested", "refs/c4/base")
    git("merge", "--no-ff", "-m", "isolated candidate", "refs/c4/head")
    merge = git("rev-parse", "HEAD")
    tree = git("rev-parse", "HEAD^{tree}")
    assert git("show", "-s", "--format=%P", merge).split() == [base, head]
    archive = tmp_path / "archive"
    archive.mkdir()
    tarball = tmp_path / "candidate.tar"
    git("archive", "--output", str(tarball), merge)
    subprocess.run(["/usr/bin/tar", "-xf", str(tarball), "-C", str(archive)], check=True, timeout=10)
    subprocess.run([sys.executable, "-m", "pytest", "-q", "test_candidate.py"], cwd=archive, env=env,
                   check=True, timeout=15)
    context = "c4-isolation/local-pytest-v1"
    fact = f"base={base} merge={merge} passed"
    provider.set_status_once(head, context, "success", fact)
    observed = provider.commit_statuses(head)
    assert any((row.context, row.state, row.description, row.author) == (context, "success", fact, "layho")
               for row in observed)
    assert git("ls-remote", remote, f"refs/heads/{preview}").split()[0] == base
    push(merge, preview)
    assert git("ls-remote", remote, f"refs/heads/{preview}").split()[0] == merge
    assert provider.comment_once(number, f"Isolated fixture acceptance for {merge} tree {tree}") > 0
    assert git("ls-remote", remote, f"refs/heads/{main}").split()[0] == base
    push(merge, main)
    assert {line.split()[0] for line in git("ls-remote", remote, f"refs/heads/{main}",
                                          f"refs/heads/{preview}").splitlines()} == {merge}
    print(f"Gitea isolated fixture {run} issue #{number} PR #{pr}; head={head} base={base} merge={merge} tree={tree}")
