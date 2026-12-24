import unittest

from app.intent import classify, evidence_query, plan

HSH_E = {
    "code": "HSH-E", "name": "室外温湿度传感器", "brand": "霍尼韦尔",
    "aliases": ["室外", "天台", "屋顶", "屋面", "温湿度", "传感器", "探头",
                "温度", "湿度", "Honeywell"],
    "variants": ["HSH-E-1"],
}
CR = {"code": "CR", "name": "CR 水泵", "brand": "格兰富", "aliases": [], "variants": []}
UNKNOWN = {"code": "NEW-9", "name": "新型号", "brand": "", "aliases": []}


class TestIntent(unittest.TestCase):
    def test_identity(self):
        self.assertEqual(classify("HSH-E", HSH_E), "identity")
        self.assertEqual(classify(" 室外温湿度传感器 ", HSH_E), "identity")
        self.assertEqual(classify("hsh-e-1", HSH_E), "identity")

    def test_priority_and_word_table(self):
        self.assertEqual(classify("HSH-E 维修流程", HSH_E), "sop")
        self.assertEqual(classify("HSH-E 坏了怎么修", HSH_E), "sop")
        self.assertEqual(classify("HSH-E 坏了", HSH_E), "incident")
        self.assertEqual(classify("HSH-E 失灵了", HSH_E), "incident")
        self.assertEqual(classify("HSH-E 找谁", HSH_E), "contact")
        self.assertEqual(classify("HSH-E 售后电话", HSH_E), "contact")
        self.assertEqual(classify("HSH-E 报修电话", HSH_E), "incident")
        self.assertEqual(classify("天台传感器坏了找谁", HSH_E), "incident")
        self.assertEqual(classify("HSH-E SOP", HSH_E), "sop")
        self.assertEqual(classify("HSH-E 接线", HSH_E), "install")
        self.assertEqual(classify("CR 水泵故障", CR), "fault")
        self.assertEqual(classify("格兰富水泵保养", CR), "maintenance")
        self.assertEqual(classify("HSH-E 防护等级", HSH_E), "attribute")
        self.assertEqual(classify("今天天气怎么样", HSH_E), "general")
        # 故障词不算 incident
        self.assertEqual(classify("HSH-E 故障", HSH_E), "fault")
        # 问厂家质保期/维护间隔不应被“厂家”误劫持为 contact
        self.assertEqual(classify("HSH-E 厂家质保期是几年？", HSH_E), "attribute")
        self.assertEqual(classify("CR 厂家文件标明的维护间隔是多久？", CR), "maintenance")
        # 问更换/费用/上门时间的复合问题不应被“找谁”短路为 contact，纯问电话仍归 contact
        self.assertNotEqual(
            classify("CR 电池要换了找谁换？收多少钱、多久能上门？", CR), "contact"
        )
        self.assertEqual(classify("HSH-E 售后电话是多少？", HSH_E), "contact")

    def test_plan_attribute(self):
        p = plan("HSH-E 防护等级是多少？", HSH_E)
        self.assertEqual(p["intent"], "attribute")
        self.assertEqual(list(p), ["intent", "lexical_query", "semantic_query", "rerank_query"])
        self.assertIn("防护等级", p["lexical_query"])
        self.assertEqual(p["lexical_query"].count("防护等级"), 1)
        self.assertIn("IP", p["lexical_query"])
        self.assertNotIn("HSH-E", p["lexical_query"])
        self.assertIn("HSH-E", p["semantic_query"])
        self.assertIn("防护等级", p["semantic_query"])
        self.assertTrue(p["semantic_query"].endswith("？"))
        self.assertEqual(p["rerank_query"], p["semantic_query"])

    def test_plan_temp_range(self):
        p = plan("HSH-E 温度测量范围", HSH_E)
        self.assertEqual(p["intent"], "attribute")
        self.assertIn("温度测量范围", p["semantic_query"])
        self.assertIn("是多少", p["semantic_query"])
        self.assertNotIn("HSH-E", p["lexical_query"])
        self.assertNotIn("室外温湿度传感器", p["lexical_query"])

    def test_plan_cr_fault(self):
        p = plan("CR 水泵故障", CR)
        self.assertEqual(p["intent"], "fault")
        self.assertIn("fault finding chart", p["lexical_query"])
        self.assertIn("故障", p["lexical_query"])
        self.assertIn("CR", p["semantic_query"])
        self.assertIn("故障", p["semantic_query"])

    def test_plan_maintenance(self):
        p = plan("格兰富水泵保养", CR)
        self.assertEqual(p["intent"], "maintenance")
        self.assertIn("maintenance", p["lexical_query"])
        self.assertIn("保养", p["semantic_query"])

    def test_plan_install_and_contact(self):
        p = plan("HSH-E 接线", HSH_E)
        self.assertEqual(p["intent"], "install")
        self.assertIn("wiring", p["lexical_query"])
        self.assertIn("接线", p["semantic_query"])
        p2 = plan("HSH-E 找谁", HSH_E)
        self.assertEqual(p2["intent"], "contact")
        self.assertIn("HSH-E", p2["semantic_query"])

    def test_plan_sop(self):
        p = plan("HSH-E SOP", HSH_E)
        self.assertEqual(p["intent"], "sop")
        self.assertIn("SOP", p["lexical_query"])

    def test_empty_and_space_and_fullwidth(self):
        p = plan("", HSH_E)
        self.assertEqual(p, {"intent": "general", "lexical_query": "",
                             "semantic_query": "", "rerank_query": ""})
        p2 = plan("  HSH-E   防护等级？？", HSH_E)
        self.assertEqual(p2["intent"], "attribute")
        self.assertTrue(p2["semantic_query"].endswith("？"))
        self.assertNotIn("？", p2["lexical_query"])

    def test_unknown_asset_and_no_mutation(self):
        import copy
        original = copy.deepcopy(UNKNOWN)
        p = plan("NEW-9 供电电压是多少", UNKNOWN)
        self.assertEqual(p["intent"], "attribute")
        self.assertIn("NEW-9", p["semantic_query"])
        self.assertEqual(UNKNOWN, original)

    def test_no_duplicate_tokens(self):
        q = evidence_query("HSH-E 防水防护等级", HSH_E, "attribute")
        self.assertEqual(q.split().count("防护等级"), 1)
        self.assertNotIn("HSH-E", q)


if __name__ == "__main__":
    unittest.main()
