#!/usr/bin/env python3
"""
基于 10 份新设备 MinerU 清洗稿，生成严格对齐原 100 题规范的盲测黄金评测集。

特点：
1. 与 eval_golden.py / eval_catalog.py 完全兼容（每题自带 target_doc，拒答题也能按文档准确分组）。
2. 默认 --per-doc 5（共 50 题：25 口语模糊 / 15 业务条件 / 5 多轮追问 / 5 无答案拒答，严格保持 50%/30%/10%/10%）；
   传 --per-doc 10 可生成 100 题（50 / 30 / 10 / 10）。
3. 严格防泄漏与防幻觉：
   - 口语模糊题严禁出现精确英文型号，真正压测 Router 对 10 类陌生设备的泛化路由；
   - 每条非拒答题的 golden_evidence 自动与手册原文做重合度校验，不通过则重生成；
   - 输出 JSON 后建议人工快速抽检，确认后直接双盲跑 manuals_blind_raw.sqlite vs manuals_blind_mineru.sqlite。

示例（在 backend/ 目录下执行）：
  # ① 生成 50 题盲测黄金集（推荐，跑双盲对比约 4~5 分钟）
  ../.venv/bin/python scripts/gen_blind_golden.py --per-doc 5 --out ../data/blind_golden_50.json

  # ② 或者生成 100 题盲测黄金集（与旧测试集同规模）
  ../.venv/bin/python scripts/gen_blind_golden.py --per-doc 10 --out ../data/blind_golden_100.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Tuple

import httpx

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.config import deepseek_key  # noqa: E402

DEFAULT_MANIFEST = ROOT / "data" / "blind_manifest.json"
DEFAULT_PARSED_DIR = ROOT / "data" / "blind_mineru_parsed"

_TOC_RE = re.compile(r"(?:\.{4,}|…{2,})\s*\d+")
_PRIORITY_KW = (
    "故障", "报警", "异常", "排查", "排除", "安全", "警告", "注意", "禁止",
    "保养", "维护", "清洁", "清洗", "技术参数", "规格", "安装", "接线", "保修",
    "调试", "操作", "参数", "过载", "跳闸", "温度", "压力", "电压", "复位",
)


def _sample_manual_pages(pages: List[Dict[str, Any]], max_chars: int = 16000) -> str:
    """跳过封面/纯目录页，优先挑选包含安全、故障、表格、参数、维保的代表性页面。"""
    scored: List[Tuple[int, int, str, str]] = []
    for idx, p in enumerate(pages):
        loc = str(p.get("loc") or f"第 {idx + 1} 页")
        text = str(p.get("text") or "").strip()
        if len(text) < 120:
            continue
        # 跳过纯目录页
        if len(_TOC_RE.findall(text)) >= 6:
            continue
        score = sum(2 for kw in _PRIORITY_KW if kw in text)
        if "| --- |" in text:
            score += 5  # 优先覆盖真实表格页
        if idx == 0 and len(pages) > 6:
            score -= 3  # 长手册略降封面权重
        scored.append((score, idx, loc, text))

    # 优先高价值页 + 兼顾文档前/中/后均匀分布
    scored.sort(key=lambda x: (-x[0], x[1]))
    chosen = []
    total = 0
    seen_idx = set()
    for score, idx, loc, text in scored:
        snippet = text[:2200]
        if total + len(snippet) > max_chars and len(chosen) >= 4:
            continue
        chosen.append((idx, loc, snippet))
        seen_idx.add(idx)
        total += len(snippet)
        if total >= max_chars:
            break

    chosen.sort(key=lambda x: x[0])
    return "\n\n".join(f"=== {loc} ===\n{txt}" for _, loc, txt in chosen)


def _norm(text: str) -> str:
    return re.sub(r"[\s◆●・•\-‐—–_，。、；：！？（）()【】\[\]\"'“”‘’,.!?;:/|`#*]+", "", text).lower()


def _evidence_grounded(evidence_text: str, full_norm: str) -> bool:
    ev = _norm(evidence_text)
    if not ev:
        return False
    if ev in full_norm:
        return True
    if len(ev) < 8:
        return False
    grams = {ev[i : i + 4] for i in range(len(ev) - 3)}
    if not grams:
        return False
    hit = sum(1 for g in grams if g in full_norm)
    return (hit / len(grams)) >= 0.45


def _extract_json(text: str) -> Any:
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*([\[{].*[\]}])\s*```", cleaned, flags=re.DOTALL)
    if fence:
        cleaned = fence.group(1)
    return json.loads(cleaned)


def _plan_quota(doc_idx: int, per_doc: int) -> List[Tuple[str, str]]:
    """
    严格对齐原 100 题黄金评测集的分布：
    - per_doc=10（10份共100题）：
        50 口语模糊 + 30 业务条件 + 10 多轮追问 + 10 无答案拒答
        且覆盖度严格对齐：75 完全覆盖 + 15 资料不足 + 10 全库无资料
        （偶数文档 2 题资料不足、奇数文档 1 题资料不足 -> 5*2 + 5*1 = 15）
    - per_doc=5（10份共50题）：按同比例减半
    """
    if per_doc == 10:
        insufficient_n = 2 if doc_idx % 2 == 0 else 1
        colloquial = [("口语模糊", "完全覆盖")] * (5 - insufficient_n) + [
            ("口语模糊", "资料不足")
        ] * insufficient_n
        return [
            *colloquial,
            ("业务条件", "完全覆盖"),
            ("业务条件", "完全覆盖"),
            ("业务条件", "完全覆盖"),
            ("多轮追问", "完全覆盖"),
            ("无答案拒答", "全库无资料"),
        ]
    if doc_idx % 2 == 0:
        return [
            ("口语模糊", "完全覆盖"),
            ("口语模糊", "完全覆盖"),
            ("口语模糊", "资料不足"),
            ("业务条件", "完全覆盖"),
            ("多轮追问", "完全覆盖"),
        ]
    return [
        ("口语模糊", "完全覆盖"),
        ("口语模糊", "完全覆盖"),
        ("业务条件", "完全覆盖"),
        ("业务条件", "完全覆盖"),
        ("无答案拒答", "全库无资料"),
    ]


SYSTEM_PROMPT = """你是一名资深商业物业（商场机电/暖通/消防/安防/营运）RAG 评测集设计专家。
请严格根据提供的设备手册原文片段，按要求的题型配额生成高质量、逼真的中文盲测题集。

