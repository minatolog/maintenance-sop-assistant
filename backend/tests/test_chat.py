import unittest
from unittest.mock import patch

from app import chat
from ragkit.deepseek import GenerationError

ASSETS = [
    {"code": "HSH-E", "name": "室外温湿度传感器"},
    {"code": "HSH-S", "name": "风管及室外温湿度传感器"},
    {"code": "CR", "name": "立式多级泵"},
]


class ChatRoutingTests(unittest.TestCase):
    def test_greetings_and_system_questions_are_chat(self):
        for q in ("你好", "您好！", "我发图片可以么？", "你只会这一句么？", "你是谁", "你能做什么", "HSH？"):
            self.assertTrue(chat.is_chat(q), q)

    def test_equipment_requests_keep_model_gate(self):
        for q in ("消防栓怎么用", "HSH-X 供应商", "HSH-E 防护等级", "保修期", "传感器坏了"):
            self.assertFalse(chat.is_chat(q), q)

    def test_local_replies_cover_image_feedback_and_model_fragment(self):
        self.assertIn("不能直接发图片", chat.local_reply("我发图片可以么？"))
        self.assertIn("抱歉", chat.local_reply("你只会这一句么？"))
        self.assertIn("HSH-E", chat.local_reply("HSH？"))
        self.assertIn("你好", chat.local_reply("你好"))
        self.assertIn("型号", chat.local_reply("你说的那个东西在哪里"))

    def test_system_prompt_sets_capability_and_evidence_boundary(self):
        text = chat._system_prompt(ASSETS)
        self.assertIn("HSH-E", text)
        self.assertIn("不能直接接收或分析图片", text)
        self.assertIn("不要凭常识回答", text)
        self.assertIn("DeepSeek API", text)

    def test_respond_uses_deepseek_chat(self):
        gen = {
            "answer": "你好！我是维册，可以帮你查设备手册。说说型号就行。",
            "model": "deepseek-flash",
            "tokens": 42,
            "usage": {"total_tokens": 42},
        }
        with patch("app.chat.deepseek_chat", return_value=gen) as call:
            out = chat.respond("key", "你好", {"assets": ASSETS})
        self.assertEqual(out["state"], "answer")
        self.assertEqual(out["intent"], "chat")
        self.assertEqual(out["method"], "deepseek_chat")
        self.assertEqual(out["text"], gen["answer"])
        self.assertEqual(out["hits"], [])
        self.assertEqual(out["generation"]["tokens"], 42)
        self.assertNotIn("asset", out)
        call.assert_called_once()
        self.assertIn("HSH-E", call.call_args[0][1])

    def test_respond_local_without_key(self):
        with patch("app.chat.deepseek_chat") as call:
            out = chat.respond(None, "你好", {"assets": ASSETS})
        call.assert_not_called()
        self.assertEqual(out["method"], "chat_local")
        self.assertIn("你好", out["text"])
        self.assertNotIn("generation", out)

    def test_respond_falls_back_on_generation_error(self):
        with patch("app.chat.deepseek_chat", side_effect=GenerationError("unavailable")):
            out = chat.respond("key", "我发图片可以么？", {"assets": ASSETS})
        self.assertEqual(out["method"], "chat_local")
        self.assertEqual(out["generation_error"], "unavailable")
        self.assertIn("不能直接发图片", out["text"])


if __name__ == "__main__":
    unittest.main()
