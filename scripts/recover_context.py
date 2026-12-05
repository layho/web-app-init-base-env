"""Recovery entry: read the versioned context, real refs and live work state.

New Agent / new session startup checklist in one command. Read-only: never
touches credentials, never writes to GitHub, tolerates offline/local-only
mode. GitHub Issues/PRs and MacCI receipts remain the authoritative sources;
this tool only reconciles the local view.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTEXT_FILES = ("docs/PROJECT_CONTEXT.md", "docs/DEV_STATE.json",
                 "docs/PROGRESS.md", "docs/AUTOMATION.md", "AGENTS.md", "docs/RELEASE_PLAN.md")


def run_git(*args, timeout=15):
    try:
        return subprocess.check_output(
            ["git", "-C", str(ROOT), *args], text=True, stderr=subprocess.DEVNULL,
            timeout=timeout).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def dev_state():
    try:
        data = json.loads((ROOT / "docs/DEV_STATE.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return {"schema": 0, "error": f"DEV_STATE unreadable: {error}"}
    required = {"schema", "generated_at", "version", "current_task", "next_steps"}
    if not isinstance(data, dict) or data.get("schema") != 1 or not required <= set(data):
        return {"schema": 0, "error": "DEV_STATE schema invalid; reconcile against GitHub first"}
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="skip the git remote reconciliation")
    args = parser.parse_args()
    print("== 恢复清单 " + datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"))
    missing = [name for name in CONTEXT_FILES if not (ROOT / name).is_file()]
    if missing:
        print("缺少上下文文件:", ", ".join(missing))
        return 1
    state = dev_state()
    if state.get("error"):
        print("恢复索引不可用:", state["error"])
        return 1
    print(f"版本: {state['version']} | 当前任务: {state['current_task']}")
    print("索引生成:", state["generated_at"])
    print("下一步:")
    for step in state.get("next_steps", []):
        print("  -", step)
    if state.get("blockers"):
        print("阻塞:")
        for item in state["blockers"]:
            print("  -", item)
    if not args.offline:
        main_sha = run_git("ls-remote", "origin", "refs/heads/main")
        preview_sha = run_git("ls-remote", "origin", "refs/heads/preview")
        head = run_git("rev-parse", "HEAD")
        branch = run_git("branch", "--show-current")
        print(f"真实引用: main={main_sha[:12] if main_sha else '未知'}"
              f" preview={preview_sha[:12] if preview_sha else '未知'}")
        print(f"本地: branch={branch or '未知'} HEAD={head[:12] if head else '未知'}")
        recorded = state.get("branches", {})
        drift = []
        if main_sha and recorded.get("main") != main_sha.split()[0]:
            drift.append("main")
        if preview_sha and recorded.get("preview") != preview_sha.split()[0]:
            drift.append("preview")
        if drift:
            print("索引与真实引用漂移，请先核对:", ", ".join(drift))
        else:
            print("索引与真实引用一致")
    else:
        print("离线模式：未核对远端引用，恢复前请先执行一次在线核对")
    print("== 恢复动作")
    print("  1. 阅读 AGENTS.md 与 docs/PROJECT_CONTEXT.md")
    print("  2. 核对开放 Issue/PR 与 MacCI 回执（gh issue/pr list）")
    print("  3. 认领范围内任务并先对账，不重做已完成工作")
    return 0


if __name__ == "__main__":
    sys.exit(main())