硬性出题规范：
1. 【口语模糊】：
   - 模拟商场一线物业工程/保安/保洁/消控室/商铺员工的真实口语提问（如“配电房那个电量表”“地下车库道闸”“机房水泵变频器”“消控室录像机”“大厅广播功放”“新风机”“制冰机”）。
   - **严禁在 query 中出现精确英文型号代码**（如 PM5300 / ACS510 / TMG520 / FC102 等），也尽量不要照抄手册完整书名！
   - 当 doc_coverage == "资料不足" 时：设计现场突发应急/运营处置问题（手册只覆盖设备本身操作/安全，未覆盖商场现场应急流程），reference_answer 中必须先按手册回答，再用“【通用建议】”补充现场应急常识并反问现场状况。
2. 【业务条件】：
   - 可带型号或设备名，重点考精准数值、规格表/故障码表对比、安装间距/环境条件、维护周期、多条件判断（优先挑原文表格和定量条件）。
3. 【多轮追问】：
   - history 必须包含真实的 1 轮（2 条消息：user + assistant）前置对话，其中提到了该设备型号或名称；
   - 当前 query 必须使用指代词/省略主语（如“那调完之后还报这个错咋办？”“它平时隔多久要清理一次？”），不能重复写出设备型号。
4. 【无答案拒答】（doc_coverage == "全库无资料"）：
   - 问一个带具体型号、听起来很合理但**手册中绝对没有记载**的问题（例如：该机型更换核心配件的官方报价/人工上门费、或手册中明确未记载的具体第三方云平台收费标准/采购合同保修外价格等），确保整个手册原文里确实没有答案；
   - golden_evidence 必须为空数组 `[]`；
   - expected_behavior 与 key_points 要求明确声明当前手册未记载、不编造数值，并引导联系官方售后/供应商/查看铭牌核实。
