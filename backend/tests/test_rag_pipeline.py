# backend/tests/test_rag_pipeline.py
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from ragkit import context, pipeline, rerank
from ragkit.store import Library


def _init_db(path: Path):
    db = sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE files(id INTEGER PRIMARY KEY, owner TEXT, series TEXT, revision INTEGER,
      name TEXT, title TEXT, kind TEXT, scopes TEXT, attributes TEXT, sha TEXT, raw TEXT, created TEXT);
    CREATE TABLE chunks(id INTEGER PRIMARY KEY, file_id INTEGER, loc TEXT, text TEXT,
      vector BLOB, encoder TEXT);
    CREATE VIRTUAL TABLE terms USING fts5(body, tokenize='unicode61');
    """)


class _FakeEmbedding:
    MODEL = "fake-model"

    @staticmethod
    def similarities(query, vectors):
        import numpy
        return numpy.array([0.9 for _ in vectors], dtype="float32")


class TestRagPipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "lib.db"
        db = sqlite3.connect(self.path)
        db.executescript("""
        CREATE TABLE files(id INTEGER PRIMARY KEY, owner TEXT, series TEXT, revision INTEGER,
          name TEXT, title TEXT, kind TEXT, scopes TEXT, attributes TEXT, sha TEXT, raw TEXT, created TEXT);
        CREATE TABLE chunks(id INTEGER PRIMARY KEY, file_id INTEGER, loc TEXT, text TEXT,
          vector BLOB, encoder TEXT);
        CREATE VIRTUAL TABLE terms USING fts5(body, tokenize='unicode61');
        """)
        db.execute("CREATE TABLE _latest(id INTEGER)")
        db.execute("INSERT INTO files VALUES(1,'u','s',1,'a','手册A','manual','[\"p\"]','{}','','','')")
        db.execute("INSERT INTO files VALUES(2,'u','s',1,'b','手册B','manual','[\"p\"]','{}','','','')")
        db.execute("INSERT INTO files VALUES(3,'u','s',1,'c','手册C','manual','[\"x\"]','{}','','','')")
        db.executemany(
            "INSERT INTO chunks VALUES(?,?,?,?,?,?)",
            [(1, 1, "第1页", "退款流程说明", b"\x00" * 8, "fake-model"),
             (2, 1, "第1页", "说明退款流程需审核", b"\x00" * 8, "fake-model"),
             (3, 2, "第1页", "退款流程", b"\x00" * 8, "fake-model"),
             (4, 3, "第1页", "退款流程秘密", b"\x00" * 8, "fake-model")],
        )
        db.executemany(
            "INSERT INTO terms(rowid, body) VALUES(?,?)",
            [(1, "退款 流程 说明"), (2, "退款 流程 审核"), (3, "退款 流程"), (4, "退款 流程 秘密")],
        )
        db.commit()
        db.close()
        self.lib = Library(self.path)
        self._orig = Library.catalog
        self.lib.catalog = lambda owner: [
            {"id": 1, "name": "a", "title": "手册A", "kind": "manual", "revision": 1,
             "scopes": ["p"], "attributes": "{}", "created": "", "sha": ""},
            {"id": 2, "name": "b", "title": "手册B", "kind": "manual", "revision": 1,
             "scopes": ["p"], "attributes": "{}", "created": "", "sha": ""},
            {"id": 3, "name": "c", "title": "手册C", "kind": "manual", "revision": 1,
             "scopes": ["x"], "attributes": "{}", "created": "", "sha": ""},
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def test_rrf(self):
        r = pipeline._rrf([[1, 2], [2, 3]])
        self.assertAlmostEqual(dict(r)[2], 1 / 62 + 1 / 61)
        self.assertAlmostEqual(dict(r)[1], 1 / 61)
        self.assertAlmostEqual(dict(r)[3], 1 / 62)
        self.assertEqual([c for c, _ in r], [2, 1, 3])
        r2 = pipeline._rrf([[5], [5]])
        self.assertAlmostEqual(dict(r2)[5], 2 / 61)
        r3 = pipeline._rrf([[1], [1], [1]])
        self.assertEqual([c for c, _ in r3], [1])

    def test_bm25_only(self):
        res = pipeline.search(self.lib, "u", "p", lexical_query="退款 流程",
                              dense=False, rerank=False, limit=3)
        self.assertEqual(res["mode"], "bm25")
        self.assertFalse(res["reranked"])
        self.assertIsNone(res["confidence"])
        self.assertTrue(res["hits"])
        h = res["hits"][0]
        for k in ("id", "file_id", "loc", "text", "title", "kind", "revision"):
            self.assertIn(k, h)

    def test_rerank_reorders_and_confidence(self):
        # BM25 order is [3(B), 1(A), 2(A)]; scores put A's chunk 2 on top.
        with patch("ragkit.rerank.scores", return_value=[0.1, 0.8, 0.9]) as m:
            res = pipeline.search(self.lib, "u", "p", lexical_query="退款 流程",
                                  dense=False, limit=3)
        self.assertTrue(res["reranked"])
        self.assertEqual(res["hits"][0]["file_id"], 1)
        self.assertEqual(res["hits"][0]["id"], 2)
        self.assertAlmostEqual(res["confidence"], 0.9, places=6)
        called = m.call_args[0]
        texts = called[1]
        self.assertEqual(len(texts), 3)
        self.assertTrue(any("手册A" in t and "退款流程说明" in t for t in texts))

    def test_group_score_orders_pages_by_top_two(self):
        # B is first in BM25 (0.8), but A has two contributing chunks (0.7+0.5).
        with patch("ragkit.rerank.scores", return_value=[0.8, 0.7, 0.5]):
            res = pipeline.search(self.lib, "u", "p", lexical_query="退款 流程",
                                  dense=False, limit=3)
        groups = res["hits"]
        self.assertEqual(groups[0]["file_id"], 1)
        self.assertAlmostEqual(groups[0]["group_score"], 1.2)
        self.assertAlmostEqual(groups[1]["group_score"], 0.8)
        self.assertAlmostEqual(res["confidence"], 0.8)

    def test_rerank_failure_falls_back(self):
        with patch("ragkit.rerank.scores", side_effect=RuntimeError("boom")):
            res = pipeline.search(self.lib, "u", "p", lexical_query="退款 流程",
                                  dense=False, limit=3)
        self.assertFalse(res["reranked"])
        self.assertIsNone(res["confidence"])
        self.assertTrue(res["hits"])

    def test_context_merge_and_dedupe(self):
        self.assertEqual(context.merge_texts(["abcde", "defg"]), "abcde\nfg")
        hits = [
            {"id": 2, "file_id": 1, "loc": "第1页", "text": "说明退款流程需审核",
             "title": "手册A", "kind": "manual", "revision": 1, "rerank_score": 0.7},
            {"id": 1, "file_id": 1, "loc": "第1页", "text": "退款流程说明",
             "title": "手册A", "kind": "manual", "revision": 1, "rerank_score": 0.9},
            {"id": 3, "file_id": 2, "loc": "第1页", "text": "退款流程",
             "title": "手册B", "kind": "manual", "revision": 1},
        ]
        groups = context.build_context(self.lib, hits, limit=1)
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g["chunk_ids"], [1, 2])
        self.assertTrue(g["expanded"])
        self.assertEqual(g["text"], "退款流程说明\n退款流程需审核")
        self.assertEqual(g["id"], 2)
        all_groups = context.build_context(self.lib, hits, limit=3)
        self.assertEqual(len(all_groups), 2)
        self.assertNotEqual(all_groups[0]["file_id"], all_groups[1]["file_id"])

    def test_filters_and_scope_isolation(self):
        res = pipeline.search(self.lib, "u", "p", lexical_query="退款 流程",
                              dense=False, rerank=False, kinds=["manual"],
                              file_ids=[2], limit=5)
        ids = {h["file_id"] for h in res["hits"]}
        self.assertEqual(ids, {2})
        res2 = pipeline.search(self.lib, "u", "p", lexical_query="退款 流程",
                               dense=False, rerank=False, limit=5)
        self.assertNotIn(3, {h["file_id"] for h in res2["hits"]})

    def test_dense_disabled_and_empty(self):
        with patch("ragkit.pipeline.embedding.similarities") as sim:
            res = pipeline.search(self.lib, "u", "p", lexical_query="退款",
                                  dense=False, rerank=False)
            sim.assert_not_called()
        self.assertEqual(res["mode"], "bm25")
        with patch("ragkit.pipeline.embedding.MODEL", "fake-model"), patch(
            "ragkit.pipeline.embedding.similarities",
            return_value=np.array([0.9, 0.8, 0.7], dtype="float32"),
        ) as sim2:
            res2 = pipeline.search(self.lib, "u", "p", lexical_query="不存在的词",
                                   semantic_query="x", rerank=False, limit=3)
        self.assertEqual(res2["mode"], "hybrid")
        self.assertEqual(res2["trace"]["dense"], 3)
        sim2.assert_called_once()
        with patch("ragkit.pipeline.embedding.MODEL", "fake-model"), patch(
            "ragkit.pipeline.embedding.similarities", side_effect=OSError("no model")
        ):
            fallback = pipeline.search(self.lib, "u", "p", lexical_query="退款 流程",
                                       dense=True, rerank=False)
        self.assertEqual(fallback["mode"], "bm25-fallback")
        self.assertTrue(fallback["hits"])
        empty = pipeline.search(self.lib, "u", "nope", lexical_query="退款",
                                dense=False, rerank=False)
        self.assertEqual(empty["mode"], "empty")
        self.assertEqual(empty["hits"], [])

    def test_expand_continuations_pulls_next_numbered_page(self):
        db = sqlite3.connect(self.path)
        db.execute(
            "INSERT INTO files VALUES(4,'u','s4',1,'m.pdf','长手册','使用手册','[\"T1\"]','{}','','','')"
        )
        db.executemany(
            "INSERT INTO chunks(id, file_id, loc, text, vector, encoder) VALUES(?,?,?,?,?,?)",
            [
                (10, 4, "第 20 页", "每天使用后\n1. 排空污水箱。\n2. 清洗清水箱。", None, None),
                (11, 4, "第 21 页", "维护\n21 Model\n3. 用湿布擦拭机器外表面。", None, None),
            ],
        )
        db.commit()
        db.close()
        groups = [
            {
                "id": 10,
                "file_id": 4,
                "loc": "第 20 页",
                "text": "每天使用后\n1. 排空污水箱。\n2. 清洗清水箱。",
                "title": "长手册",
                "kind": "使用手册",
                "revision": 1,
                "chunk_ids": [10],
                "expanded": False,
                "rerank_score": 0.99,
            }
        ]
        out = context.expand_continuations(self.lib, groups, top_k=2, max_extra=1)
        self.assertEqual([g["loc"] for g in out], ["第 20 页", "第 21 页"])
        self.assertIn("湿布擦拭", out[1]["text"])


if __name__ == "__main__":
    unittest.main()
