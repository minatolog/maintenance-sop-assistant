import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.api.app import create_app
from app import qa_log
from ragkit.deepseek import GenerationError
from ragkit.store import Library, PUBLIC


class RagAnswerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-token"}))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.db = directory / "docs.sqlite"
        self.log = directory / "qa.jsonl"
        library = Library(self.db)
        library.put(
            PUBLIC,
            "manual.txt",
            "HSH-E 防护等级 IP 65".encode(),
            title="演示手册",
            kind="产品资料",
            scopes=["HSH-E"],
        )
        self.client = TestClient(
            create_app(self.db, dense=False, qa_log=self.log),
            headers={"X-Equipment": "local"},
        )
        self.client.get("/api/catalog")

    def ask(self, payload):
        response = self.client.post("/api/ask", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_generate_returns_answer_and_logs_trace(self):
        generation = {
            "answer": "HSH-E 的防护等级为 IP 65 [1]。",
            "citations": [1],
            "model": "fake-model",
            "tokens": 17,
            "usage": {"total_tokens": 17},
        }
        with patch("app.qa.generate", return_value=generation) as generate:
            body = self.ask({"question": "HSH-E 防护等级", "generate": True})
        self.assertEqual(body["state"], "answer")
        self.assertEqual(body["method"], "deepseek")
        self.assertEqual(body["text"], generation["answer"])
        self.assertEqual(body["generation"]["citations"], [1])
        self.assertEqual(body["intent"], "attribute")
        self.assertEqual(body["hits"][0]["loc"], "第 1 段")
        generate.assert_called_once()
        records = qa_log.read(self.log)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["question"], "HSH-E 防护等级")
        self.assertEqual(record["method"], "deepseek")
        self.assertEqual(record["intent"], "attribute")
        self.assertEqual(record["generation"]["citations"], [1])
        self.assertIn("IP 65", record["answer"])
        self.assertIn("latency_ms", record)
        self.assertEqual(record["hits"][0]["loc"], "第 1 段")
        # The response itself never contains a secret or a raw cookie.
        self.assertNotIn("equipment_workspace", json.dumps(body))

    def test_generation_failure_falls_back_to_local_evidence(self):
        with patch("app.qa.generate", side_effect=GenerationError("invalid")):
            body = self.ask({"question": "HSH-E 防护等级", "generate": True})
        self.assertEqual(body["state"], "answer")
        self.assertEqual(body["generation_error"], "invalid")
        self.assertEqual(body["method"], "extract")
        self.assertIn("IP 65", body["text"])
        records = qa_log.read(self.log)
        self.assertEqual(records[-1]["generation_error"], "invalid")
        self.assertEqual(records[-1]["method"], "extract")

    def test_generate_is_opt_in_for_api_clients(self):
        with patch("app.qa.generate") as generate:
            body = self.ask({"question": "HSH-E 防护等级"})
        generate.assert_not_called()
        self.assertEqual(body["method"], "extract")
        self.assertNotIn("generation", body)
        self.assertEqual(len(qa_log.read(self.log)), 1)

    def test_missing_key_reports_disabled_without_network(self):
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}), patch(
            "app.qa.generate"
        ) as generate:
            body = self.ask({"question": "HSH-E 防护等级", "generate": True})
        generate.assert_not_called()
        self.assertEqual(body["generation_error"], "disabled")
        self.assertEqual(body["state"], "answer")
        self.assertIn("IP 65", body["text"])

    def test_insufficient_evidence_does_not_call_model(self):
        with patch("app.qa.generate") as generate:
            body = self.ask({"question": "HSH-E 保修期", "generate": True})
        generate.assert_not_called()
        self.assertEqual(body["state"], "missing")
        self.assertFalse(body["evidence"]["sufficient"])
        self.assertIn(body["evidence"]["reason"], ("no_hits", "low_coverage"))

    def test_logging_tolerates_missing_target(self):
        # Logging is best effort: an impossible target must not fail the answer.
        wrapper = TestClient(
            create_app(self.db, dense=False, qa_log="/dev/null/nope.jsonl"),
            headers={"X-Equipment": "local"},
        )
        wrapper.get("/api/catalog")
        response = wrapper.post("/api/ask", json={"question": "HSH-E 防护等级"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "answer")

    def test_chat_greeting_uses_deepseek_without_device(self):
        generation = {
            "answer": "你好！我是维册，可以帮你查设备手册。说说型号就行。",
            "model": "deepseek-flash",
            "tokens": 31,
            "usage": {"total_tokens": 31},
        }
        with patch("app.chat.deepseek_chat", return_value=generation) as call:
            body = self.ask({"question": "你好", "generate": True})
        call.assert_called_once()
        self.assertEqual(body["state"], "answer")
        self.assertEqual(body["intent"], "chat")
        self.assertEqual(body["method"], "deepseek_chat")
        self.assertEqual(body["text"], generation["answer"])
        self.assertEqual(body["hits"], [])
        self.assertNotIn("asset", body)
        records = qa_log.read(self.log)
        self.assertEqual(records[-1]["intent"], "chat")
        self.assertEqual(records[-1]["method"], "deepseek_chat")
        self.assertEqual(records[-1]["generation"]["tokens"], 31)

    def test_chat_without_generate_still_gets_local_reply(self):
        body = self.ask({"question": "我发图片可以么？"})
        self.assertEqual(body["state"], "answer")
        self.assertEqual(body["intent"], "chat")
        self.assertEqual(body["method"], "chat_local")
        self.assertIn("不能直接发图片", body["text"])
        self.assertEqual(body["hits"], [])


if __name__ == "__main__":
    unittest.main()
