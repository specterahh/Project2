"""测试用的假模型：按角色扮演模型的工具调用和 JSON 输出，不连网关。"""

from __future__ import annotations

import json
import re

import meeting_workflow as wf


class FakeModel:
    def __init__(self, fail: bool = False, reviewer_issue_once: bool = False, bad_writer_once: bool = False):
        self.fail = fail
        self.reviewer_issue_once = reviewer_issue_once
        self.bad_writer_once = bad_writer_once
        self.calls = 0
        self.roles: list[str] = []
        self.review_count = 0
        self.writer_count = 0

    def __call__(self, messages, tools_spec, timeout):
        self.calls += 1
        if self.fail:
            raise wf.ModelCallError("测试：网关不可用")
        system = messages[0]["content"]
        if "「材料研读」" in system:
            role = "researcher"
        elif "「文稿撰写」" in system:
            role = "writer"
        else:
            role = "reviewer"
        self.roles.append(role)
        tool_texts = [m.get("content") or "" for m in messages if m.get("role") == "tool"]
        user = messages[1]["content"]
        paths = re.findall(r"（路径：([^）]+)）", user)
        if role in {"researcher", "reviewer"} and not tool_texts:
            return {
                "content": "",
                "tool_calls": [
                    {"id": f"c{self.calls}", "name": "read_file", "arguments": json.dumps({"path": p})}
                    for p in paths
                ],
                "model": "fake-model",
            }
        source = "\n".join(tool_texts)
        if role == "researcher":
            research = wf.extract_research(source, [])
            return {"content": json.dumps(research, ensure_ascii=False), "tool_calls": [], "model": "fake-model"}
        if role == "writer":
            self.writer_count += 1
            handoff_text = user.split("材料研读交给你的内容：", 1)[1]
            handoff, _ = json.JSONDecoder().raw_decode(handoff_text.strip())
            minutes = wf.render_minutes(handoff)
            todos = wf.render_todos(handoff)
            if self.bad_writer_once and self.writer_count == 1:
                minutes = minutes.replace("- 事项：", "- 事项：事项：", 1)
            payload = {"minutes_md": minutes, "todos_md": todos, "based_on": "研读交接"}
            return {"content": json.dumps(payload, ensure_ascii=False), "tool_calls": [], "model": "fake-model"}
        self.review_count += 1
        if self.reviewer_issue_once and self.review_count == 1:
            payload = {"issues": ["待办缺少截止时间"], "ok_to_accept": False, "notes": "需要补充"}
        else:
            payload = {"issues": [], "ok_to_accept": True, "notes": "未发现问题"}
        return {"content": json.dumps(payload, ensure_ascii=False), "tool_calls": [], "model": "fake-model"}
