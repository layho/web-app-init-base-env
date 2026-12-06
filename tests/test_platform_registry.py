"""Static guard (QG01): every external-command call site is registered.

New subprocess/os-level invocations outside tests must be added to
tests/fixtures/platform_call_sites.json together with a platform note in
docs/v080/01-w01-platform-commands.md. The adapter (app/platform_adapter.py)
is the validated path; direct calls remain permitted only as recorded,
narrowly scoped exceptions until their owning work package converges them.

Keys are normalized call-site lines, not line numbers, so unrelated upstream
merges that only move lines do not churn the fixture; any added, removed or
edited invocation line fails the guard.
"""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "platform_call_sites.json"
PATTERN = re.compile(r"subprocess\.(?:run|Popen|check_output|check_call|call)|os\.(?:system|popen)|os\.exec")
SCOPES = ("app", "deploy", "scripts")


def normalize(line: str) -> str:
    return " ".join(line.split())


def scan():
    registered = {}
    for scope in SCOPES:
        for path in sorted((ROOT / scope).rglob("*.py")):
            if "__pycache__" in str(path) or path.name.startswith("test_"):
                continue
            lines = []
            for line in path.read_text(errors="replace").splitlines():
                if PATTERN.search(line) and "import" not in line:
                    lines.append(normalize(line))
            if lines:
                registered[str(path.relative_to(ROOT))] = sorted(lines)
    return registered


def test_call_sites_match_the_registered_baseline():
    expected = json.loads(FIXTURE.read_text())
    actual = scan()
    added = {path: sorted(set(lines) - set(expected.get(path, [])))
             for path, lines in actual.items() if set(lines) != set(expected.get(path, []))}
    removed = {path: sorted(set(expected.get(path, [])) - set(lines))
               for path, lines in actual.items() if set(lines) != set(expected.get(path, []))}
    assert not added and not removed, (
        "unregistered external-command call sites; classify them in "
        "docs/v080/01-w01-platform-commands.md and refresh the fixture.\n"
        f"added/changed: {added}\nremoved: {removed}"
    )


def test_fixture_covers_registered_files():
    expected = json.loads(FIXTURE.read_text())
    actual = scan()
    assert set(expected) == set(actual), "fixture files differ from the scanned tree"


def test_actions_client_is_read_only_and_provider_scoped():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "actions_client", Path(__file__).resolve().parents[1] / "deploy/gitea-actions/actions_client.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = Path(module.__file__).read_text()
    assert '"POST"' not in source and '"DELETE"' not in source and '"PUT"' not in source
    assert module._config  # provider-scoped through the environment


def test_actions_client_fails_closed_without_trusted_binding(monkeypatch):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "actions_client2", Path(__file__).resolve().parents[1] / "deploy/gitea-actions/actions_client.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("APP_FORGE_TOKEN", "x" * 40)
    monkeypatch.setenv("APP_ACTIONS_REPOSITORY", "a/b")
    monkeypatch.setenv("APP_GITEA_API", "https://evil.example/api/v1")
    with pytest.raises(module.ActionsError, match="trusted loopback"):
        module._config()
    monkeypatch.setenv("APP_GITEA_API", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_ACTIONS_REPOSITORY", "../etc/passwd")
    with pytest.raises(module.ActionsError, match="trusted repository"):
        module._config()
    monkeypatch.delenv("APP_FORGE_TOKEN")
    with pytest.raises(module.ActionsError, match="token is not configured"):
        module._config()
