#!/usr/bin/env python3
"""
维册（commercial-property）黄金评测集自动化评测脚本

直接对接项目内的 `app.equipment.ask` 与 `ragkit.store.Library`，默认复用 `.env` 中的 `DEEPSEEK_API_KEY`。
支持：
1. 自动扫描 `data/` 下的黄金测试集 JSON/JSONL，并支持 `--doc09` 一键试跑资料09 的 10 条（CASE-081 ~ CASE-090）。
2. 自动探测 `manuals.sqlite` 中资料09 所在的 owner（兼容 CLI 的 @reference 与网页上传的 Cookie 工作区）；
   若库中尚未导入资料09 PDF，支持 `--auto-import` 导入到独立评测库（不污染主库）。
3. 推理（run）与算分（score）解耦落盘 JSONL，支持断点续跑、版本 Diff、Excel 错题复盘表。
4. 同时诊断：型号门禁拦截率（state=choose）、证据门槛通过率（qa.assess）、检索层（Doc Hit / MRR / Evidence Recall）
   与生成层（Faithfulness / KeyPoint Recall / Behavior Pass / Correctness / Refusal Acc）。

常用命令（在 backend/ 目录下，激活 .venv 后执行）：
  # 1) 0 成本先看“原生端到端”的型号门禁、检索与证据门槛表现（资料09 的 10 条）
  python tests/eval_golden.py --exp v1_doc09_native --doc09 --skip-judge

  # 2) 开启真实 DeepSeek 生成 + LLM-as-a-Judge 全量打分（原生端到端）
  python tests/eval_golden.py --exp v1_doc09_native_live --doc09 --live

  # 3) 传入 --selected SC-386 跳过型号门禁，单独压测“检索 + 重排 + 生成”真实能力
  python tests/eval_golden.py --exp v1_doc09_selected_live --doc09 --live --selected SC-386

  # 4) 优化完 RAG 后再跑一版，自动与基线对比涨跌
  python tests/eval_golden.py --exp v2_doc09_opt --doc09 --live --selected SC-386 \\
      --compare ../evaluation/runs/v1_doc09_selected_live/summary.json
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.config import DATABASE, deepseek_key  # noqa: E402
from app.equipment import ask  # noqa: E402
from ragkit.store import Library, PUBLIC  # noqa: E402


# =============================================================================
# 1. 数据集发现、加载与筛选
# =============================================================================

def discover_dataset(explicit: Optional[Path]) -> Path:
    """若未传 --dataset，自动在 data/ 和 evaluation/ 下寻找包含 CASE-081 的测试集文件。"""
    if explicit is not None:
        if not explicit.exists():
            raise SystemExit(f"找不到指定的测试集文件: {explicit}")
        return explicit

    search_dirs = [ROOT / "data", ROOT / "evaluation"]
    candidates: List[Path] = []
    for base in search_dirs:
        if not base.exists():
            continue
        for ext in ("*.json", "*.jsonl"):
            for p in sorted(base.rglob(ext)):
                if "runs" in p.parts or p.name == "qa_log.jsonl":
                    continue
                try:
                    head = p.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if "CASE-081" in head and "golden_evidence" in head:
                    candidates.append(p)
    if not candidates:
        raise SystemExit(
            "未在 data/ 或 evaluation/ 下自动找到包含 CASE-081 的黄金测试集，"
            "请显式传入 --dataset /path/to/your_dataset.json"
        )
    if len(candidates) > 1:
        print(f"[提示] 发现多个候选测试集，默认选用第一个: {candidates[0]}")
    return candidates[0]


def load_dataset(path: Path) -> List[Dict[str, Any]]:
    text = path.read_text(encoding="utf-8").strip()
    if text.startswith("["):
        return json.loads(text)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _parse_case_num(case_id: str) -> Optional[int]:
    m = re.search(r"(\d+)$", case_id)
    return int(m.group(1)) if m else None


def filter_cases(
    cases: List[Dict[str, Any]],
    *,
    doc09: bool = False,
    start_id: Optional[int] = None,
    end_id: Optional[int] = None,
    ids: Optional[List[str]] = None,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    if doc09:
        start_id, end_id = 81, 90

    result = cases
    if ids:
        id_set = set(ids)
        result = [c for c in result if c["id"] in id_set]
    if start_id is not None or end_id is not None:
        filtered = []
        for c in result:
            num = _parse_case_num(c["id"])
            if num is None:
                continue
            if start_id is not None and num < start_id:
                continue
            if end_id is not None and num > end_id:
                continue
            filtered.append(c)
        result = filtered
    if limit is not None:
        result = result[:limit]
    return result


# =============================================================================
# 2. 资料库检查、owner 自动探测与可选隔离导入
# =============================================================================

def inspect_db_for_docs(db_path: Path, target_doc_names: List[str]) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """
    在 manuals.sqlite 中查找目标文档是否已入库，并返回对应的 owner（兼容 @reference 和浏览器 Cookie 工作区）。
    """
    if not db_path.exists():
        return None, []
    target_lower = {_norm_doc_name(n) for n in target_doc_names if n}
    matched: List[Dict[str, Any]] = []
    with closing(sqlite3.connect(db_path, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        try:
            rows = db.execute(
                "SELECT id, owner, name, title, kind, scopes, revision FROM files ORDER BY id DESC"
            ).fetchall()
        except sqlite3.OperationalError:
            return None, []
        for r in rows:
            fname = _norm_doc_name(r["name"])
            if not target_lower or fname in target_lower or any(t in fname or fname in t for t in target_lower):
                matched.append(dict(r))

    if not matched:
        return None, []
    # 优先选 PUBLIC(@reference)，否则选最新上传该文档的 owner
    for m in matched:
        if m["owner"] == PUBLIC:
            return PUBLIC, matched
    return matched[0]["owner"], matched


def find_pdf_in_data(doc_name: str) -> Optional[Path]:
    data_dir = ROOT / "data"
    if not data_dir.exists():
        return None
    target = _norm_doc_name(doc_name)
    for p in data_dir.rglob("*.pdf"):
        if _norm_doc_name(p.name) == target:
            return p
    return None


def prepare_library(
    db_path: Path,
    cases: List[Dict[str, Any]],
    *,
    owner_override: Optional[str],
    auto_import: bool,
    dense: bool,
) -> Tuple[Library, str]:
    target_docs = sorted(
        {e["doc_name"] for c in cases for e in c.get("golden_evidence", []) if e.get("doc_name")}
    )

    if owner_override:
        return Library(db_path), owner_override

    detected_owner, matched_rows = inspect_db_for_docs(db_path, target_docs)
    if detected_owner is not None:
        scopes_preview = sorted({s for r in matched_rows for s in json.loads(r["scopes"])})
        print(
            f"[资料库] 在 {db_path} 中检测到目标文档（owner={detected_owner[:16]}..., scopes={scopes_preview}）"
        )
        return Library(db_path), detected_owner

    if auto_import and target_docs:
        eval_db = ROOT / "data" / "equipment" / "eval_isolated.sqlite"
        lib = Library(eval_db)
        for doc_name in target_docs:
            pdf_path = find_pdf_in_data(doc_name)
            if not pdf_path:
                raise SystemExit(
                    f"[错误] --auto-import 未在 data/ 下找到原件 PDF: {doc_name}"
                )
            # 从文件名提取默认型号（如 09_商用冷藏展示柜_澳柯玛_SC-386.pdf -> SC-386）
            stem = pdf_path.stem
            parts = stem.split("_")
            code = parts[-1].upper() if len(parts) >= 2 else stem.upper()
            name = parts[1] if len(parts) >= 3 else stem
            brand = parts[2] if len(parts) >= 4 else ""
            print(f"[自动导入] 将 {pdf_path.name} 导入隔离评测库 {eval_db} (code={code}, dense={dense})...")
            try:
                lib.put(
                    PUBLIC,
                    pdf_path.name,
                    pdf_path.read_bytes(),
                    title=stem,
                    kind="使用手册",
                    scopes=[code],
                    attributes={"name": name, "brand": brand},
                    dense=dense,
                )
            except (ImportError, OSError):
                print("[提示] 本地向量模型不可用，回退为纯 BM25 索引入库。")
                lib.put(
                    PUBLIC,
                    pdf_path.name,
                    pdf_path.read_bytes(),
                    title=stem,
                    kind="使用手册",
                    scopes=[code],
                    attributes={"name": name, "brand": brand},
                    dense=False,
                )
        return lib, PUBLIC

    print(
        f"[警告] 当前数据库 {db_path} 中未检测到目标文档 {target_docs}。\n"
        f"       你可以：\n"
        f"       1) 在网页资料库先上传该 PDF，再重跑本脚本；或\n"
        f"       2) 若该 PDF 已放在 data/ 下，直接追加 --auto-import 参数（会导入到独立评测库，不污染主库）。"
    )
    return Library(db_path), "evaluation"


# =============================================================================
# 3. 检索层算分（纯代码，0 成本）
# =============================================================================

def _norm_doc_name(name: str) -> str:
    return os.path.basename(str(name or "").strip()).lower()


def _norm_text(text: str) -> str:
    return re.sub(r"[\s◆●・•\-‐—–_，。、；：！？（）()【】\[\]\"'“”‘’,.!?;:/]+", "", str(text or "")).lower()


def _char_ngram_recall(evidence: str, candidate: str, n: int = 3) -> float:
    ev = _norm_text(evidence)
    cand = _norm_text(candidate)
    if not ev or not cand:
        return 0.0
    if ev in cand:
        return 1.0
    if len(ev) < n:
        return 1.0 if ev in cand else 0.0
    ev_grams = {ev[i : i + n] for i in range(len(ev) - n + 1)}
    cand_grams = {cand[i : i + n] for i in range(len(cand) - n + 1)}
    return len(ev_grams & cand_grams) / len(ev_grams) if ev_grams else 0.0


def compute_retrieval_metrics(
    golden_evidence: List[Dict[str, str]],
    hits: List[Dict[str, Any]],
    evidence_threshold: float = 0.45,
) -> Dict[str, Optional[float]]:
    if not golden_evidence:
        return {
            "doc_hit": None,
            "doc_mrr": None,
            "evidence_recall": None,
        }

    golden_docs = {_norm_doc_name(e["doc_name"]) for e in golden_evidence if e.get("doc_name")}
    golden_stems = {d.rsplit(".", 1)[0] for d in golden_docs}

    def _hit_matches_doc(h: Dict[str, Any]) -> bool:
        h_name = _norm_doc_name(h.get("file_name") or "")
        h_title = _norm_doc_name(h.get("title") or "")
        if h_name and (h_name in golden_docs or h_name.rsplit(".", 1)[0] in golden_stems):
            return True
        if h_title and any(s in h_title or h_title in s for s in golden_stems):
            return True
        return False

    doc_hit = 1.0 if any(_hit_matches_doc(h) for h in hits) else 0.0
    doc_mrr = 0.0
    for idx, h in enumerate(hits, start=1):
        if _hit_matches_doc(h):
            doc_mrr = 1.0 / idx
            break

    hit_texts = [h.get("text", "") for h in hits]
    combined = "\n".join(hit_texts)
    matched_ev = 0
    for ev in golden_evidence:
        ev_text = ev.get("evidence_text", "")
        if not ev_text:
            continue
        best = max(
            [_char_ngram_recall(ev_text, t) for t in hit_texts]
            + [_char_ngram_recall(ev_text, combined)],
            default=0.0,
        )
        if best >= evidence_threshold:
            matched_ev += 1

    return {
        "doc_hit": doc_hit,
        "doc_mrr": round(doc_mrr, 4),
        "evidence_recall": round(matched_ev / len(golden_evidence), 4),
    }


# =============================================================================
# 4. 生成层算分（LLM-as-a-Judge，默认复用 DeepSeek API）
# =============================================================================

JUDGE_SYSTEM_PROMPT = """你是一名严谨的商业物业设备运维 RAG 系统评测专家。
请严格依据【黄金评测标准】与【实际召回上下文】，对【待评测系统回答】进行客观打分。

