import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from reportlab.pdfgen.canvas import Canvas

from app.api.app import create_app
from app.equipment import ask
from ragkit.store import Library, PUBLIC, split
from ragkit.generate import extract_answer
from ragkit.retrieve import retrieve


class EquipmentTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.db = Path(t.name) / "docs.sqlite"
        self.lib = Library(self.db)
        self.api = create_app(self.db, dense=False)
        self.client = TestClient(self.api, headers={"X-Equipment": "local"})
        self.client.get("/api/catalog")

    def upload(self, text, code="HSH-E", kind="使用手册", approved="false", name="演示设备"):
        return self.client.post(
            "/api/files",
            data={"code": code, "kind": kind, "name": name, "approved": approved},
            files={"file": ("说明.txt", text.encode())},
        )

    def query(self, question):
        response = self.client.post("/api/ask", json=dict(question=question))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_old_routes_retired(self):
        self.assertIn("设备手册", self.client.get("/").text)
        for uri in (
            "/workbench",
            "/static/ops/app.js",
            "/static/mall/index.html",
            "/api/merchants/snapshot",
            "/api/runs",
        ):
            self.assertEqual(self.client.get(uri).status_code, 404, uri)

    def test_workspace(self):
        key = self.upload("服务站点：示例维修点").json()["id"]
        other = TestClient(self.api)
        self.assertEqual(other.get("/api/files/" + str(key)).status_code, 403)
        self.assertEqual(other.get("/api/catalog").json()["files"], [])
        for suffix in ("", "/original", "/pages/1"):
            self.assertEqual(other.get(f"/api/files/{key}{suffix}").status_code, 404)
        self.assertEqual(
            other.post("/api/ask", json={"question": "测试"}).status_code, 403
        )
        self.assertEqual(
            self.client.post(
                "/api/ask", json={"question": "测试", "owner": "all"}
            ).status_code,
            422,
        )

    def test_provenance_and_revisions(self):
        first = self.upload("备件编号 ABC-105").json()
        self.assertEqual(first, self.upload("备件编号 ABC-105").json())
        new = self.upload("备件编号 ABZ-345").json()
        self.assertNotEqual(first, new)
        data = self.query("HSH-E 备件编号")
        self.assertIn("ABZ-345", data["text"])
        self.assertNotIn("ABC-105", str(data))
        doc = self.client.get(f"/api/files/{new['id']}").json()
        self.assertNotIn("owner", doc)
        self.assertEqual([v["revision"] for v in doc["history"]], [2, 1])
        self.assertEqual(doc["parts"][0]["id"], data["ref"])
        self.assertEqual(
            self.client.get(f"/api/files/{first['id']}/original").content,
            "备件编号 ABC-105".encode(),
        )
        restart = TestClient(
            create_app(self.db, dense=False), cookies=self.client.cookies
        )
        self.assertEqual(
            restart.get("/api/catalog").json()["files"][0]["id"], new["id"]
        )

    def test_ask_for_model_and_fail_closed(self):
        self.upload("防护等级 IP 65")
        self.upload("IP 等级 IP 67", "HSH-S")
        self.assertEqual(self.query("天台传感器坏了找谁")["state"], "choose")
        self.assertEqual(self.query("HSH-W 室外传感器")["choices"], [])
        self.assertEqual(self.query("HSH-E 和 HSH-S")["state"], "choose")
        self.assertFalse(self.query("消防栓的使用说明")["hits"])
        self.assertEqual(self.query("HSH-E的防护等级")["text"], "防护等级 IP 65")
        self.assertEqual(self.query("HSH-S的防护等级")["text"], "IP 等级 IP 67")
        self.assertEqual(ask(self.lib, "x", "HSH-E", "HSH-S")["state"], "choose")
        self.assertEqual(self.query("HSH-E支持太空漫游吗")["state"], "missing")
        # 已精确命中主型号时，故障码/附件编号不应触发“未收录这个型号”，且支持空格匹配短横线型号
        self.upload("DF4 为 IPM 故障，OP-V6 支持带电插拔。", code="SJT-WVF5-F", name="扶梯控制器")
        self.assertEqual(self.query("SJT-WVF5-F 报 DF4 和 OP-V6 怎么办")["asset"]["code"], "SJT-WVF5-F")
        self.upload("推荐设置参数 2334。", code="EASY-UPS-3S", name="不间断电源")
        self.assertEqual(self.query("Easy UPS 3S 配 E3SBTH4 电池参数")["asset"]["code"], "EASY-UPS-3S")

    def test_elevator_fault_asks_for_nameplate_instead_of_chat(self):
        for question in ("电梯坏了", "你好，电梯坏了", "自动扶梯停了"):
            with self.subTest(question=question):
                result = self.query(question)
                self.assertEqual(result["state"], "choose")
                self.assertTrue(result["can_select"])
                self.assertIn("铭牌上的品牌和完整型号", result["text"])
                self.assertEqual(result["hits"], [])
        unknown = self.query("电梯型号 ABC-999 坏了")
        self.assertIn("未收录", unknown["text"])
        self.assertFalse(unknown["can_select"])
        self.assertEqual(self.query("你好")["mode"], "chat")

    def test_device_identity_is_not_evidence_for_a_property(self):
        self.upload("霍尼韦尔 HSH-S 传感器产品介绍\n防护等级 IP 67", "HSH-S", name="传感器")
        self.assertEqual(
            self.query("霍尼韦尔 HSH-S 的防护等级是多少？")["text"], "防护等级 IP 67"
        )
        self.assertEqual(self.query("HSH-S 传感器的保修期多久？")["state"], "missing")

    def test_procedure_not_inferred(self):
        self.upload("这是一份安装图示。", kind="安装说明")
        self.assertEqual(self.query("HSH-E 怎么修")["state"], "missing")
        self.assertEqual(self.upload("草稿", kind="现场 SOP").status_code, 422)
        self.upload("核对工单编号\n\n登记接单时间", kind="现场 SOP", approved="true")
        self.assertEqual(
            [h["text"] for h in self.query("HSH-E SOP")["hits"]],
            ["核对工单编号", "登记接单时间"],
        )
        self.upload("另一台设备说明", code="HSH-S")
        self.assertEqual(self.query("HSH-S SOP")["state"], "missing")

    def test_private_contact_overrides_no_manufacturer(self):
        self.upload("报修单管理", code="TEMP-900")
        supplier = dict(
            code="TEMP-900",
            company="测试公司",
            person="值班台",
            phone="00000000",
            source="测试合同",
        )
        self.assertEqual(
            self.client.post("/api/supplier", json=supplier).status_code, 200
        )
        a = self.query("TEMP-900 找谁")["asset"]
        self.assertEqual(a["supplier"]["person"], "值班台")
        self.assertEqual(a["name"], "演示设备")
        self.assertIsNone(a["maker"])
        self.upload("示例手册正文", code="DEV-100")
        self.assertIsNone(self.query("DEV-100 找谁")["asset"]["supplier"])
        self.assertEqual(
            TestClient(self.api).get("/api/catalog").json()["assets"], []
        )

    def test_pdf_pages_and_rollback(self):
        b = io.BytesIO()
        c = Canvas(b)
        for text in ("Index", "Document identifier 245"):
            c.drawString(72, 650, text)
            c.showPage()
        c.save()
        args = dict(title="Test", kind="产品资料", scopes=["HSH-E"])
        key = self.lib.put(PUBLIC, "doc.pdf", b.getvalue(), **args)
        with self.assertRaises(ValueError):
            self.lib.put(PUBLIC, "doc.pdf", b"invalid", **args)
        self.assertEqual(self.query("HSH-E identifier")["hits"][0]["loc"], "第 2 页")
        self.assertEqual(
            self.client.get(f"/api/files/{key}").json()["sha"],
            hashlib.sha256(b.getvalue()).hexdigest(),
        )
        self.assertTrue(
            self.client.get(f"/api/files/{key}/pages/2").content.startswith(b"\x89PNG")
        )
        self.assertEqual(self.client.get(f"/api/files/{key}/pages/3").status_code, 404)

    def test_reuse_without_equipment(self):
        self.lib.put(
            "other",
            "rules.md",
            "退货期限为七天。".encode(),
            title="退货",
            kind="规章",
            scopes=["returns"],
        )
        hits, _ = retrieve(self.lib, "other", "退货期限", "returns")
        self.assertEqual(extract_answer("退货期限", hits)[0], "退货期限为七天。")
        self.assertEqual(retrieve(self.lib, "other", "退货期限", "other")[0], [])
        self.assertEqual(retrieve(self.lib, "stranger", "退货期限", "returns")[0], [])
        self.assertEqual(len(list(split("a" * 650))), 2)

    def test_model_may_only_quote_retrieved_lines(self):
        with patch("ragkit.generate.httpx.Client") as client:
            response = client.return_value.__enter__.return_value.post.return_value
            hits = [dict(text="防护等级 IP 65", id=81)]
            response.json.return_value = {"response": '{"quote":"编造的结论"}'}
            self.assertEqual(
                extract_answer("防护等级", hits, "local"),
                ("防护等级 IP 65", 81, "fallback"),
            )
            response.json.return_value = {"response": '{"quote":"防护等级 IP 65"}'}
            self.assertEqual(extract_answer("防护等级", hits, "local")[2], "local")

    def test_unknown_identifier_handed_off_to_router_when_key_present(self):
        self.lib.put(
            "local",
            "dev1000.txt",
            "系列子型号参数：额定电压 380V，外形 R5 力矩 15 Nm。".encode(),
            title="DEV-1000 示例控制器",
            kind="使用手册",
            scopes=["DEV-1000"],
            attributes={"name": "示例控制器", "brand": "示例品牌"},
            dense=False,
        )
        # 1) Router 识别为同系列子型号/非型号技术代号 -> 放行检索，不再被本地规则误拦截
        with patch(
            "app.equipment.router.route",
            return_value={
                "action": "search",
                "codes": ["DEV-1000"],
                "rewritten_query": "DEV-1000 外形 R5 力矩",
                "sub_queries": [],
                "reason": "系列子型号",
                "candidates": 1,
                "tokens": 50,
            },
        ) as mock_route, patch(
            "app.qa.complete",
            return_value={
                "sufficient": True,
                "answer": "外形 R5 的紧固力矩为 15 Nm[1]。",
                "citations": [1],
                "model": "m",
                "tokens": 10,
            },
        ):
            res = ask(
                self.lib,
                "local",
                "DEV-1020 外形 R5 力矩是多少？",
                dense=False,
                answer_key="fake-key",
            )
        self.assertEqual(mock_route.call_count, 1)
        self.assertEqual(res["state"], "answer")
        self.assertEqual(res["asset"]["code"], "DEV-1000")

        # 2) Router 判定确属未收录型号（clarify + 空 codes）-> 保持 fail-closed 未收录提示
        with patch(
            "app.equipment.router.route",
            return_value={
                "action": "clarify",
                "codes": [],
                "rewritten_query": "",
                "sub_queries": [],
                "reason": "库内无此型号",
                "candidates": 1,
                "tokens": 40,
            },
        ):
            res_unknown = ask(
                self.lib,
                "local",
                "UNKNOWN-999 的参数是多少？",
                dense=False,
                answer_key="fake-key",
            )
        self.assertEqual(res_unknown["state"], "choose")
        self.assertFalse(res_unknown["can_select"])
        self.assertIn("未收录", res_unknown["text"])

    def test_long_page_truncation_preserves_matched_chunk(self):
        from ragkit.context import build_context

        chunks = [f"段落{i:02d}：" + ("甲" * 450) for i in range(24)]
        chunks[2] = "段落02：关键早期条目=184V " + ("乙" * 450)
        chunks[21] = "段落21：关键尾部条目=276V " + ("丙" * 450)
        doc_id = self.lib.put(
            "local",
            "long_table.txt",
            "\n\n".join(chunks).encode(),
            title="超长表格手册",
            kind="使用手册",
            scopes=["LONG-1"],
            pages=[("第 16 页", "\n\n".join(chunks))],
            dense=False,
        )
        with self.lib.connect() as db:
            rows = db.execute(
                "SELECT id, text FROM chunks WHERE file_id=? ORDER BY id", (doc_id,)
            ).fetchall()
        early_row = next(r for r in rows if "关键早期条目=184V" in r["text"])
        late_row = next(r for r in rows if "关键尾部条目=276V" in r["text"])
        hit_early = {
            "id": early_row["id"],
            "file_id": doc_id,
            "loc": "第 16 页",
            "text": early_row["text"],
            "title": "超长表格手册",
            "kind": "使用手册",
            "revision": 1,
        }
        hit_late = {
            "id": late_row["id"],
            "file_id": doc_id,
            "loc": "第 16 页",
            "text": late_row["text"],
            "title": "超长表格手册",
            "kind": "使用手册",
            "revision": 1,
        }
        ctx_early = build_context(self.lib, [hit_early], limit=1, max_page_chars=5000)
        ctx_late = build_context(self.lib, [hit_late], limit=1, max_page_chars=5000)
        self.assertIn("关键早期条目=184V", ctx_early[0]["text"])
        self.assertIn("关键尾部条目=276V", ctx_late[0]["text"])

    def test_struct_chunk_blocks_preserves_table_headers_and_put_parts(self):
        from ragkit.chunk import struct_chunk_blocks

        rows = [f"| 型号-{i:02d} | {100 + i}V | 备注内容填充文本确保超长换行 |" for i in range(12)]
        table_md = "| 型号 | 电压 | 说明 |\n| --- | --- | --- |\n" + "\n".join(rows)
        blocks = [
            {"page": 1, "type": "title", "text": "## 3.1 技术参数表"},
            {"page": 1, "type": "table", "text": table_md},
        ]
        parts = struct_chunk_blocks(blocks, chunk_size=380, table_max=260)
        table_parts = [t for _, t in parts if "| 型号 |" in t]
        self.assertGreaterEqual(len(table_parts), 2)
        for tp in table_parts:
            self.assertIn("| --- | --- | --- |", tp)
        doc_id = self.lib.put(
            "local",
            "struct.txt",
            table_md.encode(),
            title="结构化测试手册",
            kind="使用手册",
            scopes=["STRUCT-1"],
            parts=parts,
            dense=False,
        )
        doc = self.lib.read("local", doc_id)
        self.assertEqual(len(doc["parts"]), len(parts))
