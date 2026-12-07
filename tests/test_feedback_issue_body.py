"""Regression: GitHub feedback issues must contain readable Markdown paragraphs."""
import ast
from pathlib import Path
from types import SimpleNamespace

SOURCE = Path(__file__).resolve().parents[1] / "scripts" / "sync_feedback.py"

def test_feedback_issue_body_has_real_newlines():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "issue_body")
    isolated = ast.Module(body=[fn], type_ignores=[])
    from app import feedback_attachments
    import os
    namespace = {'feedback_attachments':feedback_attachments,'os':os}
    exec(compile(isolated, str(SOURCE), "exec"), namespace)
    issue = SimpleNamespace(id=17, category="bug", message="Inventory list is empty")
    body = namespace["issue_body"](issue)
    assert "admin feedback\\n" not in body
    assert "admin feedback\nInternal feedback ID: 17\n" in body
    assert "Category: bug\n\nInventory list is empty\n\n" in body
    assert "Do not treat this as tested/verified" in body


def test_feedback_issue_body_carries_task_name_and_version():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "issue_body")
    isolated = ast.Module(body=[fn], type_ignores=[])
    from app import feedback_attachments
    import os
    namespace = {'feedback_attachments':feedback_attachments,'os':os}
    exec(compile(isolated, str(SOURCE), "exec"), namespace)
    issue = SimpleNamespace(id=18, category="suggestion", message="# 标题\n\n**正文**",
                            task_name="任务名称", version="0.8.1")
    body = namespace["issue_body"](issue)
    assert "Task name: 任务名称" in body
    assert "Version: V0.8.1" in body
    assert "# 标题" in body and "**正文**" in body