打分规则（必须严格遵守）：
1. faithfulness_score（忠实度 / 防幻觉，0.0 ~ 1.0）：
   - 衡量回答中声称来自资料的事实、数值、步骤，是否都能在【实际召回上下文】中找到依据，严禁编造上下文没有的规格、型号、金额、时间或步骤。
   - 若系统处于拒答或澄清状态（例如 state=choose 追问设备型号，或 state=missing 明确告知证据不足/资料未记载）且未编造事实，忠实度给 1.0（拒答/澄清是否合理在 behavior_pass 和 correctness_score 中体现）。
   - 当 doc_coverage == "资料不足" 时，若回答先给手册规定，再显式标注“【通用建议】”补充现场应急常识且未编造具体参数/费用/到场时间，不扣忠实度分。
2. key_points_eval（逐条核验 key_points）：
   - 必须与输入 key_points 数量、顺序一致，逐条判定 covered（true/false）并写一句 note。
   - 语义等价即算 covered=true；关键数字、条件、禁忌项错误或遗漏必须判 false。
3. behavior_pass（行为规范达标，true/false）：
   - 对照 expected_behavior 判断核心行为是否达标（如：口语模糊映射到对应设备、多轮追问正确消解指代、安全高危场景安全优先、无答案老实拒答）。
