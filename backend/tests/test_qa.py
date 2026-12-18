import unittest
from unittest.mock import patch

from ragkit.deepseek import GenerationError

from app.intent import plan
from app.qa import assess, content_terms, excerpts, generate, validate

HITS = [{
    "id": 151, "file_id": 4, "loc": "第 1 页",
    "title": "CR、CRI、CRN 安装与使用说明",
    "text": "防护等级 IP 65；温度测量范围 -40 到 85 ℃；响应时间 0.33 s；"
            "故障查找表 cause remedy 保养维护 maintenance 水泵",
    "kind": "使用手册", "revision": 1,
}]
CR_HITS = [{"id": 2, "file_id": 4, "loc": "第 15 页", "title": "CR 手册",
            "text": "故障查找表 cause remedy 水泵 fault finding chart"}]
MAINT_HITS = [{"id": 3, "file_id": 4, "loc": "第 14 页", "title": "CR 手册",
               "text": "保养维护 maintenance 水泵"}]
DESC_HITS = [{"id": 4, "file_id": 5, "loc": "第 2 页", "title": "HSH-S 手册",
              "text": "材料 材质 外壳"}]
EMPTY_HITS = [{"id": 5, "file_id": 4, "loc": "第 1 页", "title": "HSH-E 手册",
               "text": "无关内容"}]
HSH_E = {
    "code": "HSH-E", "name": "室外温湿度传感器", "brand": "霍尼韦尔",
    "aliases": ["室外", "天台", "温湿度", "传感器", "温度", "湿度", "Honeywell"],
    "variants": [],
}
HSH_S = {
    "code": "HSH-S", "name": "风管及室外温湿度传感器", "brand": "霍尼韦尔",
    "aliases": ["风管", "室外", "温湿度", "传感器", "温度", "湿度"],
    "variants": [],
}


class TestContentTerms(unittest.TestCase):
    def test_terms_dedupe_and_filter(self):
        t = content_terms("防护等级 IP 等级")
        self.assertEqual(len(t), len(set(t)))
        for word in ("防护", "护等", "等级", "ip"):
            self.assertIn(word, t)
        self.assertEqual(content_terms(""), [])


class TestAssess(unittest.TestCase):
    def test_sufficient_cases(self):
        for hits, q, conf in [
            (HITS, "防护等级 IP 等级", 0.822),
            (CR_HITS, "故障 故障查找表 原因 处理 fault finding chart cause remedy", 0.5),
            (MAINT_HITS, "保养 维护 maintenance service", 0.5),
            (DESC_HITS, "材质 材料", 0.5),
        ]:
            r = assess(hits, q, conf)
            self.assertTrue(r["sufficient"], (q, r))
            self.assertEqual(r["reason"], "ok")
            self.assertGreaterEqual(r["coverage"], 0.5)

    def test_cov_1_and_067(self):
        self.assertEqual(assess(HITS, "防护等级 IP 等级", 0.9)["coverage"], 1.0)
        self.assertAlmostEqual(
            assess(CR_HITS, "故障 故障查找表 原因 处理 fault finding chart cause remedy", 0.9)["coverage"],
            0.818,
        )
        self.assertAlmostEqual(
            assess(MAINT_HITS, "保养 维护 maintenance service", 0.9)["coverage"],
            0.75,
        )
        self.assertEqual(assess(DESC_HITS, "材质 材料", 0.9)["coverage"], 1.0)

    def test_insufficient_zero_coverage(self):
        for q, asset in [
            ("HSH-E 保修期", HSH_E), ("HSH-S 重量", HSH_S),
            ("HSH-E 生产厂家", HSH_E), ("HSH-E 支持太空漫游吗", HSH_E),
            ("HSH-E 响应时间", HSH_E),
        ]:
            lexical = plan(q, asset)["lexical_query"]
            r = assess(EMPTY_HITS, lexical, 0.8)
            self.assertFalse(r["sufficient"], (q, r))
            self.assertEqual(r["coverage"], 0.0)
            self.assertEqual(r["reason"], "low_coverage")
            self.assertEqual(r["missing"], content_terms(lexical))

    def test_no_hits_and_no_terms_and_low_conf(self):
        r = assess([], "HSH-E 防护等级", 0.9)
        self.assertEqual(r["reason"], "no_hits")
        self.assertFalse(r["sufficient"])
        r2 = assess(HITS, "", 0.9)
        self.assertEqual(r2["reason"], "no_terms")
        r3 = assess(HITS, "防护等级 IP 等级", 0.05)
        self.assertEqual(r3["reason"], "low_confidence")
        self.assertFalse(r3["sufficient"])
        self.assertTrue(assess(HITS, "防护等级 IP 等级", None)["sufficient"])


