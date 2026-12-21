import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from app.api.app import create_app
from app.config import CATALOG
from ragkit.deepseek import GenerationError, chat, complete
from ragkit.store import Library, PUBLIC


class ReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "demo.sqlite"
        self.lib = Library(db)
        self.client = TestClient(
            create_app(db, dense=False), headers={"X-Equipment": "local"}
        )
        self.client.get("/api/catalog")
        raw = "只有授权人员才能访问设备和总线。".encode()
        self.allowed = {
            "codes": ["HSH-E"],
            "public_sha256": hashlib.sha256(raw).hexdigest(),
        }
        self.enterContext(
            patch.dict(
                CATALOG,
                assets=[
                    {
                        "code": "HSH-E",
                        "name": "室外温湿度传感器",
                        "brand": "霍尼韦尔",
                        "aliases": [],
                    }
                ],
                sources=[self.allowed],
            )
        )
        self.enterContext(patch.dict(os.environ, DEEPSEEK_API_KEY="test-token"))
        self.lib.put(
            PUBLIC, "guide.txt", raw, title="依据", kind="安装说明", scopes=["HSH-E"]
        )
        mock = self.enterContext(patch("ragkit.deepseek.httpx.Client"))
        self.remote = mock.return_value.__enter__.return_value.post

    def query(self, question="天台传感器坏了", code="HSH-E", deepseek=True):
        return (
            self.client.request(
                "POST",
                "/api/ask",
                json={"question": question, "code": code, "deepseek": deepseek},
            )
            .raise_for_status()
            .json()
        )

    def output(self, answer, ids):
        self.remote.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"),
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps({"answer": answer, "citations": ids})
                        },
                    }
                ],
                "model": "deepseek-flash",
                "usage": {"total_tokens": 41},
            },
        )

    def test_only_explicit_failure_requests(self):
        self.assertEqual(self.query(code=None)["state"], "choose")
        self.assertEqual(self.query("HSH-X 坏了")["state"], "choose")
        self.assertEqual(self.query(deepseek=False)["method"], "local_notice")
        self.assertEqual(self.query("HSH-E 维修流程")["state"], "missing")
        self.query("HSH-E 售后电话")
        self.query(code="HSH-S")
        self.remote.assert_not_called()

    def test_no_private_or_unverified_text_sent(self):
        self.client.request(
            "POST",
            "/api/supplier",
            json=dict(
                code="HSH-E",
                company="私人公司",
                person="私人姓名",
                phone="0123456789",
                source="合同",
            ),
        ).raise_for_status()
        self.client.request(
            "POST",
            "/api/files",
            data={"code": "HSH-E", "kind": "安装说明"},
            files={"file": ("private.txt", "请勿传输私有附件。".encode())},
        ).raise_for_status()
        self.lib.put(
            PUBLIC,
            "unknown.txt",
            "请勿传输未核验资料。".encode(),
            title="x",
            kind="安装说明",
            scopes=["HSH-E"],
        )
        self.output("HSH-E 需由授权人员处理，请记录发现时间和故障现象。", [1])
        r = self.query("私人提问 天台传感器坏了")
        self.assertEqual(r["method"], "deepseek")
        self.assertIn("签约维保商", r["text"])
        self.assertEqual(r["asset"]["supplier"]["person"], "私人姓名")
        payload = self.remote.call_args.kwargs["json"]
        self.assertIn("只有授权人员", str(payload))
        for term in ("私人", "0123456789", "私有附件", "未核验", "test-token"):
            self.assertNotIn(term, str(payload))
        self.assertNotIn("test-token", str(r))

    def test_replaced_source_not_allowed(self):
        self.lib.put(
            PUBLIC,
            "guide.txt",
            "请勿访问新版。".encode(),
            title="依据",
            kind="安装说明",
            scopes=["HSH-E"],
        )
        self.query()
        self.remote.assert_not_called()

    def test_fail_closed(self):
        for text, ids in [
            ("HSH-E 错误引文", [99]),
            ("其他型号", [1]),
            ("HSH-E 请打开设备。", [1]),
            ("HSH-E 联系 1234567", [1]),
            ("HSH-E", [True]),
        ]:
            self.output(text, ids)
            r = self.query()
            self.assertEqual(r["generation_error"], "invalid")
            self.assertNotIn("generation", r)
            self.assertTrue(r["hits"])
        self.remote.side_effect = httpx.ReadTimeout("test-token")
        r = self.query()
        self.assertEqual(r["generation_error"], "unavailable")
        self.assertNotIn("test-token", str(r))

    def test_disabled(self):
        with patch.dict(os.environ, DEEPSEEK_API_KEY=""):
            self.assertEqual(self.query()["generation_error"], "disabled")
            self.remote.assert_not_called()

    def test_complete_recovers_citations_from_inline_markers(self):
        self.remote.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"),
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {"answer": "防护等级为 IP 65 [1]。"},
                                ensure_ascii=False,
                            )
                        },
                    }
                ],
                "model": "deepseek-flash",
                "usage": {"total_tokens": 9},
            },
        )
        result = complete("test-token", "只依据证据", "问题", ["防护等级 IP 65"])
        self.assertEqual(result["citations"], [1])
        self.assertEqual(result["answer"], "防护等级为 IP 65 [1]。")
        self.assertEqual(result["usage"]["total_tokens"], 9)

    def test_complete_still_rejects_missing_citations(self):
        self.remote.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"),
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"answer": "没有引用。"})},
                    }
                ],
                "model": "deepseek-flash",
                "usage": {"total_tokens": 3},
            },
        )
        with self.assertRaises(GenerationError) as cm:
            complete("test-token", "只依据证据", "问题", ["证据"])
        self.assertEqual(str(cm.exception), "invalid")

    def test_chat_plain_text_client(self):
        self.remote.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"),
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": "你好！我在，请说型号。"}}
                ],
                "model": "deepseek-flash",
                "usage": {"total_tokens": 28},
            },
        )
        result = chat("test-token", "你是维册助手", "你好")
        self.assertEqual(result["answer"], "你好！我在，请说型号。")
        self.assertEqual(result["tokens"], 28)
        self.assertNotIn("citations", result)
        payload = self.remote.call_args.kwargs["json"]
        self.assertNotIn("response_format", payload)
        self.assertEqual(payload["messages"][1]["content"], "你好")

    def test_chat_disabled_does_not_send(self):
        with self.assertRaises(GenerationError) as cm:
            chat("", "系统", "你好")
        self.assertEqual(str(cm.exception), "disabled")
        self.remote.assert_not_called()
