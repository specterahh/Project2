"""会议纪要工作流：角色交接、自动验收、缺材料/冲突/中断。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

import app as app_module
import meeting_workflow as wf
from tests.test_agent import TrackingClient, cleanup_tmpdir
from tests.fake_model import FakeModel


NORMAL_MATERIAL = """会议记录
时间：2026-03-18 14:00
地点：三楼会议室
参会：李明、周倩、陈工

议题
1. 专线工单时效
2. 负金额话单

结论
- 先按地市列出超时工单，不改系统
- 负金额只抽样核对

待办
- 事项：交出超时工单清单；负责人：李明；截止时间：周四中午前
- 事项：抽 20 条负金额核对；负责人：周倩；截止时间：下周三前
"""

CONFLICT_MATERIAL = """会议记录
时间：2026-04-01 10:00
地点：线上
参会：甲、乙

议题
1. 发布窗口

结论
- 本周发布

待办
- 事项：发布版本；负责人：甲；截止时间：周五
- 事项：发布版本；负责人：乙；截止时间：下周一

说明
同一事项两个截止时间，互相冲突。
"""


class WorkflowUnitTests(unittest.TestCase):
    def test_roles_and_skills_defined(self):
        self.assertEqual(set(wf.ROLE_SPECS), {"researcher", "writer", "reviewer"})
        for key in ("researcher", "writer", "reviewer"):
            self.assertIn("duty", wf.ROLE_SPECS[key])
            self.assertTrue(wf.SKILL_INSTRUCTIONS[key].strip())
        self.assertEqual(wf.MAX_STEPS, 18)
        self.assertEqual(wf.MAX_SECONDS, 180)

    def test_extract_and_accept_normal(self):
        research = wf.extract_research(NORMAL_MATERIAL, [{"name": "例会.md", "path": "例会.md"}])
        self.assertGreaterEqual(len(research["topics"]), 1)
        self.assertGreaterEqual(len(research["action_items"]), 2)
        self.assertTrue(any(a["owner"] == "李明" for a in research["action_items"]))
        minutes = wf.render_minutes(research)
        todos = wf.render_todos(research)
        self.assertIn("## 结论", minutes)
        self.assertIn("负责人：李明", minutes)
        self.assertIn("截止时间：周四中午前", minutes)
        review = wf.review_draft(research, minutes, todos, NORMAL_MATERIAL)
        self.assertTrue(review["ok_to_accept"], review)
        acceptance = wf.accept_output(research, minutes, todos, NORMAL_MATERIAL)
        self.assertTrue(acceptance["passed"], acceptance)

    def test_accept_rejects_fabrication(self):
        research = wf.extract_research(NORMAL_MATERIAL, [{"name": "例会.md", "path": "例会.md"}])
        minutes = wf.render_minutes(research)
        todos = wf.render_todos(research)
        minutes = minutes.replace("负责人：李明", "负责人：不存在的人")
        acceptance = wf.accept_output(research, minutes, todos, NORMAL_MATERIAL)
        self.assertFalse(acceptance["passed"])
        fab = [c for c in acceptance["checks"] if c["name"] == "无编造无冲突"][0]
        self.assertFalse(fab["passed"])

    def test_conflict_material_fails_acceptance(self):
        research = wf.extract_research(CONFLICT_MATERIAL, [{"name": "冲突.md", "path": "冲突.md"}])
        self.assertTrue(research["conflicts"], research)
        minutes = wf.render_minutes(research)
        todos = wf.render_todos(research)
        acceptance = wf.accept_output(research, minutes, todos, CONFLICT_MATERIAL)
        self.assertFalse(acceptance["passed"], acceptance)


class WorkflowRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "ws"
        self.workspace.mkdir()
        self.store = wf.WorkflowStore(self.root / "meeting_workflow.sqlite")
        self.store.open()

    def tearDown(self):
        cleanup_tmpdir(self.tmp)

    def _write(self, name: str, text: str) -> dict:
        path = self.workspace / name
        path.write_text(text, encoding="utf-8", newline="\n")
        return {"name": name, "path": name}

    def test_normal_run_awaits_confirmation_then_saves(self):
        mat = self._write("例会.md", NORMAL_MATERIAL)
        run = wf.create_run([mat])
        self.store.runs[run.id] = run
        wf.run_workflow(run, self.workspace, self.store, model_caller=FakeModel())
        self.assertEqual(run.status, "awaiting_confirmation", run.stop_reason or run.acceptance)
        self.assertTrue(run.acceptance.get("passed"))
        self.assertIsNotNone(run.pending_save)
        self.assertFalse((self.workspace / "会议纪要.md").exists())
        # 角色交接齐全
        roles = {(h["from_role"], h["to_role"]) for h in run.handoffs}
        self.assertIn(("researcher", "writer"), roles)
        self.assertIn(("writer", "reviewer"), roles)
        self.assertIn(("reviewer", "acceptance"), roles)
        wf.confirm_save(run, self.workspace, self.store, True)
        self.assertEqual(run.status, "saved")
        self.assertTrue((self.workspace / "会议纪要.md").exists())
        self.assertTrue((self.workspace / "待办清单.md").exists())
        body = (self.workspace / "会议纪要.md").read_text(encoding="utf-8")
        self.assertIn("负责人：李明", body)
        self.assertIn("截止时间：周四中午前", body)

    def test_missing_material_fails(self):
        run = wf.create_run([])
        wf.run_workflow(run, self.workspace, self.store, model_caller=FakeModel())
        self.assertEqual(run.status, "failed")
        self.assertIn("缺材料", run.stop_reason)
        self.assertFalse(run.acceptance.get("passed"))
        self.assertIsNone(run.pending_save)

    def test_conflict_fails_without_save_prompt(self):
        mat = self._write("冲突.md", CONFLICT_MATERIAL)
        run = wf.create_run([mat])
        wf.run_workflow(run, self.workspace, self.store, model_caller=FakeModel())
        self.assertEqual(run.status, "failed", run.acceptance)
        self.assertFalse(run.acceptance.get("passed"))
        self.assertIsNone(run.pending_save)
        self.assertFalse((self.workspace / "会议纪要.md").exists())

    def test_interrupt_stops_and_does_not_pass(self):
        mat = self._write("例会.md", NORMAL_MATERIAL)
        run = wf.create_run([mat])
        wf.run_workflow(run, self.workspace, self.store, force_interrupt_after_steps=1, model_caller=FakeModel())
        self.assertEqual(run.status, "interrupted")
        self.assertIn("中断", run.stop_reason)
        self.assertFalse(run.acceptance.get("passed"))
        self.assertIsNone(run.pending_save)

    def test_reject_save_leaves_no_file(self):
        mat = self._write("例会.md", NORMAL_MATERIAL)
        run = wf.create_run([mat])
        wf.run_workflow(run, self.workspace, self.store, model_caller=FakeModel())
        wf.confirm_save(run, self.workspace, self.store, False)
        self.assertEqual(run.status, "rejected")
        self.assertFalse((self.workspace / "会议纪要.md").exists())

    def test_cannot_confirm_when_not_passed(self):
        run = wf.create_run([])
        wf.run_workflow(run, self.workspace, self.store, model_caller=FakeModel())
        with self.assertRaises(wf.WorkflowError):
            wf.confirm_save(run, self.workspace, self.store, True)


class WorkflowApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.workspace = root / "ws"
        self.workspace.mkdir()
        self.flask = app_module.create_app(
            self.workspace,
            settings_path=root / "workspace_setting.json",
            store_path=root / "office_tasks.sqlite",
            models_path=root / "models.json",
        )
        self.client = TrackingClient(self.flask.test_client())
        self.flask.config["WORKFLOW_MODEL_CALLER"] = FakeModel()

    def tearDown(self):
        cleanup_tmpdir(self.tmp)

    def _wait_status(self, wf_id: str, wanted: set[str], timeout: float = 5.0) -> dict:
        deadline = time.time() + timeout
        last = {}
        while time.time() < deadline:
            last = self.client.get(f"/api/workflows/meeting/{wf_id}").get_json()
            status = (last.get("workflow") or {}).get("status")
            if status in wanted:
                return last
            time.sleep(0.05)
        self.fail(f"等待状态 {wanted} 超时，最后是 {last}")

    def test_api_normal_and_persist(self):
        (self.workspace / "例会.md").write_text(NORMAL_MATERIAL, encoding="utf-8", newline="\n")
        started = self.client.post(
            "/api/workflows/meeting/start",
            json={"materials": [{"name": "例会.md", "path": "例会.md"}], "title": "周例会"},
        )
        self.assertEqual(started.status_code, 200, started.get_json())
        body = started.get_json()
        self.assertTrue(body["ok"])
        wf_id = body["workflow"]["id"]
        detail = self._wait_status(wf_id, {"awaiting_confirmation", "failed", "interrupted"})
        self.assertEqual(detail["workflow"]["status"], "awaiting_confirmation")
        self.assertTrue(detail["workflow"]["acceptance"]["passed"])
        confirmed = self.client.post(
            f"/api/workflows/meeting/{wf_id}/confirm",
            json={"approve": True},
        ).get_json()
        self.assertEqual(confirmed["workflow"]["status"], "saved")
        listed = self.client.get("/api/workflows/meeting").get_json()
        self.assertTrue(any(item["id"] == wf_id for item in listed["workflows"]))

    def test_api_missing_material(self):
        started = self.client.post("/api/workflows/meeting/start", json={"materials": []})
        self.assertEqual(started.status_code, 200)
        wf_id = started.get_json()["workflow"]["id"]
        detail = self._wait_status(wf_id, {"failed", "interrupted"})
        wf_body = detail["workflow"]
        self.assertEqual(wf_body["status"], "failed")
        self.assertFalse(wf_body["acceptance"]["passed"])

    def test_api_interrupt(self):
        (self.workspace / "例会.md").write_text(NORMAL_MATERIAL, encoding="utf-8", newline="\n")
        started = self.client.post(
            "/api/workflows/meeting/start",
            json={
                "materials": [{"name": "例会.md", "path": "例会.md"}],
                "demo_slow": True,
            },
        )
        self.assertEqual(started.status_code, 200, started.get_json())
        wf_id = started.get_json()["workflow"]["id"]
        interrupted = self.client.post(f"/api/workflows/meeting/{wf_id}/interrupt").get_json()
        self.assertTrue(interrupted["ok"])
        detail = self._wait_status(wf_id, {"interrupted", "failed", "awaiting_confirmation"})
        self.assertEqual(detail["workflow"]["status"], "interrupted")
        self.assertFalse(detail["workflow"]["acceptance"].get("passed"))

    def test_api_meta_exposes_limits_and_roles(self):
        meta = self.client.get("/api/workflows/meeting/meta").get_json()
        self.assertEqual(meta["max_steps"], 18)
        self.assertEqual(meta["max_seconds"], 180)
        self.assertIn("researcher", meta["roles"])
        self.assertIn("researcher", meta["skills"])


SAMPLE_RECORD = """会议记录
时间：2026-03-18 14:00
地点：东方国信 运维例会
参会：李明、周倩、陈工

