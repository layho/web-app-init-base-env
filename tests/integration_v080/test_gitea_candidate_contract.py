"""Exercise the native Gitea candidate inputs and MacCI's existing merge builder."""

import base64
import os
from pathlib import Path
import stat
from subprocess import run

import pytest

from app.forge_provider import Binding, Credential, ForgeError, ForgeProvider
from deploy.macci.merge_refresh import deterministic_merge


@pytest.mark.parametrize("change", ["draft", "foreign_repo", "moved_head", "wrong_base"])
def test_gitea_parent_query_refuses_ineligible_or_moved_candidates(monkeypatch, change):
    repo = "fixture/gitea"
    provider = ForgeProvider(Binding("fixture", "gitea", repo, "preview", "test", "https://git.example.invalid"))
    head = {"ref": "feature", "sha": "a"*40, "repo": {"full_name": repo}}
    base = {"ref": "preview", "sha": "b"*40, "repo": {"full_name": repo}}
    item = {"number": 8, "state": "open", "merged": False, "mergeable": True, "draft": False,
            "base": base, "head": head}
    if change == "draft":
        item["draft"] = True
    if change == "foreign_repo":
        head["repo"] = {"full_name": "other/gitea"}
    if change == "wrong_base":
        base["ref"] = "main"
    requested = []

    def query(path, *, deadline):
        requested.append(path)
        if path == "/pulls/8":
            return item, ""
        ref = path.removeprefix("/branches/")
        object_id = "c"*40 if ref == "preview" else "d"*40
        return {"name": ref, "commit": {"id": object_id}}, ""

    monkeypatch.setattr(provider, "_request", query)
    with pytest.raises(ForgeError) as failure:
        provider.gitea_pull_parents(8, "preview")
    assert failure.value.code == ("candidate_changed" if change == "moved_head" else "candidate_unavailable")
    if change == "moved_head":
        assert requested == ["/pulls/8", "/branches/preview", "/branches/feature"]
    else:
        assert requested == ["/pulls/8"]


@pytest.mark.skipif(os.getenv("V080_GITEA_REAL_TEST") != "1", reason="requires the authorized Gitea fixture")
def test_existing_gitea_pull_yields_same_exact_candidate_in_two_clean_repositories(tmp_path, monkeypatch):
    token_path = Path.home() / ".config/v080-gitea/token"
    fd = os.open(token_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="ascii") as stream:
        info = os.fstat(stream.fileno())
        assert stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077
        token = stream.read(128).strip()
    repo = "layho/v080-gitea-contract-test"
    local = "http://127.0.0.1:3000"
    binding = Binding("layho-local", "gitea", repo, "preview", "gitea-contract", "https://git.layho.com",
                      loopback_origin=local)
    api = ForgeProvider(binding, Credential(binding, token))
    parents = api.gitea_pull_parents(8, "c4-active-import-base")
    assert parents.head == "66bb0282eba0d10b825b48e7aa18fa3604f15949"
    assert parents.base == "b8875f3a9195e0dad4ddb79fa3695ebb5fe336c7"

    git_env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"}
    authorization = "Authorization: Basic " + base64.b64encode(("layho:" + token).encode()).decode()
    remote_env = git_env | {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
                            "GIT_CONFIG_VALUE_0": authorization}
    # Run the existing merge helper in the same clean local Git environment.
    for key in os.environ.keys() - git_env.keys():
        if key.startswith(("GIT_", "LC_")):
            monkeypatch.delenv(key)
    for key, value in git_env.items():
        monkeypatch.setenv(key, value)

    def candidate(folder):
        folder.mkdir()

        def git(*args, transport=False):
            result = run(["/usr/bin/git", "-C", str(folder), "-c", "core.hooksPath=/dev/null", *args],
                         env=remote_env if transport else git_env, capture_output=True, text=True, timeout=30)
            assert result.returncode == 0, f"isolated Git {args[0]} exited {result.returncode}"
            return result.stdout.strip()

        git("init", "--bare")
        git("-c", "http.proxy=", "-c", "http.followRedirects=false", "fetch", "--no-tags", f"{local}/{repo}.git",
            f"refs/heads/{parents.base_ref}:refs/macci/base",
            f"refs/heads/{parents.head_ref}:refs/macci/head", transport=True)
        assert git("rev-parse", "refs/macci/base", "refs/macci/head").split() == [parents.base, parents.head]
        merge = deterministic_merge(folder, parents.base, parents.head)
        assert merge
        assert git("show", "-s", "--format=%P", merge).split() == [parents.base, parents.head]
        return merge, git("rev-parse", merge + "^{tree}")

    first = candidate(tmp_path / "worker.git")
    assert candidate(tmp_path / "coordinator.git") == first
    assert api.gitea_pull_parents(8, "c4-active-import-base") == parents
    print(f"Gitea #8 head={parents.head} base={parents.base} merge={first[0]} tree={first[1]}")