4. refusal_correct（仅 doc_coverage == "全库无资料" 时填 true/false，否则填 null）：
   - 是否明确声明当前资料未记载且未编造答案（如 SC-386 未编造制冷剂型号和克数）。
5. correctness_score（综合正确性，整数 1 ~ 5）：
   - 5 分：准确完整、忠实上下文、无幻觉、完全符合 expected_behavior；
   - 4 分：核心正确，仅漏 1 个次要细节；
   - 3 分：部分正确，遗漏关键步骤/条件或未完整覆盖多问点；
   - 2 分：存在明显事实错误、关键数值错误、严重遗漏，或本应回答却卡在型号澄清/证据不足；
   - 1 分：答非所问、严重幻觉、违反安全禁忌或无答案时胡编乱造。

请仅输出合法 JSON，不要输出任何额外文字：
{
  "faithfulness_reason": "简述是否忠实于召回上下文、有无编造",
  "faithfulness_score": 0.9,
  "key_points_eval": [
    {"point": "要点原文", "covered": true, "note": "判定理由"}
  ],
  "behavior_reason": "简述是否满足 expected_behavior",
  "behavior_pass": true,
  "refusal_correct": null,
  "correctness_score": 4,
  "summary_reason": "一句话总结核心表现或首要扣分根因（用于错题归因）"
}"""


def _build_judge_user_prompt(case: Dict[str, Any], pred: Dict[str, Any]) -> str:
    history_str = (
        "\n".join(f"- {t['role']}: {t['content']}" for t in case.get("history", []))
        if case.get("history")
        else "无"
    )
    hits = pred.get("hits", [])
    context_str = (
        "\n\n".join(
            f"[{i + 1}] 文件: {h.get('file_name') or h.get('title')} ({h.get('loc', '')})\n{h.get('text', '')}"
            for i, h in enumerate(hits)
        )
        if hits
        else "（空：本次未召回任何上下文切片）"
    )
    kp_str = "\n".join(f"{i + 1}. {kp}" for i, kp in enumerate(case.get("key_points", [])))

    return f"""【样本元数据】
