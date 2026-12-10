"""Installers must require the foundation Gitea pair and must not probe GitHub."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCRIPTS = (
    "install-main-publish.sh",
    "install-preview-merge.sh",
    "install-receipt-delivery.sh",
)


def test_service_installers_fail_closed_without_github_ssh():
    for name in SCRIPTS:
        text = (ROOT / name).read_text()
        assert "Gitea forge configuration is required" in text
        assert 'forge_api" == "http://127.0.0.1:3000"' in text
        assert 'forge_repo" == "layho/web-app-init-base-env"' in text
        assert "MACCI_FORGE_API" in text and "MACCI_ISOLATED_REPO" in text
        assert "git@github.com" not in text
        assert "github_git_ssh" not in text
        assert "github-token" not in text
        assert "BASE_GITHUB_PROXY" not in text
