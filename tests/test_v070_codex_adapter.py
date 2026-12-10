import os
import time

import pytest

from deploy.agent_service.codex import TurnError, invoke

SESSION = "11111111-1111-1111-1111-111111111111"


def adapter_fixture(tmp_path, code):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").mkdir()
    home = tmp_path / "home"
    home.mkdir()
    code_home = home / "codex"
    code_home.mkdir()
    cli = tmp_path / "codex"
    cli.write_text("#!/usr/bin/env python3\n" + code)
    cli.chmod(0o700)
    return cli, checkout, home, code_home


def test_codex_turn_uses_provisioned_home_structured_session_and_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "isolated-test-sentinel")
    code = f'''
import json, os, sys
from pathlib import Path
assert "GH_TOKEN" not in os.environ
assert "resume" not in sys.argv or sys.argv[-2] == "{SESSION}"
assert sys.stdin.read() == "test prompt"
Path("change.txt").write_text("changed")
print(json.dumps({{"type":"thread.started","thread_id":"{SESSION}"}}))
print(json.dumps({{"type":"item.completed","item":{{"type":"agent_message","text":"done"}}}}))
print(json.dumps({{"type":"turn.completed","usage":{{"input_tokens":80,"output_tokens":4}}}}))
'''
    args = adapter_fixture(tmp_path, code)
    seen = []
    output = invoke(*args, "test prompt", session=SESSION, on_session=seen.append)
    assert output.session == SESSION and seen == [SESSION]
    assert output.reply == "done" and output.usage["input_tokens"] == 80
    assert (args[1] / "change.txt").read_text() == "changed"


def test_timeout_preserves_observed_session_and_terminates_process_group(tmp_path):
    code = f'''
import json, os, signal, subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(100)"])
signal.signal(signal.SIGTERM, lambda *_args: (child.wait(timeout=2), sys.exit(0)))
Path("pids").write_text(f"{{os.getpid()}} {{child.pid}}")
print(json.dumps({{"type":"thread.started","thread_id":"{SESSION}"}}), flush=True)
time.sleep(100)
'''
    args = adapter_fixture(tmp_path, code)
    with pytest.raises(TurnError, match="timed out") as error:
        invoke(*args, "test prompt", timeout=1)
    assert error.value.session == SESSION
    leader, child = map(int, (args[1] / "pids").read_text().split())
    for pid in (leader, child):
        for _ in range(80):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.01)
        else:
            pytest.fail(f"Codex child {pid} still exists")


def test_provider_quota_classification_comes_from_error_events():
    from deploy.agent_service.codex import is_provider_quota

    assert is_provider_quota({"type": "turn.failed", "error": {"code": "insufficient_quota"}})
    assert is_provider_quota({"type": "error", "message": "You've hit your usage limit. Try later."})
    assert not is_provider_quota({"type": "turn.failed", "error": {"message": "working tree rejected"}})


@pytest.mark.parametrize("event", [
    {"type": "turn.failed", "error": {"message": "You’ve hit your usage limit. Try later."}},
    {"type": "turn.failed", "error": {"codex_error_info": "usage_limit_exceeded"}},
    {"type": "turn.failed", "error": "You’ve hit your usage limit. Try later."},
])
def test_actual_provider_usage_limit_shapes_are_classified(event):
    from deploy.agent_service.codex import is_provider_quota

    assert is_provider_quota(event)


def test_codex_child_keeps_env_key_provider_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    code = f'''
import json, os, sys
assert os.environ.get("DEEPSEEK_API_KEY") == "test-deepseek-key"
print(json.dumps({{"type":"thread.started","thread_id":"{SESSION}"}}))
print(json.dumps({{"type":"turn.completed","usage":{{"input_tokens":1,"output_tokens":1}}}}))
'''
    args = adapter_fixture(tmp_path, code)
    output = invoke(*args, "test prompt")
    assert output.session == SESSION