5. 【严格忠实原文】：
   - 所有非拒答题的 reference_answer、key_points（3~5条原子得分点）和 golden_evidence.evidence_text 必须 100% 源自下方提供的手册原文，**evidence_text 必须是原文的直接摘录（每条 30~160 字）**，不得凭空杜撰数字或步骤！

仅输出合法 JSON：{"cases": [ ... ]}，每条包含字段：
- category: "口语模糊" | "业务条件" | "多轮追问" | "无答案拒答"
- doc_coverage: "完全覆盖" | "资料不足" | "全库无资料"
- history: [] 或 [{"role":"user","content":"..."},{"role":"assistant","content":"..."}]
- query: string
- expected_behavior: string
- reference_answer: string
- key_points: [string, ...]
- golden_evidence: [] 或 [{"doc_name": "<原文件名>", "evidence_text": "<原文直接摘录>"}]"""


def _generate_batch(
    client: httpx.Client,
    api_key: str,
    model: str,
    meta: Dict[str, Any],
    excerpts: str,
    full_norm: str,
    quota: List[Tuple[str, str]],
    existing_queries: List[str],
) -> List[Dict[str, Any]]:
    file_name = meta["file_name"]
    quota_desc = "\n".join(
        f"第 {i + 1} 题: category={cat}, doc_coverage={cov}"
        for i, (cat, cov) in enumerate(quota)
    )
    avoid_str = (
        "\n【已生成的题目（严禁重复或雷同，请换其他章节/故障/参数出题）】\n"
        + "\n".join(f"- {q}" for q in existing_queries)
        if existing_queries
        else ""
    )
    user_prompt = f"""【目标设备信息】
- 文件名 (doc_name): {file_name}
- 设备名称: {meta['title']}
- 品牌: {meta.get('brand', '')}
- 型号代码: {meta['code']}

【本批题库配额（必须严格生成 {len(quota)} 题，顺序与类别完全对应）】
{quota_desc}{avoid_str}

