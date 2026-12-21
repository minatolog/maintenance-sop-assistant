"""通用结构化切块器与章节上下文入库/检索单元测试。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from ragkit.chunking import chunk_pages, classify_page_role, is_toc_page
from ragkit.context import build_context, expand_continuations
from ragkit.pipeline import search
from ragkit.store import Library, PUBLIC


class ChunkingTests(unittest.TestCase):
    def test_toc_page_filtered_and_short_doc_protected(self):
        toc_text = "\n".join(
            [
                "目录",
                "使用打印机之前",
                "重要安全信息............................ 3",
                "安全措施.............................. 3",
                "注意标签.............................. 4",
                "产品信息页.............................. 5",
                "检查打印机包括的项目. . . . . . . . . . . 6",
                "故障排除.............................. 26",
            ]
        )
        self.assertTrue(is_toc_page(toc_text, total_pages=30))
        # 少于 5 页的短手册不做目录过滤，防止误伤 2 页彩页说明书
        self.assertFalse(is_toc_page(toc_text, total_pages=2))

        # Markdown 规格表即使数字多也不误判为目录
        md_table = "\n".join(
            [
                "22.产品规格",
                "| 项目 | 单开式 | 双开式 |",
                "| --- | --- | --- |",
                "| 门宽 | 600~1265mm | 1200~2500mm |",
                "| 门重 | 90kg | 180kg |",
                "| 电源 | 220V | 220V |",
            ]
        )
        self.assertFalse(is_toc_page(md_table, total_pages=16))

        # 正文靠后的系统参数表（每行末尾带默认数字）绝不误判为目录页
        settings_page = "\n".join(
            [
                "系统设置参数",
                "临界环境温度 40",
                "临界电池温度 45",
                "旁路电压上限 15",
                "旁路电压下限 20",
                "浮充电压系数 10",
                "均充保护时间 24",
                "重启延迟时间 60",
                "低电池预警值 12",
                "最大充电电流 30",
            ]
        )
        self.assertFalse(is_toc_page(settings_page, total_pages=56, page_index=38))

        # 支持 P+页码 格式的目录页（如日立空调目录）
        p_toc = "\n".join(
            [
                "目 录",
                "1. 机组结构 P4",
                "2. 运输与储存 P8",
                "8. 调试与试运行 P35",
                "9. 日常维护 P37",
                "附录 P41",
            ]
        )
        self.assertTrue(is_toc_page(p_toc, total_pages=44, page_index=2))

    def test_front_matter_classification_preserves_fault_pages(self):
        intro = (
            "尊敬的用户：\n"
            "您好！感谢您选择和使用本公司产品。在使用之前，务必阅读并遵守以下事项。\n"
            "重 要 事 项\n"
            "在标明各种危害严重程度时会使用标志性词语（危险、警告和注意）。"
        )
        self.assertEqual(
            classify_page_role(intro, page_index=1, total_pages=42),
            "front_matter",
        )
        fault_page = (
            "尊敬的用户，如遇故障请查看下表：\n"
            "故障代码 01 安全回路故障，检查电源输入线路。\n"
            "故障排除：重置断路器。"
        )
        self.assertEqual(
            classify_page_role(fault_page, page_index=2, total_pages=42),
            "body",
        )

    def test_running_chrome_and_cross_page_section_inheritance(self):
        pages = [
            ("第 1 页", "测试空调操作说明书\n第 1 页\n封面"),
            (
                "第 2 页",
                "测试空调操作说明书\n第 2 页\n目录\n"
                "第一章 概述.......... 3\n"
                "第二章 维护.......... 4\n"
                "2.1 冬季防冻.......... 4\n"
                "2.2 故障处理.......... 6\n"
                "第三章 规格.......... 8",
            ),
            (
                "第 3 页",
                "测试空调操作说明书\n第 3 页\n尊敬的用户：\n感谢您选择本公司产品，请仔细阅读重要事项。",
            ),
            (
                "第 4 页",
                "测试空调操作说明书\n第 4 页\n第二章 维护\n2.1 冬季防冻\n"
                "冬季停机且环境温度低于零度时，须做好管路防冻保护并保持机组通电。",
            ),
            (
                "第 5 页",
                "测试空调操作说明书\n第 5 页\n"
                "如果长期停运且无法保持供电，必须彻底放空盘管和水系统存水，避免冻裂。",
            ),
            (
                "第 6 页",
                "测试空调操作说明书\n第 6 页\n2.2 故障处理\n"
                "频繁跳闸时请立即停机，联系持证电工排查漏电保护开关与电压波动。",
            ),
            ("第 7 页", "测试空调操作说明书\n第 7 页\n表 2.1 故障代码\nE01 传感器异常。"),
            ("第 8 页", "测试空调操作说明书\n第 8 页\n第三章 规格\n电源 AC380V 50Hz。"),
        ]
        chunks, stats = chunk_pages(pages, kind="使用手册", size=560, overlap=80)
        self.assertEqual(stats["toc_skipped"], ["第 2 页"])
        self.assertIn("第 3 页", stats["front_matter_pages"])
        p5_chunks = [c for c in chunks if c["loc"] == "第 5 页"]
        self.assertTrue(p5_chunks)
        # 第 5 页没有重复标题，应自动继承第 4 页的“第二章 维护 > 2.1 冬季防冻”
        self.assertEqual(p5_chunks[0]["section"], "第二章 维护 > 2.1 冬季防冻")
        # 页眉“测试空调操作说明书”不得被误判为章节标题
        for c in chunks:
            self.assertNotIn("测试空调操作说明书", c["section"])

    def test_markdown_table_repeats_header_across_chunks(self):
        rows = [
            "21.故障的排除",
            "| 故障状态 | 原因 | 处理 |",
            "| --- | --- | --- |",
        ] + [
            f"| 故障现象{i} | 这是第{i}条较长的故障原因说明文字，用来撑开单块长度限制 | 对应排查与处理步骤{i} |"
            for i in range(1, 20)
        ]
        pages = [("第 14 页", "\n".join(rows))]
        chunks, _ = chunk_pages(pages, kind="使用手册", size=300, overlap=40)
        self.assertGreaterEqual(len(chunks), 2)
        for c in chunks[1:]:
            self.assertTrue(c["text"].startswith("| 故障状态 | 原因 | 处理 |"))
            self.assertEqual(c["section"], "21. 故障的排除")

    def test_sop_untouched(self):
        pages = [("第 1 段", "核对工单编号"), ("第 2 段", "登记接单时间")]
        chunks, _ = chunk_pages(pages, kind="现场 SOP")
        self.assertEqual([c["text"] for c in chunks], ["核对工单编号", "登记接单时间"])
        self.assertEqual([c["section"] for c in chunks], ["", ""])

    def test_store_migration_and_section_retrieval_and_continuation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.sqlite"
            # 模拟旧库（chunks 表没有 section/role 列）
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE files(
                 id INTEGER PRIMARY KEY, owner TEXT NOT NULL, series TEXT NOT NULL,
                 revision INTEGER NOT NULL, name TEXT NOT NULL, title TEXT NOT NULL,
                 kind TEXT NOT NULL, scopes TEXT NOT NULL, attributes TEXT NOT NULL,
                 sha TEXT NOT NULL, raw BLOB NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP,
                 UNIQUE(owner,series,revision));
                CREATE TABLE chunks(
                 id INTEGER PRIMARY KEY, file_id INTEGER REFERENCES files(id), loc TEXT NOT NULL,
                 text TEXT NOT NULL, vector BLOB, encoder TEXT);
                CREATE VIRTUAL TABLE terms USING fts5(body);
                """
            )
            conn.close()

            lib = Library(db_path)
            pages = [
                ("第 1 页", "目录\n1. 概述.......... 2\n2. 维护.......... 3\n2.1 冬季防冻.......... 3\n3. 规格.......... 5\n4. 安全.......... 6"),
                ("第 2 页", "尊敬的用户，感谢您选择本公司产品。重要事项：危险、警告、注意。"),
                ("第 3 页", "2.1 冬季防冻\n环境低于零度停机时请做好防冻。"),
                ("第 4 页", "长期停运无法供电时，务必彻底放空盘管和水路存水，防止冻坏。"),
                ("第 5 页", "3. 规格\n额定电压 380V。"),
                ("第 6 页", "4. 安全\n请由专业电工操作。"),
                ("第 7 页", "5. 附件\n标准配件说明。"),
                ("第 8 页", "6. 包装\n运输要求。"),
            ]
            lib.put(
                PUBLIC,
                "ahu.pdf",
                b"%PDF-1.4 dummy",
                title="日立 空调机组",
                kind="使用手册",
                scopes=["AHU-1"],
                dense=False,
                pages=pages,
            )

            # 第 4 页正文不含“冬季防冻”，但靠继承章节“2.1 冬季防冻”可被 BM25 搜到
            res = search(
                lib,
                PUBLIC,
                "AHU-1",
                lexical_query="冬季防冻 放空 存水",
                dense=False,
                rerank=False,
                limit=3,
            )
            locs = [h["loc"] for h in res["hits"]]
            self.assertNotIn("第 1 页", locs)
            self.assertIn("第 4 页", locs)
            p4 = next(h for h in res["hits"] if h["loc"] == "第 4 页")
            self.assertTrue(p4["text"].startswith("【所属章节：2.1 冬季防冻】"))

            # 若只命中第 3 页，expand_continuations 应靠同章节元数据自动补入第 4 页
            p3_only = [h for h in res["hits"] if h["loc"] == "第 3 页"]
            if p3_only:
                expanded = expand_continuations(lib, p3_only, top_k=2, max_extra=2)
                self.assertIn("第 4 页", [h["loc"] for h in expanded])


if __name__ == "__main__":
    unittest.main()
