import unittest
from unittest.mock import MagicMock, patch

from app import router


SAMPLE_DATA = {
    "assets": [
        {"code": "SC-386", "name": "商用冷藏展示柜", "brand": "澳柯玛"},
        {"code": "SC-386A", "name": "商用冷藏展示柜", "brand": "澳柯玛"},
        {"code": "SC-386C", "name": "商用冷藏展示柜", "brand": "澳柯玛"},
        {"code": "CR", "name": "立式多级泵", "brand": "格兰富"},
    ],
    "files": [
        {
            "id": 15,
            "name": "09_商用冷藏展示柜_澳柯玛_SC-386.pdf",
            "title": "澳柯玛 SC-386 / SC-386A / SC-386C · 商用冷藏展示柜",
            "kind": "使用手册",
            "scopes": ["SC-386", "SC-386A", "SC-386C"],
            "attributes": {"name": "商用冷藏展示柜", "brand": "澳柯玛"},
        },
        {
            "id": 4,
            "name": "04_格兰富_CR立式多级泵.pdf",
            "title": "CR、CRI、CRN 安装与使用说明",
            "kind": "使用手册",
            "scopes": ["CR"],
            "attributes": {"name": "立式多级泵", "brand": "格兰富"},
        },
    ],
}


class TestRouter(unittest.TestCase):
    def test_build_manual_cards_dedupes_shared_manual(self):
        cards = router.build_manual_cards(SAMPLE_DATA)
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0]["code"], "SC-386")
        self.assertEqual(cards[0]["scopes"], ["SC-386", "SC-386A", "SC-386C"])

    def test_select_candidate_cards_passes_all_when_small(self):
        cards = router.build_manual_cards(SAMPLE_DATA)
        self.assertEqual(len(router.select_candidate_cards("冰箱不冰", cards, limit=15)), 2)

    def test_select_candidate_cards_caps_when_large(self):
        many = [
            {"code": f"DEV-{i}", "scopes": [f"DEV-{i}"], "title": f"设备{i}", "brand": "", "name": f"设备{i}"}
            for i in range(30)
        ]
        many[20]["title"] = "澳柯玛 冷藏展示柜"
        with patch("app.router._rerank.scores", side_effect=RuntimeError("no model")):
            top = router.select_candidate_cards("冷藏展示柜", many, limit=5)
        self.assertEqual(len(top), 5)
        self.assertEqual(top[0]["code"], "DEV-20")

    def test_route_maps_colloquial_query_and_validates_codes(self):
        cards = router.build_manual_cards(SAMPLE_DATA)
        fake_resp = MagicMock()
        fake_resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": '{"action":"search","codes":["SC-386A","FAKE-999"],"rewritten_query":"SC-386 冷藏展示柜 清洁保养","reason":"冰箱指冷藏展示柜"}'
                    }
                }
            ],
            "usage": {"total_tokens": 120},
        }
        fake_client = MagicMock()
        fake_client.__enter__.return_value.post.return_value = fake_resp
        with patch("app.router.httpx.Client", return_value=fake_client):
            out = router.route("fake-key", "冰箱好脏 怎么清洗", cards)
        self.assertIsNotNone(out)
        self.assertEqual(out["action"], "search")
        # SC-386A 归并到主型号 SC-386，幻觉型号 FAKE-999 被过滤
        self.assertEqual(out["codes"], ["SC-386"])
        self.assertIn("清洁", out["rewritten_query"])

    def test_route_returns_none_without_key_or_on_error(self):
        cards = router.build_manual_cards(SAMPLE_DATA)
        self.assertIsNone(router.route("", "冰箱不冰", cards))
        with patch("app.router.httpx.Client", side_effect=RuntimeError("net down")):
            self.assertIsNone(router.route("fake-key", "冰箱不冰", cards))


if __name__ == "__main__":
    unittest.main()