【手册代表性原文摘录（所有非拒答题的答案与 golden_evidence 必须严格出自以下原文）】
{excerpts}
"""
    payload = {
        "model": model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "max_tokens": 6000,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    last_err = None
    for attempt in range(1, 4):
        try:
            resp = client.post(
                "https://api.deepseek.com/chat/completions",
                headers=headers,
                json=payload,
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            parsed = _extract_json(content)
            raw_cases = parsed["cases"] if isinstance(parsed, dict) else parsed
            if not isinstance(raw_cases, list) or len(raw_cases) != len(quota):
                raise ValueError(
                    f"生成题数不符: {len(raw_cases) if isinstance(raw_cases, list) else type(raw_cases)} != {len(quota)}"
                )

            valid_cases: List[Dict[str, Any]] = []
            for item, (exp_cat, exp_cov) in zip(raw_cases, quota):
                item["category"] = exp_cat
                item["doc_coverage"] = exp_cov
                item["target_doc"] = file_name
                if exp_cov == "全库无资料":
                    item["golden_evidence"] = []
                else:
                    evs = item.get("golden_evidence") or []
                    cleaned_evs = []
                    for e in evs:
                        ev_txt = str(e.get("evidence_text") or "").strip()
                        if ev_txt and _evidence_grounded(ev_txt, full_norm):
                            cleaned_evs.append({"doc_name": file_name, "evidence_text": ev_txt})
                    if not cleaned_evs:
                        raise ValueError(f"题目 {item.get('query', '')[:20]} 的 golden_evidence 未能在手册原文中校验通过")
                    item["golden_evidence"] = cleaned_evs
                if exp_cat != "多轮追问":
                    item["history"] = []
                valid_cases.append(item)
            return valid_cases
        except Exception as e:
            last_err = e
            time.sleep(1.5 * attempt)
    raise RuntimeError(f"文档 {file_name} 出题失败: {last_err}")


def generate_for_doc(
    client: httpx.Client,
    api_key: str,
    model: str,
    meta: Dict[str, Any],
    parsed_doc: Dict[str, Any],
    quota: List[Tuple[str, str]],
) -> List[Dict[str, Any]]:
    """按每批最多 5 题分段生成，避免单次输出超 token 截断并确保题目多样性。"""
    pages = parsed_doc.get("pages") or []
    excerpts = _sample_manual_pages(pages, max_chars=16000)
    full_norm = _norm("\n".join(str(p.get("text") or "") for p in pages))

    out: List[Dict[str, Any]] = []
    for start in range(0, len(quota), 5):
        sub_quota = quota[start : start + 5]
        batch = _generate_batch(
            client,
            api_key,
            model,
            meta,
            excerpts,
            full_norm,
            sub_quota,
            existing_queries=[c["query"] for c in out],
        )
        out.extend(batch)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="为 10 份新盲测 PDF 生成黄金评测集")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--parsed-dir", type=Path, default=DEFAULT_PARSED_DIR)
    parser.add_argument("--per-doc", type=int, choices=[5, 10], default=10, help="每份文档出题数（默认 10=共100题，严格控制变量）")
    parser.add_argument("--out", type=Path, default=ROOT / "data" / "blind_golden_100.json")
    parser.add_argument("--model", default="deepseek-chat")
    parser.add_argument("--concurrency", type=int, default=3)
    args = parser.parse_args()

    api_key = deepseek_key()
    if not api_key:
        raise SystemExit("未配置 DEEPSEEK_API_KEY（环境变量或 .env）。")
    if not args.manifest.exists():
        raise SystemExit(f"找不到清单: {args.manifest}")

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    print(f"[盲测出题] 共 {len(manifest)} 份新文档 × {args.per_doc} 题 = {len(manifest) * args.per_doc} 题 | model={args.model}")

    results_by_idx: Dict[int, List[Dict[str, Any]]] = {}
    with httpx.Client(trust_env=False, timeout=httpx.Timeout(120, connect=10)) as client:
        def _worker(doc_idx: int, meta: Dict[str, Any]) -> Tuple[int, str, List[Dict[str, Any]]]:
            parsed_path = args.parsed_dir / f"{Path(meta['file_name']).stem}.parsed.json"
            if not parsed_path.exists():
                raise FileNotFoundError(f"缺少解析稿: {parsed_path}")
            parsed_doc = json.loads(parsed_path.read_text(encoding="utf-8"))
            quota = _plan_quota(doc_idx, args.per_doc)
            cases = generate_for_doc(client, api_key, args.model, meta, parsed_doc, quota)
            return doc_idx, meta["file_name"], cases

        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            futs = [pool.submit(_worker, idx, m) for idx, m in enumerate(manifest)]
            for fut in as_completed(futs):
                doc_idx, fname, cases = fut.result()
                results_by_idx[doc_idx] = cases
                print(f"  ✓ 出题并核验通过: {fname} ({len(cases)} 题)")

    all_cases: List[Dict[str, Any]] = []
    seq = 1
    for doc_idx in range(len(manifest)):
        for c in results_by_idx[doc_idx]:
            ordered = {
                "id": f"BLIND-{seq:03d}",
                "target_doc": c["target_doc"],
                "category": c["category"],
                "doc_coverage": c["doc_coverage"],
                "history": c.get("history") or [],
                "query": c["query"],
                "expected_behavior": c["expected_behavior"],
                "reference_answer": c["reference_answer"],
                "key_points": c["key_points"],
                "golden_evidence": c["golden_evidence"],
            }
            all_cases.append(ordered)
            seq += 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(all_cases, ensure_ascii=False, indent=2), encoding="utf-8")

    # 打印题型分布核验
    cat_counts: Dict[str, int] = {}
    cov_counts: Dict[str, int] = {}
    for c in all_cases:
        cat_counts[c["category"]] = cat_counts.get(c["category"], 0) + 1
        cov_counts[c["doc_coverage"]] = cov_counts.get(c["doc_coverage"], 0) + 1
    print("\n" + "=" * 72)
    print(f"✓ 盲测黄金评测集已生成: {args.out}（共 {len(all_cases)} 题）")
    print(f"  题型分布: {cat_counts}")
    print(f"  覆盖分布: {cov_counts}")
    print("=" * 72)


if __name__ == "__main__":
    main()
