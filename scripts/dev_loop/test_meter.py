import json
import tempfile
import unittest
from pathlib import Path

from meter import build, render, _sum_usage


def ev(payload):
    return json.dumps({"type": "event_msg", "payload": payload})


def tc(i, o, t, c=None):
    u = {"input_tokens": i, "output_tokens": o, "total_tokens": t}
    if c is not None:
        u["cached_input_tokens"] = c
    return ev({"type": "token_count", "info": {"total_token_usage": u}})


class MeterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, lines):
        p = Path(self.tmp.name) / "s.jsonl"
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p

    def test_final_diff_and_cache(self):
        p = self.write(
            [
                tc(10, 2, 12, 4),
                ev({"type": "task_started", "turn_id": "t1"}),
                tc(30, 5, 35, 9),
                ev({"type": "task_complete", "turn_id": "t1"}),
            ]
        )
        r = build(p, "t1", [])
        self.assertEqual(r["state"], "final")
        self.assertEqual(
            r["codex"], {"input": 20, "output": 3, "total": 23, "cached": 5, "net": 18}
        )

    def test_baseline_and_next_turn_cutoff(self):
        p = self.write(
            [
                ev({"type": "task_started", "turn_id": "t0"}),
                tc(100, 10, 110, 50),
                ev({"type": "task_complete", "turn_id": "t0"}),
                ev({"type": "task_started", "turn_id": "t1"}),
                tc(120, 12, 132, 55),
                ev({"type": "task_started", "turn_id": "t2"}),
                tc(999, 99, 1098, 0),
            ]
        )
        r = build(p, "t1", [])
        self.assertEqual(r["state"], "preview")
        self.assertEqual(r["codex"]["total"], 22)
        self.assertEqual(r["codex"]["net"], 17)

    def test_first_turn_zero_baseline(self):
        p = self.write(
            [
                ev({"type": "task_started", "turn_id": "t1"}),
                tc(5, 1, 6, 2),
                ev({"type": "task_complete", "turn_id": "t1"}),
            ]
        )
        r = build(p, "t1", [])
        self.assertEqual(r["codex"]["total"], 6)
        self.assertEqual(r["codex"]["cached"], 2)

    def test_aborted_and_missing(self):
        p = self.write(
            [
                ev({"type": "task_started", "turn_id": "t1"}),
                tc(5, 1, 6, 2),
                ev({"type": "turn_aborted", "turn_id": "t1"}),
            ]
        )
        self.assertEqual(build(p, "t1", [])["state"], "aborted")
        self.assertEqual(
            build(Path(self.tmp.name) / "none.jsonl", "t1", [])["state"], "unknown"
        )
        self.assertEqual(build(None, "t1", [])["state"], "unknown")

    def test_no_reading_and_reset_unknown(self):
        p = self.write(
            [
                ev({"type": "task_started", "turn_id": "t1"}),
                ev({"type": "task_complete", "turn_id": "t1"}),
            ]
        )
        r = build(p, "t1", [])
        self.assertEqual(r["state"], "unknown")
        self.assertIsNone(r["codex"]["total"])
        p2 = self.write(
            [
                ev({"type": "task_started", "turn_id": "t1"}),
                tc(50, 5, 55, 10),
                tc(10, 1, 11, 2),
                ev({"type": "task_complete", "turn_id": "t1"}),
            ]
        )
        self.assertEqual(build(p2, "t1", [])["state"], "unknown")

    def test_null_info_and_missing_cache(self):
        p = self.write(
            [
                ev({"type": "task_started", "turn_id": "t1"}),
                ev({"type": "token_count", "info": None}),
                tc(10, 2, 12),
                tc(10, 2, 12),
                ev({"type": "task_complete", "turn_id": "t1"}),
            ]
        )
        r = build(p, "t1", [])
        self.assertEqual(r["codex"]["total"], 12)
        self.assertIsNone(r["codex"]["cached"])
        self.assertIsNone(r["codex"]["net"])

    def test_calls_dedupe_product_and_shares(self):
        calls = [
            {
                "id": "a",
                "kind": "dev",
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 2,
                    "total_tokens": 12,
                    "prompt_cache_hit_tokens": 4,
                },
            },
            {
                "id": "a",
                "kind": "dev",
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 2,
                    "total_tokens": 12,
                    "prompt_cache_hit_tokens": 4,
                },
            },
            {
                "id": "b",
                "kind": "product",
                "usage": {
                    "prompt_tokens": 5,
                    "completion_tokens": 1,
                    "total_tokens": 6,
                },
            },
            {
                "id": "c",
                "kind": "dev",
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 2,
                    "total_tokens": 12,
                    "prompt_tokens_details": {"cached_tokens": 2},
                },
            },
        ]
        p = self.write(
            [
                ev({"type": "task_started", "turn_id": "t1"}),
                tc(20, 4, 24, 6),
                ev({"type": "task_complete", "turn_id": "t1"}),
            ]
        )
        r = build(p, "t1", calls)
        self.assertEqual(r["deepseek"]["total"], 24)
        self.assertEqual(r["deepseek"]["cached"], 6)
        self.assertEqual(r["deepseek"]["net"], 18)
        self.assertEqual(r["product"]["total"], 6)
        self.assertEqual(r["shares"], {"codex": 50.0, "deepseek": 50.0})
        self.assertEqual(r["net_shares"], {"codex": 50.0, "deepseek": 50.0})

    def test_unknown_usage_and_empty(self):
        p = self.write(
            [
                ev({"type": "task_started", "turn_id": "t1"}),
                tc(20, 4, 24, 6),
                ev({"type": "task_complete", "turn_id": "t1"}),
            ]
        )
        r = build(p, "t1", [{"id": "x", "kind": "dev", "usage": None}])
        self.assertIsNone(r["deepseek"]["total"])
        self.assertIsNone(r["shares"])
        r2 = build(p, "t1", [])
        self.assertEqual(r2["deepseek"]["total"], 0)
        self.assertEqual(r2["shares"], {"codex": 100.0, "deepseek": 0.0})

    def test_render(self):
        p = self.write(
            [
                ev({"type": "task_started", "turn_id": "t1"}),
                tc(20, 4, 24, 6),
                ev({"type": "task_complete", "turn_id": "t1"}),
            ]
        )
        text = render(build(p, "t1", []))
        self.assertIn("Codex", text)
        self.assertIn("产品", text)
        self.assertIn("非费用", text)
        self.assertIn("完成", text)

    def test_usage_null_after_partial(self):
        calls = [
            {"id": "a", "kind": "dev", "usage": {"total_tokens": 10}},
            {
                "id": "b",
                "kind": "dev",
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 5,
                    "total_tokens": 8,
                },
            },
        ]
        r = _sum_usage(calls, "dev")
        self.assertIsNone(r["input"])
        self.assertIsNone(r["output"])
        self.assertEqual(r["total"], 18)
        self.assertIsNone(r["net"])

    def test_cache_exceeds_total_makes_cache_and_net_unknown(self):
        r = _sum_usage(
            [
                {
                    "id": "a",
                    "kind": "dev",
                    "usage": {
                        "prompt_tokens": 5,
                        "completion_tokens": 0,
                        "total_tokens": 5,
                        "prompt_cache_hit_tokens": 9,
                    },
                }
            ],
            "dev",
        )
        self.assertIsNone(r["cached"])
        self.assertEqual(r["input"], 5)
        self.assertIsNone(r["net"])

    def test_mixed_cache_fields_and_unknown_when_any_missing(self):
        calls = [
            {
                "id": "a",
                "kind": "dev",
                "usage": {
                    "prompt_tokens": 4,
                    "completion_tokens": 1,
                    "total_tokens": 5,
                    "prompt_cache_hit_tokens": 2,
                },
            },
            {
                "id": "b",
                "kind": "dev",
                "usage": {
                    "prompt_tokens": 6,
                    "completion_tokens": 1,
                    "total_tokens": 7,
                    "prompt_tokens_details": {"cached_tokens": 3},
                },
            },
        ]
        r = _sum_usage(calls, "dev")
        self.assertEqual(r["cached"], 5)
        self.assertEqual(r["net"], 7)
        calls[1]["usage"].pop("prompt_tokens_details")
        self.assertIsNone(_sum_usage(calls, "dev")["cached"])

    def test_non_kind_dup_ids_do_not_block_kind(self):
        calls = [
            {
                "id": "a",
                "kind": "product",
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                    "prompt_cache_hit_tokens": 0,
                },
            },
            {
                "id": "a",
                "kind": "dev",
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 2,
                    "total_tokens": 5,
                    "prompt_cache_hit_tokens": 1,
                },
            },
            {
                "id": "a",
                "kind": "dev",
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 2,
                    "total_tokens": 5,
                    "prompt_cache_hit_tokens": 1,
                },
            },
        ]
        r = _sum_usage(calls, "dev")
        self.assertEqual(r["total"], 5)
        self.assertEqual(r["input"], 3)
        self.assertEqual(r["cached"], 1)
        self.assertEqual(r["net"], 4)

    def test_empty_and_missing_usage(self):
        self.assertEqual(
            _sum_usage([], "dev"),
            {"input": 0, "output": 0, "total": 0, "cached": 0, "net": 0},
        )
        r = _sum_usage(
            [
                {
                    "id": "a",
                    "kind": "dev",
                    "usage": {
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                        "total_tokens": 2,
                        "prompt_cache_hit_tokens": 0,
                    },
                },
                {"id": "b", "kind": "dev"},
            ],
            "dev",
        )
        self.assertEqual(
            r,
            {"input": None, "output": None, "total": None, "cached": None, "net": None},
        )


if __name__ == "__main__":
    unittest.main()