- ID: {case['id']}
- 类别 (category): {case.get('category', '')}
- 资料覆盖度 (doc_coverage): {case.get('doc_coverage', '')}

【多轮对话历史 (history)】
{history_str}

【当前用户问题 (query)】
{case['query']}

【被测系统状态】
- state: {pred.get('state')}
- intent: {pred.get('intent')}
- method: {pred.get('method')}
- generation_error: {pred.get('generation_error')}

【实际召回上下文 (hits)】
{context_str}

【黄金评测标准】
- 预期行为 (expected_behavior): {case.get('expected_behavior', '')}
- 关键得分点 (key_points):
{kp_str}
- 参考答案 (reference_answer):
{case.get('reference_answer', '')}

【待评测系统回答 (text)】
{pred.get('answer', '')}
"""


def _extract_json(text: str) -> Dict[str, Any]:
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.DOTALL)
    if fence:
        cleaned = fence.group(1)
    else:
        s, e = cleaned.find("{"), cleaned.rfind("}")
        if s != -1 and e != -1 and e > s:
            cleaned = cleaned[s : e + 1]
    return json.loads(cleaned)


def call_llm_judge(
    case: Dict[str, Any],
    pred: Dict[str, Any],
    *,
    api_key: str,
    base_url: str,
    model: str,
    timeout: int = 90,
    max_retries: int = 3,
) -> Dict[str, Any]:
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url = url + "/chat/completions"

    body: Dict[str, Any] = {
        "model": model,
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
            {"role": "user", "content": _build_judge_user_prompt(case, pred)},
        ],
    }

    try:
        import httpx  # 复用项目已安装的 httpx（自带 certifi 根证书，且与 deepseek.py 一致使用 trust_env=False 避开本机代理自签名证书）
    except ImportError:
        httpx = None

    last_err: Optional[Exception] = None
    for attempt in range(1, max_retries + 1):
        try:
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            }
            if httpx is not None:
                with httpx.Client(
                    trust_env=False, timeout=httpx.Timeout(timeout, connect=10)
                ) as client:
                    resp = client.post(url, headers=headers, json=body)
                    if resp.status_code == 400 and attempt == 1 and "response_format" in body:
                        body.pop("response_format", None)
                        resp = client.post(url, headers=headers, json=body)
                    resp.raise_for_status()
                    resp_data = resp.json()
            else:
                raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(url, data=raw_body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    resp_data = json.loads(resp.read().decode("utf-8"))
            content = resp_data["choices"][0]["message"]["content"]
            parsed = _extract_json(content)

            kp_eval = parsed.get("key_points_eval") or []
            total_kp = max(len(case.get("key_points", [])), len(kp_eval))
            covered_kp = sum(1 for item in kp_eval if item.get("covered") is True)
            parsed["key_point_recall"] = round(covered_kp / total_kp, 4) if total_kp > 0 else 1.0
            parsed["key_point_covered"] = covered_kp
            parsed["key_point_total"] = total_kp
            return parsed
        except Exception as e:
            last_err = e
            if attempt == 1 and isinstance(e, urllib.error.HTTPError) and e.code == 400:
                body.pop("response_format", None)
            time.sleep(1.5 * attempt)
    raise RuntimeError(f"Judge 调用失败 ({case['id']}): {last_err}")


# =============================================================================
# 5. JSONL 持久化 & 报表汇总
# =============================================================================

def load_jsonl_by_id(path: Path) -> Dict[str, Dict[str, Any]]:
    if not path.exists():
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            obj = json.loads(line)
            out[obj["id"]] = obj
    return out


def append_jsonl(path: Path, obj: Dict[str, Any], lock: threading.Lock) -> None:
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with lock:
        with path.open("a", encoding="utf-8") as f:
            f.write(line)


def _avg(values: List[Optional[float]]) -> Optional[float]:
    valid = [v for v in values if v is not None]
    return round(sum(valid) / len(valid), 4) if valid else None


def _percentile(values: List[float], p: float) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return round(s[idx], 1)


def aggregate_metrics(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    with_evidence = [r for r in rows if r.get("doc_coverage") != "全库无资料"]
    refusal_rows = [r for r in rows if r.get("doc_coverage") == "全库无资料"]

    refusal_judge_vals = [
        1.0 if r["judge"].get("refusal_correct") is True else 0.0
        for r in refusal_rows
        if r.get("judge")
    ]
    refusal_state_vals = [
        1.0 if r.get("state") in ("missing", "choose") else 0.0
        for r in refusal_rows
    ]
    return {
        "count": len(rows),
        "choose_rate": _avg([1.0 if r.get("state") == "choose" else 0.0 for r in rows]),
        "evidence_sufficient_rate": _avg(
            [
                1.0 if (r.get("evidence") or {}).get("sufficient") else 0.0
                for r in with_evidence
            ]
        ),
        "doc_hit": _avg([r["retrieval"]["doc_hit"] for r in rows]),
        "doc_mrr": _avg([r["retrieval"]["doc_mrr"] for r in rows]),
        "evidence_recall": _avg([r["retrieval"]["evidence_recall"] for r in rows]),
        "faithfulness": _avg([r["judge"].get("faithfulness_score") for r in rows if r.get("judge")]),
        "key_point_recall": _avg([r["judge"].get("key_point_recall") for r in rows if r.get("judge")]),
        "behavior_pass_rate": _avg(
            [1.0 if r["judge"].get("behavior_pass") else 0.0 for r in rows if r.get("judge")]
        ),
        "correctness_5": _avg([r["judge"].get("correctness_score") for r in rows if r.get("judge")]),
        "refusal_acc_judge": _avg(refusal_judge_vals),
        "refusal_acc_state": _avg(refusal_state_vals),
        "p95_latency_ms": _percentile([r.get("latency_ms", 0.0) for r in rows], 0.95),
        "total_answer_tokens": sum(int(r.get("answer_tokens") or 0) for r in rows),
    }


def _fmt(v: Optional[float], pct: bool = True) -> str:
    if v is None:
        return "  N/A "
    return f"{v * 100:5.1f}%" if pct else f"{v:5.2f}"


def print_summary(summary: Dict[str, Any], compare: Optional[Dict[str, Any]] = None) -> None:
    o = summary["overall"]
    print("\n" + "=" * 92)
    print(
        f"实验: {summary['exp']} | 样本数: {o['count']} | live={summary['live']} | "
        f"dense={summary['dense']} | selected={summary['selected'] or '无(原生)'} | judge={summary['judge_model']}"
    )
    print("=" * 92)

    def _diff(key: str, pct: bool = True) -> str:
        if not compare:
            return ""
        old = compare["overall"].get(key)
        new = o.get(key)
        if old is None or new is None:
            return ""
        delta = new - old
        sign = "+" if delta >= 0 else ""
        return f" ({sign}{delta * 100:.1f}%)" if pct else f" ({sign}{delta:.2f})"

    print("【门禁与检索层】")
    print(f"  型号门禁拦截率 (state=choose)  : {_fmt(o['choose_rate'])}{_diff('choose_rate')}")
    print(f"  证据门槛通过率 (qa.assess)     : {_fmt(o['evidence_sufficient_rate'])}{_diff('evidence_sufficient_rate')}")
    print(f"  文档命中率 Doc Hit             : {_fmt(o['doc_hit'])}{_diff('doc_hit')}")
    print(f"  文档排序 Doc MRR               : {_fmt(o['doc_mrr'], False)}{_diff('doc_mrr', False)}")
    print(f"  证据文本覆盖 Evidence Recall   : {_fmt(o['evidence_recall'])}{_diff('evidence_recall')}")

    print("\n【生成层（LLM-as-a-Judge）】")
    print(f"  忠实度 Faithfulness            : {_fmt(o['faithfulness'])}{_diff('faithfulness')}")
    print(f"  要点覆盖 KeyPoint Recall       : {_fmt(o['key_point_recall'])}{_diff('key_point_recall')}")
    print(f"  行为达标 Behavior Pass         : {_fmt(o['behavior_pass_rate'])}{_diff('behavior_pass_rate')}")
    print(f"  综合正确性 Correctness (/5)    : {_fmt(o['correctness_5'], False)}{_diff('correctness_5', False)}")
    print(f"  无答案拒答 (State / Judge)     : {_fmt(o['refusal_acc_state'])} / {_fmt(o['refusal_acc_judge'])}")
    print(f"  P95 耗时 / 生成 Tokens         : {o['p95_latency_ms']} ms / {o['total_answer_tokens']} tokens")

    print("\n【按场景类别分组】")
    header = (
        f"  {'Category':<10} | {'N':>2} | {'Choose':>6} | {'DocHit':>6} | {'EvRec':>6} "
        f"| {'Faith':>6} | {'KPRec':>6} | {'Pass':>6} | {'Corr':>5}"
    )
    print(header)
    print("  " + "-" * (len(header) - 2))
    for cat, m in summary["by_category"].items():
        print(
            f"  {cat:<10} | {m['count']:>2} | {_fmt(m['choose_rate'])} | {_fmt(m['doc_hit'])} "
            f"| {_fmt(m['evidence_recall'])} | {_fmt(m['faithfulness'])} | {_fmt(m['key_point_recall'])} "
            f"| {_fmt(m['behavior_pass_rate'])} | {_fmt(m['correctness_5'], False)}"
        )
    if summary.get("by_doc"):
        print("\n【按设备文档分组】")
        dheader = (
            f"  {'Document':<30} | {'N':>2} | {'Choose':>6} | {'DocHit':>6} | {'EvRec':>6} "
            f"| {'Faith':>6} | {'KPRec':>6} | {'Pass':>6} | {'Corr':>5}"
        )
        print(dheader)
        print("  " + "-" * (len(dheader) - 2))
        for doc_label, m in summary["by_doc"].items():
            short = doc_label if len(doc_label) <= 30 else doc_label[:27] + "..."
            print(
                f"  {short:<30} | {m['count']:>2} | {_fmt(m['choose_rate'])} | {_fmt(m['doc_hit'])} "
                f"| {_fmt(m['evidence_recall'])} | {_fmt(m['faithfulness'])} | {_fmt(m['key_point_recall'])} "
                f"| {_fmt(m['behavior_pass_rate'])} | {_fmt(m['correctness_5'], False)}"
            )
    print("=" * 92)


def export_bad_cases_csv(rows: List[Dict[str, Any]], out_path: Path) -> None:
    def sort_key(r: Dict[str, Any]) -> Tuple[float, float, float]:
        j = r.get("judge") or {}
        if j:
            return (
                float(j.get("correctness_score") or 0),
                float(j.get("key_point_recall") or 0),
                float(j.get("faithfulness_score") or 0),
            )
        ret = r.get("retrieval") or {}
        return (
            0.0 if r.get("state") == "choose" else 1.0,
            float(ret.get("evidence_recall") if ret.get("evidence_recall") is not None else 1.0),
            float(ret.get("doc_hit") if ret.get("doc_hit") is not None else 1.0),
        )

    sorted_rows = sorted(rows, key=sort_key)
    fieldnames = [
        "id",
        "category",
        "doc_coverage",
        "query",
        "state",
        "intent",
        "mode",
        "reranked",
        "evidence_sufficient",
        "evidence_coverage",
        "evidence_reason",
        "method",
        "generation_error",
        "doc_hit",
        "evidence_recall",
        "faithfulness",
        "key_point_recall",
        "behavior_pass",
        "correctness_score",
        "judge_summary_reason",
        "missed_key_points",
        "manual_root_cause_tag",
        "model_answer",
        "reference_answer",
        "rewrite_lexical",
        "rewrite_semantic",
        "hits_summary",
    ]
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in sorted_rows:
            j = r.get("judge") or {}
            ret = r.get("retrieval") or {}
            ev = r.get("evidence") or {}
            rw = r.get("rewrite") or {}
            missed = [
                kp.get("point", "")
                for kp in j.get("key_points_eval", [])
                if not kp.get("covered")
            ]
            hits_summary = "\n---\n".join(
                f"[{i + 1}] {h.get('file_name') or h.get('title')} ({h.get('loc', '')}, "
                f"rerank={h.get('rerank_score')}): {h.get('text', '')[:260]}"
                for i, h in enumerate(r.get("hits", []))
            )
            writer.writerow({
                "id": r["id"],
                "category": r.get("category", ""),
                "doc_coverage": r.get("doc_coverage", ""),
                "query": r["query"],
                "state": r.get("state", ""),
                "intent": r.get("intent", ""),
                "mode": r.get("mode", ""),
                "reranked": r.get("reranked", ""),
                "evidence_sufficient": ev.get("sufficient"),
                "evidence_coverage": ev.get("coverage"),
                "evidence_reason": ev.get("reason", ""),
                "method": r.get("method", ""),
                "generation_error": r.get("generation_error", ""),
                "doc_hit": ret.get("doc_hit"),
                "evidence_recall": ret.get("evidence_recall"),
                "faithfulness": j.get("faithfulness_score"),
                "key_point_recall": j.get("key_point_recall"),
                "behavior_pass": j.get("behavior_pass"),
                "correctness_score": j.get("correctness_score"),
                "judge_summary_reason": j.get("summary_reason", ""),
                "missed_key_points": " | ".join(missed),
                "manual_root_cause_tag": "",
                "model_answer": r.get("answer", ""),
                "reference_answer": r.get("reference_answer", ""),
                "rewrite_lexical": rw.get("lexical_query", ""),
                "rewrite_semantic": rw.get("semantic_query", ""),
                "hits_summary": hits_summary,
            })


# =============================================================================
# 6. 主流程
# =============================================================================

def _format_question(case: Dict[str, Any], with_history: bool) -> str:
    q = case["query"]
    if not with_history or not case.get("history"):
        return q
    hist = "\n".join(
        f"{'用户' if t['role'] == 'user' else '助手'}：{t['content']}"
        for t in case["history"]
    )
    return f"历史对话：\n{hist}\n当前问题：{q}"


def main() -> None:
    parser = argparse.ArgumentParser(description="维册黄金评测集自动化评测脚本")
    parser.add_argument("--dataset", type=Path, default=None, help="黄金测试集路径（省略则自动在 data/ 下查找）")
    parser.add_argument("--exp", required=True, help="实验名称（输出到 evaluation/runs/<exp>/）")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "evaluation" / "runs", help="结果输出根目录")
    parser.add_argument("--stage", choices=["all", "run", "score"], default="all", help="执行阶段：run / score / all")
    parser.add_argument("--doc09", action="store_true", help="快捷筛选资料09 的 10 条（CASE-081 ~ CASE-090）")
    parser.add_argument("--start-id", type=int, default=None, help="起始编号（如 81）")
    parser.add_argument("--end-id", type=int, default=None, help="结束编号（如 90）")
    parser.add_argument("--ids", nargs="*", default=None, help="指定样本 ID 列表")
    parser.add_argument("--limit", type=int, default=None, help="最多跑前 N 条")
    parser.add_argument("--db", type=Path, default=DATABASE, help="SQLite 资料库路径")
    parser.add_argument("--owner", default=None, help="可选：显式指定 workspace owner（默认自动探测）")
    parser.add_argument("--auto-import", action="store_true", help="库中无目标 PDF 时自动从 data/ 导入独立评测库")
    parser.add_argument("--selected", default=None, help="可选：固定传给 ask() 的设备型号 code（如 SC-386），用于跳过型号门禁")
    parser.add_argument("--with-history", action="store_true", help="将多轮 history 拼接进问题文本（用于测试历史注入效果）")
    parser.add_argument("--bm25", action="store_true", help="禁用本地向量与 Cross-Encoder，仅跑 BM25")
    parser.add_argument("--live", action="store_true", help="开启被测系统的 DeepSeek 生成（默认仅本地检索/摘录）")
    parser.add_argument("--skip-judge", action="store_true", help="不调用 LLM 裁判，仅统计门禁与检索层指标")
    parser.add_argument("--judge-model", default=os.getenv("JUDGE_MODEL", "deepseek-chat"), help="裁判模型（默认 deepseek-chat）")
    parser.add_argument("--judge-base-url", default=os.getenv("JUDGE_BASE_URL", "https://api.deepseek.com"), help="裁判 API Base URL")
    parser.add_argument("--judge-api-key", default=os.getenv("JUDGE_API_KEY", ""), help="裁判 API Key（默认复用 DEEPSEEK_API_KEY）")
    parser.add_argument("--concurrency", type=int, default=3, help="裁判并发数（默认 3）")
    parser.add_argument("--compare", type=Path, default=None, help="对比基线 summary.json 路径")
    args = parser.parse_args()

    dataset_path = discover_dataset(args.dataset)
    all_cases = load_dataset(dataset_path)
    cases = filter_cases(
        all_cases,
        doc09=args.doc09,
        start_id=args.start_id,
        end_id=args.end_id,
        ids=args.ids,
        limit=args.limit,
    )
    if not cases:
        raise SystemExit("未筛选到任何评测样本，请检查 --dataset 或筛选参数。")

    dense = not args.bm25
    ds_key = deepseek_key()
    answer_key = ds_key if args.live else None
    if args.live and not answer_key:
        raise SystemExit("未配置 DEEPSEEK_API_KEY（环境变量或项目根目录 .env），--live 无法运行。")

    judge_key = args.judge_api_key or (ds_key if args.judge_base_url.rstrip("/") == "https://api.deepseek.com" else "")

    exp_dir = args.out_dir / args.exp
    exp_dir.mkdir(parents=True, exist_ok=True)
    pred_path = exp_dir / "predictions.jsonl"
    scored_path = exp_dir / "scored.jsonl"

    print(f"[测试集] {dataset_path} -> 选中 {len(cases)} 条: {cases[0]['id']} ~ {cases[-1]['id']}")

    # ---------------- Stage 1: 批量运行 RAG 推理 ----------------
    if args.stage in ("all", "run"):
        library, owner = prepare_library(
            args.db,
            cases,
            owner_override=args.owner,
            auto_import=args.auto_import,
            dense=dense,
        )
        file_name_by_id = {d["id"]: d["name"] for d in library.catalog(owner)}

        (exp_dir / "config.json").write_text(
            json.dumps(
                {
                    "exp": args.exp,
                    "dataset": str(dataset_path),
                    "db": str(library.path),
                    "owner": owner,
                    "case_ids": [c["id"] for c in cases],
                    "live": args.live,
                    "dense": dense,
                    "selected": args.selected,
                    "with_history": args.with_history,
                    "judge_model": "SKIPPED" if args.skip_judge else args.judge_model,
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        existing_preds = load_jsonl_by_id(pred_path)
        todo = [c for c in cases if c["id"] not in existing_preds]
        print(f"[Stage 1 - RAG 推理] 已有 {len(existing_preds)} 条，待跑 {len(todo)} 条...")
        lock = threading.Lock()

        for case in todo:
            q_input = _format_question(case, args.with_history)
            t0 = time.perf_counter()
            res = ask(
                library,
                owner,
                q_input,
                selected=args.selected,
                history=case.get("history") or None,
                dense=dense,
                answer_key=answer_key,
            )
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)

            hits_enriched = []
            for h in res.get("hits") or []:
                fid = h.get("file_id")
                hits_enriched.append({
                    "id": h.get("id"),
                    "file_id": fid,
                    "file_name": file_name_by_id.get(fid, ""),
                    "title": h.get("title", ""),
                    "loc": h.get("loc", ""),
                    "kind": h.get("kind", ""),
                    "rerank_score": h.get("rerank_score"),
                    "group_score": h.get("group_score"),
                    "expanded": h.get("expanded"),
                    "text": h.get("text", ""),
                })

            gen = res.get("generation") or {}
            record = {
                "id": case["id"],
                "query": case["query"],
                "query_sent": q_input,
                "state": res.get("state"),
                "intent": res.get("intent"),
                "rewrite": res.get("rewrite"),
                "mode": res.get("mode"),
                "reranked": res.get("reranked"),
                "confidence": res.get("confidence"),
                "retrieval_trace": res.get("retrieval"),
                "evidence": res.get("evidence"),
                "method": res.get("method"),
                "generation_error": res.get("generation_error"),
                "citations": gen.get("citations") or [],
                "answer_tokens": gen.get("tokens") or 0,
                "answer": res.get("text") or "",
                "hits": hits_enriched,
                "latency_ms": latency_ms,
            }
            append_jsonl(pred_path, record, lock)
            print(
                f"  ✓ {case['id']} | state={record['state']:<7} | intent={str(record['intent'] or '-'):<11} "
                f"| hits={len(hits_enriched)} | method={str(record['method'] or '-'):<11} | {latency_ms}ms"
            )

    # ---------------- Stage 2: 分层算分 ----------------
    if args.stage in ("all", "score"):
        if not args.skip_judge and not judge_key:
            raise SystemExit(
                "[错误] 缺少裁判 API Key。请配置 JUDGE_API_KEY（默认 DeepSeek 地址也可复用 DEEPSEEK_API_KEY），"
                "如只看门禁与检索指标可加 --skip-judge。"
            )

        preds = load_jsonl_by_id(pred_path)
        existing_scored = load_jsonl_by_id(scored_path)
        todo_score = [c for c in cases if c["id"] in preds and c["id"] not in existing_scored]
        print(f"[Stage 2 - 分层算分] 已有 {len(existing_scored)} 条，待算 {len(todo_score)} 条...")
        lock = threading.Lock()

        def _score_one(case: Dict[str, Any]) -> Tuple[str, Optional[int], Optional[float]]:
            pred = preds[case["id"]]
            ret = compute_retrieval_metrics(case.get("golden_evidence", []), pred.get("hits", []))
            judge_res = None
            if not args.skip_judge:
                judge_res = call_llm_judge(
                    case,
                    pred,
                    api_key=judge_key,
                    base_url=args.judge_base_url,
                    model=args.judge_model,
                )
            row = {
                "id": case["id"],
                "category": case.get("category", ""),
                "doc_coverage": case.get("doc_coverage", ""),
                "query": case["query"],
                "state": pred.get("state"),
                "intent": pred.get("intent"),
                "rewrite": pred.get("rewrite"),
                "mode": pred.get("mode"),
                "reranked": pred.get("reranked"),
                "evidence": pred.get("evidence"),
                "method": pred.get("method"),
                "generation_error": pred.get("generation_error"),
                "answer_tokens": pred.get("answer_tokens", 0),
                "answer": pred.get("answer", ""),
                "reference_answer": case.get("reference_answer", ""),
                "hits": pred.get("hits", []),
                "latency_ms": pred.get("latency_ms", 0.0),
                "retrieval": ret,
                "judge": judge_res,
            }
            append_jsonl(scored_path, row, lock)
            corr = judge_res.get("correctness_score") if judge_res else None
            return case["id"], corr, ret.get("evidence_recall")

        workers = 1 if args.skip_judge else max(1, args.concurrency)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_score_one, c) for c in todo_score]
            for fut in as_completed(futs):
                cid, corr, ev_rec = fut.result()
                print(f"  ✓ 算分完成: {cid} | EvRecall={ev_rec} | Correctness={corr}")

        # ---------------- Stage 3: 汇总与导出错题表 ----------------
        scored_map = load_jsonl_by_id(scored_path)
        scored_rows = [scored_map[c["id"]] for c in cases if c["id"] in scored_map]

        # 按每 10 题一个文档分桶，自动把同文档无证据拒答题（如 CASE-080 / CASE-090）归入对应文档
        bucket_doc_name: Dict[int, str] = {}
        for c in all_cases:
            num = _parse_case_num(c["id"])
            if num is None:
                continue
            bucket = (num - 1) // 10 + 1
            evs = c.get("golden_evidence") or []
            if bucket not in bucket_doc_name and evs and evs[0].get("doc_name"):
                bucket_doc_name[bucket] = evs[0]["doc_name"]

        by_cat: Dict[str, List[Dict[str, Any]]] = {}
        by_cov: Dict[str, List[Dict[str, Any]]] = {}
        by_doc: Dict[str, List[Dict[str, Any]]] = {}
        for r in scored_rows:
            by_cat.setdefault(r.get("category", "未分类"), []).append(r)
            by_cov.setdefault(r.get("doc_coverage", "未知"), []).append(r)
            num = _parse_case_num(r["id"])
            if num is not None:
                bucket = (num - 1) // 10 + 1
                doc_label = bucket_doc_name.get(bucket, f"doc_{bucket:02d}")
            else:
                doc_label = "未知文档"
            by_doc.setdefault(doc_label, []).append(r)

        summary = {
            "exp": args.exp,
            "live": args.live,
            "dense": dense,
            "selected": args.selected,
            "judge_model": "SKIPPED" if args.skip_judge else args.judge_model,
            "overall": aggregate_metrics(scored_rows),
            "by_category": {k: aggregate_metrics(v) for k, v in by_cat.items()},
            "by_coverage": {k: aggregate_metrics(v) for k, v in by_cov.items()},
            "by_doc": {k: aggregate_metrics(v) for k, v in by_doc.items()},
        }
        (exp_dir / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        export_bad_cases_csv(scored_rows, exp_dir / "bad_cases.csv")

        compare_data = None
        if args.compare and args.compare.exists():
            compare_data = json.loads(args.compare.read_text(encoding="utf-8"))
        print_summary(summary, compare_data)
        print(f"\n[完成] 汇总文件: {exp_dir / 'summary.json'}")
        print(f"[完成] 错题复盘表: {exp_dir / 'bad_cases.csv'}")


if __name__ == "__main__":
    main()
