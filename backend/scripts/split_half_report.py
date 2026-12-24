"""对比两次盲测在【前 50 题开发诊断区】vs【后 50 题封存终考区】上的指标变化，验证是否真泛化、无过拟合。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.eval_golden import aggregate_metrics, load_jsonl_by_id  # noqa: E402


def _id_num(cid: str) -> int:
    return int(cid.rsplit("-", 1)[-1])


def _fmt_pair(before, after, *, pct: bool = True) -> str:
    if before is None or after is None:
        return "    N/A"
    diff = after - before
    if pct:
        return f"{before * 100:5.1f}% -> {after * 100:5.1f}% ({diff * 100:+5.1f}%)"
    return f"{before:5.2f}  -> {after:5.2f}  ({diff:+5.2f})"


def main() -> None:
    parser = argparse.ArgumentParser(description="对半封存验证报表（前50诊断区 vs 后50封存终考区）")
    parser.add_argument("--before", type=Path, required=True, help="改动前实验目录（含 scored.jsonl）")
    parser.add_argument("--after", type=Path, required=True, help="改动后实验目录（含 scored.jsonl）")
    parser.add_argument("--split", type=int, default=50, help="分界题号（默认 50，即 1..50 vs 51..100）")
    args = parser.parse_args()

    b_rows = list(load_jsonl_by_id(args.before / "scored.jsonl").values())
    a_rows = list(load_jsonl_by_id(args.after / "scored.jsonl").values())

    buckets = [
        (f"前 {args.split} 题（已诊断区：1~{args.split}）", lambda r: _id_num(r["id"]) <= args.split),
        (f"后 {len(a_rows) - args.split} 题（封存终考区：{args.split + 1}~{len(a_rows)}）", lambda r: _id_num(r["id"]) > args.split),
        (f"全部 {len(a_rows)} 题（总计）", lambda r: True),
    ]

    print("=" * 90)
    print(f"对半封存防过拟合对比：{args.before.name}  VS  {args.after.name}")
    print("=" * 90)
    metrics = [
        ("型号门禁拦截 Choose", "choose_rate", True),
        ("文档命中率 DocHit", "doc_hit", True),
        ("证据覆盖率 EvRec", "evidence_recall", True),
        ("忠实度 Faithfulness", "faithfulness", True),
        ("要点覆盖 KPRecall", "key_point_recall", True),
        ("行为达标 BehaviorPass", "behavior_pass_rate", True),
        ("综合正确性 Correctness", "correctness_5", False),
    ]
    for label, pred in buckets:
        bm = aggregate_metrics([r for r in b_rows if pred(r)])
        am = aggregate_metrics([r for r in a_rows if pred(r)])
        print(f"\n【{label}】 (N={am['count']})")
        for title, key, pct in metrics:
            print(f"  {title:<22}: {_fmt_pair(bm.get(key), am.get(key), pct=pct)}")
    print("\n" + "=" * 90)


if __name__ == "__main__":
    main()