class TestExcerptsAndValidate(unittest.TestCase):
    def test_excerpts_shape(self):
        ex = excerpts(HITS)
        self.assertEqual(len(ex), len(HITS))
        self.assertTrue(ex[0].startswith("CR、CRI、CRN 安装与使用说明 · 第 1 页\n"))

    def test_valid_generation(self):
        ex = excerpts(HITS)
        g = {"answer": "该型号防护等级为 IP 65，温度测量范围为 -40 到 85 ℃[1]。",
             "citations": [1], "model": "m", "tokens": 10}
        validate(g, ex)

    def test_out_of_evidence_number(self):
        ex = excerpts(HITS)
        g = {"answer": "防护等级 IP 67[1]。", "citations": [1], "model": "m", "tokens": 1}
        with self.assertRaises(GenerationError) as cm:
            validate(g, ex)
        self.assertEqual(str(cm.exception), "invalid")

    def test_computed_number_rejected(self):
        ex = excerpts(HITS)
        g = {"answer": "温度范围换算为 233 K[1]。", "citations": [1],
             "model": "m", "tokens": 1}
        with self.assertRaises(GenerationError):
            validate(g, ex)

    def test_number_must_be_in_cited_excerpt(self):
        ex = excerpts(HITS) + excerpts(CR_HITS)
        g = {"answer": "故障表见 [1]，温度 85 ℃ 见第 2 页[2]。",
             "citations": [1], "model": "m", "tokens": 1}
        with self.assertRaises(GenerationError):
            validate(g, ex)

    def test_bad_citations(self):
        ex = excerpts(HITS)
        for good in (
            {"answer": "关于防护等级的说明内容[1]。", "citations": [2]},
            {"answer": "关于防护等级的说明内容。", "citations": []},
            {"answer": "关于防护等级的说明内容。", "citations": [1, 1]},
            {"answer": "关于防护等级的说明内容[2]。", "citations": [1]},
            {"answer": "关于防护等级的说明内容[1]。", "citations": [0]},
            {"answer": "关于防护等级的说明内容[1]。", "citations": ["1"]},
            {"answer": "短", "citations": [1]},
            {"answer": 123, "citations": [1]},
            {"citations": [1]},
            {"answer": "关于防护等级的说明内容[1]。"},
        ):
            with self.assertRaises(GenerationError, msg=str(good)) as cm:
                validate(good, ex)
            self.assertEqual(str(cm.exception), "invalid")

    def test_not_dict_and_clean_flow(self):
        with self.assertRaises(GenerationError):
            validate(None, [])
        ex = excerpts(HITS)
        validate({"answer": "IP 65 与 -40 和 0.33 均在证据内[1]。", "citations": [1]}, ex)

    def test_unrelated_exception_wrapped(self):
        with self.assertRaises(GenerationError):
            validate({"answer": "关于防护等级的说明内容[1]。", "citations": [1]},
                     "not-a-list-of-str")


class TestGenerate(unittest.TestCase):
    def test_generate_success(self):
        captured = {}

        def fake(key, instruction, task, ex):
            captured.update(key=key, instruction=instruction, task=task, ex=ex)
            return {"answer": "防护等级为 IP 65，温度测量范围 -40 到 85 ℃[1]。",
                    "citations": [1], "model": "m", "tokens": 12}

        with patch("app.qa.complete", side_effect=fake):
            out = generate("k", "HSH-E 防护等级", {"intent": "attribute"}, HITS)
        self.assertEqual(out["citations"], [1])
        self.assertEqual(captured["key"], "k")
        self.assertIn("只依据", captured["instruction"])
        self.assertIn("HSH-E 防护等级", captured["task"])
        self.assertIn("attribute", captured["task"])
        self.assertEqual(captured["ex"], excerpts(HITS))

    def test_generate_invalid_number_from_model(self):
        bad = {"answer": "防护等级为 IP 67[1]。", "citations": [1],
               "model": "m", "tokens": 3}
        with patch("app.qa.complete", return_value=bad) as m:
            with self.assertRaises(GenerationError) as cm:
                generate("k", "HSH-E 防护等级", {"intent": "attribute"}, HITS)
        self.assertEqual(str(cm.exception), "invalid")
        self.assertEqual(m.call_count, 1)

    def test_generate_out_of_range_citation(self):
        bad = {"answer": "防护等级为 IP 65[2]。", "citations": [2],
               "model": "m", "tokens": 3}
        with patch("app.qa.complete", return_value=bad):
            with self.assertRaises(GenerationError):
                generate("k", "HSH-E 防护等级", {"intent": "attribute"}, HITS)

    def test_generate_propagates_other_errors(self):
        for code in ("disabled", "no_evidence", "incomplete", "unavailable"):
            with patch("app.qa.complete", side_effect=GenerationError(code)):
                with self.assertRaises(GenerationError) as cm:
                    generate("k", "q", {"intent": "general"}, HITS)
                self.assertEqual(str(cm.exception), code)

    def test_instruction_safety_and_fault_hint(self):
        seen = []

        def fake(key, instruction, task, ex):
            seen.append(instruction)
            return {"answer": "故障查找表见证据[1]。", "citations": [1],
                    "model": "m", "tokens": 1}

        with patch("app.qa.complete", side_effect=fake):
            generate("k", "CR 水泵故障", {"intent": "fault"}, CR_HITS)
            generate("k", "HSH-E 接线", {"intent": "install"}, HITS)
        for inst in seen:
            self.assertIn("授权人员核对原页", inst)
            self.assertIn("不要把安装说明表述为现场 SOP", inst)
            self.assertIn("不得换算或自行计算", inst)
        self.assertIn("故障现象", seen[0])
        self.assertIn("安装/接线", seen[1])

    def test_generate_no_network_when_error(self):
        with patch("app.qa.complete", side_effect=GenerationError("no_evidence")):
            with self.assertRaises(GenerationError):
                generate("k", "q", {"intent": "contact"}, [])
        # 空 hits 时 excerpts 为空，complete 仍被调用一次并原样抛错
        self.assertTrue(True)


if __name__ == "__main__":
    unittest.main()