议题
1. 上月专线工单平均处理时长 6.4 小时，目标是 4 小时。
2. 计费话单里仍有少量负金额，集中在漫游出访。
3. 下周三前要给客户一份书面说明。

讨论
李明：先把超时工单按地市列出来，别先改系统。
周倩：负金额先抽 20 条对一下结算规则，不要直接改账单。
陈工：书面说明用一页纸，写清现象、原因、下一步。

约定
- 周四中午前交出超时工单清单。
- 负金额只抽样核对，不在说明里写客户号码。
- 说明的读者是客户的运维负责人，不要写内部系统名。
"""


class WorkflowFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "ws"
        self.workspace.mkdir()
        self.store = wf.WorkflowStore(self.root / "meeting_workflow.sqlite")
        self.store.open()

    def tearDown(self):
        cleanup_tmpdir(self.tmp)

    def _write(self, name: str, text: str) -> dict:
        (self.workspace / name).write_text(text, encoding="utf-8", newline="\n")
        return {"name": name, "path": name}

    def test_date_kept_and_sample_deadline(self):
        self.assertEqual(wf._split_lines("2026-12-25 15:00"), ["2026-12-25 15:00"])
        self.assertEqual(wf._split_lines("1. 专线工单时效"), ["专线工单时效"])
        research = wf.extract_research(NORMAL_MATERIAL, [])
        self.assertEqual(research["meta"]["time"], "2026-03-18 14:00")
        sample = wf.extract_research(SAMPLE_RECORD, [])
        self.assertEqual(sample["meta"]["time"], "2026-03-18 14:00")
        first = sample["action_items"][0]
        self.assertEqual(first["deadline"], "周四中午前")
        self.assertEqual(first["owner"], wf.UNSTATED)
        minutes = wf.render_minutes(sample)
        todos = wf.render_todos(sample)
        self.assertIn("材料有缺项", todos)
        acceptance = wf.accept_output(sample, minutes, todos, SAMPLE_RECORD)
        self.assertTrue(acceptance["passed"], acceptance)

    def test_broken_draft_fails_acceptance(self):
        research = wf.extract_research(NORMAL_MATERIAL, [])
        minutes = wf.render_minutes(research).replace("- 事项：", "- 事项：事项：")
        minutes = minutes.replace("时间：2026-03-18 14:00", "时间：14:00")
        todos = wf.render_todos(research)
        acceptance = wf.accept_output(research, minutes, todos, NORMAL_MATERIAL)
        self.assertFalse(acceptance["passed"], acceptance)
        fmt = [c for c in acceptance["checks"] if c["name"] == "稿件格式与日期"][0]
        self.assertFalse(fmt["passed"])
        self.assertIn("重复", fmt["detail"])
        self.assertIn("日期", fmt["detail"])

    def test_roles_call_model_and_tools(self):
        mat = self._write("例会.md", NORMAL_MATERIAL)
        fake = FakeModel()
        run = wf.create_run([mat])
        wf.run_workflow(run, self.workspace, self.store, model_caller=fake)
        self.assertEqual(run.status, "awaiting_confirmation", run.stop_reason)
        for role in ("researcher", "writer", "reviewer"):
            self.assertGreaterEqual(run.model_calls_by_role.get(role, 0), 1, run.model_calls_by_role)
        tool_roles = {e["role"] for e in run.events if e["kind"] == "tool" and e.get("name") == "read_file" and e.get("role")}
        self.assertIn("researcher", tool_roles)
        self.assertIn("reviewer", tool_roles)

    def test_review_returns_for_supplement(self):
        mat = self._write("例会.md", NORMAL_MATERIAL)
        fake = FakeModel(reviewer_issue_once=True, bad_writer_once=True)
        run = wf.create_run([mat])
        wf.run_workflow(run, self.workspace, self.store, model_caller=fake)
        back = [h for h in run.handoffs if h["from_role"] == "reviewer" and h["to_role"] == "researcher"]
        self.assertTrue(back, run.handoffs)
        self.assertGreaterEqual(fake.review_count, 2)
        self.assertEqual(run.status, "awaiting_confirmation", run.stop_reason)
        self.assertNotIn("事项：事项：", run.draft["minutes_md"])

    def test_model_failure_does_not_fall_back(self):
        mat = self._write("例会.md", NORMAL_MATERIAL)
        run = wf.create_run([mat])
        wf.run_workflow(run, self.workspace, self.store, model_caller=FakeModel(fail=True))
        self.assertEqual(run.status, "failed")
        self.assertIn("模型调用失败", run.stop_reason)
        self.assertFalse((run.draft or {}).get("minutes_md"))
        self.assertIsNone(run.pending_save)

    def test_step_limit_stops(self):
        mat = self._write("例会.md", NORMAL_MATERIAL)
        run = wf.create_run([mat])
        run.max_steps = 3
        wf.run_workflow(run, self.workspace, self.store, model_caller=FakeModel())
        self.assertEqual(run.status, "failed")
        self.assertIn("步数上限", run.stop_reason)
