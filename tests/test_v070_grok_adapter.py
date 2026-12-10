import threading
from uuid import uuid4

import pytest

from deploy.agent_service.grok import TurnError, invoke


@pytest.fixture
def cli(tmp_path):
    binary = tmp_path / "grok"
    binary.write_text("""#!/usr/bin/env python3
import json
from pathlib import Path
import sys
args = sys.argv[1:]
assert args[args.index("--sandbox")+1] == "workspace"
assert args[args.index("--permission-mode")+1] == "acceptEdits"
assert "--disable-web-search" in args
assert "run_terminal_cmd" not in args[args.index("--tools")+1]
resumed = "--resume" in args
session = args[args.index("--resume" if resumed else "--session-id")+1]
prompt = Path(args[args.index("--prompt-file")+1]).read_text()
print(json.dumps(dict(type="system", subtype="init", session_id=session)), flush=True)
if prompt == "quota":
    print(json.dumps(dict(type="error", error=dict(type="rate_limit_error"))), flush=True)
    sys.exit(1)
print(json.dumps(dict(type="result", subtype="success", session_id=session,
                      is_error=False, result="resumed" if resumed else "new",
                      usage=dict(input_tokens=3))), flush=True)
""")
    binary.chmod(0o700)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    return binary, repo, tmp_path, tmp_path


def test_grok_turn_and_exact_resume(cli):
    opened = []
    first = invoke(*cli, "first", on_session=opened.append)
    assert first.reply == "new"
    assert first.usage == {"input_tokens": 3}
    resumed = invoke(*cli, "second", session=first.session, on_session=opened.append)
    assert resumed.reply == "resumed"
    assert opened == [first.session, first.session]


def test_grok_recognizes_quota_and_lease_loss(cli):
    with pytest.raises(TurnError) as quota:
        invoke(*cli, "quota")
    assert quota.value.category == "provider_quota"
    assert quota.value.session
    cancelled = threading.Event()
    cancelled.set()
    expected = str(uuid4())
    with pytest.raises(TurnError) as stopped:
        invoke(*cli, "never runs", session=expected, cancelled=cancelled)
    assert stopped.value.category == "executor_interrupted"
    assert stopped.value.session == expected
