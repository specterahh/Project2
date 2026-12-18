"""知识库上传、检索、同步。"""

from __future__ import annotations

import io
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as app_module
import knowledge_base
import office_files


def cleanup_tmpdir(directory: tempfile.TemporaryDirectory) -> None:
    import gc

    last = None
    for attempt in range(20):
        gc.collect()
        try:
            directory.cleanup()
            return
        except OSError as exc:
            last = exc
            time.sleep(0.05 * (attempt + 1))
    if last is not None:
        raise last


def _md_bytes(text: str) -> bytes:
    return text.encode("utf-8")


def _docx_bytes(text: str) -> bytes:
    return office_files.build_docx_bytes(text)


class KnowledgeBaseUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.kb = knowledge_base.KnowledgeBase(
            path=root / "knowledge_base.sqlite",
            files_dir=root / "knowledge_files",
        )
        self.kb.open()

    def tearDown(self):
        self.kb.close()
        cleanup_tmpdir(self.tmp)

    def test_add_markdown_and_search_hits(self):
        doc = self.kb.add_bytes(
            "考勤制度.md",
            _md_bytes("公司考勤制度：工作日上午九点打卡，下午六点下班。迟到超过三十分钟记一次旷工。"),
            display_name="考勤制度",
        )
        self.assertEqual(doc["status"], "ready")
        self.assertGreater(doc["chunk_count"], 0)
        hits = self.kb.search("上午九点打卡")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["doc_name"], "考勤制度")
        text = self.kb.format_search_result(hits)
        self.assertIn("考勤制度", text)
        self.assertIn("九点", text)

    def test_search_miss_says_not_found(self):
        self.kb.add_bytes("假期.md", _md_bytes("年假一共五天，需提前三天申请。"), display_name="假期")
        hits = self.kb.search("量子纠缠实验方案")
        self.assertEqual(hits, [])
        msg = self.kb.format_search_result(hits)
        self.assertIn("未找到相关资料", msg)

    def test_search_ignores_weak_overlap(self):
        self.kb.add_bytes(
            "信息安全须知.md",
            _md_bytes("公司邮箱密码每九十天更换一次。员工离开工位时必须锁屏。"),
            display_name="信息安全须知",
        )
        # 只对上「公司」这种泛词，或者只对上单个常用字，不算找到资料。
        self.assertEqual(self.kb.search("公司年会抽奖奖品清单"), [])
        self.assertEqual(self.kb.search("公司火星基地的供电方案是什么"), [])
        hits = self.kb.search("邮箱密码多久更换一次")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["doc_name"], "信息安全须知")

    def test_replace_and_delete(self):
        doc = self.kb.add_bytes("说明.md", _md_bytes("第一版：只讲报销。"), display_name="说明")
        updated = self.kb.replace_bytes(doc["id"], _md_bytes("第二版：报销和差旅都讲。"), filename="说明.md")
        self.assertEqual(updated["status"], "ready")
        hits = self.kb.search("差旅")
        self.assertTrue(hits)
        self.kb.delete(doc["id"])
        self.assertIsNone(self.kb.get(doc["id"]))
        hits2 = self.kb.search("差旅")
        self.assertEqual(hits2, [])

    def test_workspace_sync_update_and_missing(self):
        ws = Path(self.tmp.name) / "ws"
        ws.mkdir()
        target = ws / "规章.md"
        target.write_text("旧版：访客需前台登记。", encoding="utf-8")
        doc = self.kb.add_from_workspace(ws, "规章.md", display_name="规章")
        self.assertEqual(doc["source"], "workspace")
        target.write_text("新版：访客需前台登记，并领取临时工牌。", encoding="utf-8")
        changed = self.kb.sync_workspace_docs(ws)
        self.assertTrue(changed)
        hits = self.kb.search("临时工牌")
        self.assertTrue(hits)
        target.unlink()
        changed2 = self.kb.sync_workspace_docs(ws)
        self.assertTrue(changed2)
        self.assertEqual(self.kb.get(doc["id"])["status"], "missing")
        hits2 = self.kb.search("临时工牌")
        self.assertEqual(hits2, [])

    def test_docx_extract(self):
        data = _docx_bytes("会议室预约须知：提前一天在系统提交。")
        doc = self.kb.add_bytes("预约.docx", data, display_name="预约须知")
        hits = self.kb.search("会议室预约")
        self.assertTrue(hits)
        self.assertEqual(doc["suffix"], ".docx")


class KnowledgeApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "示例.md").write_text("示例材料：打印机在三楼。", encoding="utf-8")
        self.app = app_module.create_app(
            workspace=self.workspace,
            settings_path=root / "workspace_setting.json",
            store_path=root / "office_tasks.sqlite",
            models_path=root / "models.json",
        )
        self.client = self.app.test_client()

    def tearDown(self):
        hub = self.app.config.get("PLATFORM")
        if hub is not None:
            hub.close()
        kb = self.app.config.get("KNOWLEDGE")
        if kb is not None:
            kb.close()
        cleanup_tmpdir(self.tmp)

    def test_upload_list_search_delete_via_api(self):
        data = {
            "file": (io.BytesIO(_md_bytes("差旅标准：高铁二等座可报。")), "差旅.md"),
        }
        res = self.client.post(
            "/api/knowledge/upload",
            data=data,
            content_type="multipart/form-data",
        )
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        payload = res.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["documents"]), 1)
        doc_id = payload["document"]["id"]

        listed = self.client.get("/api/knowledge").get_json()
        self.assertEqual(listed["count"], 1)

        search = self.client.post("/api/knowledge/search", json={"query": "高铁二等座"}).get_json()
        self.assertTrue(search["ok"])
        self.assertTrue(search["hits"])
        self.assertIn("差旅", search["hits"][0]["doc_name"])

        miss = self.client.post("/api/knowledge/search", json={"query": "火星移民计划"}).get_json()
        self.assertTrue(miss["ok"])
        self.assertEqual(miss["hits"], [])
        self.assertIn("未找到相关资料", miss["message"])

        deleted = self.client.post("/api/knowledge/delete", json={"id": doc_id}).get_json()
        self.assertTrue(deleted["ok"])
        self.assertEqual(self.client.get("/api/knowledge").get_json()["count"], 0)

    def test_add_from_workspace_and_sync(self):
        res = self.client.post(
            "/api/knowledge/from_workspace",
            json={"path": "示例.md", "name": "示例"},
        )
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        doc_id = res.get_json()["document"]["id"]
        (self.workspace / "示例.md").write_text("示例材料：打印机改到四楼。", encoding="utf-8")
        synced = self.client.post("/api/knowledge/sync").get_json()
        self.assertTrue(synced["ok"])
        search = self.client.post("/api/knowledge/search", json={"query": "四楼"}).get_json()
        self.assertTrue(search["hits"])
        replace = self.client.post(
            "/api/knowledge/replace",
            data={"id": doc_id, "file": (io.BytesIO(_md_bytes("替换后：茶水间在二楼。")), "示例.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(replace.status_code, 200, replace.get_data(as_text=True))
        search2 = self.client.post("/api/knowledge/search", json={"query": "茶水间"}).get_json()
        self.assertTrue(search2["hits"])


if __name__ == "__main__":
    unittest.main()
