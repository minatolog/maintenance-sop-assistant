"""证据充分性、LLM 生成与答案校验。"""
from __future__ import annotations

import re

from ragkit.deepseek import GenerationError, complete
from ragkit.store import words

_STOP_WORDS = {
    "什么", "多少", "怎么", "如何", "哪些", "是否", "可以", "请问", "一下",
    "这个", "那个", "支持", "关于", "查询", "能否", "谁", "哪", "多久",
    "需要", "应该", "有没有", "分别", "以及", "介绍", "说明", "告诉",
    "我们", "你们", "的", "了", "吗", "呢", "和", "与", "及", "在", "有",
    "为", "对", "请", "帮", "查", "看", "要", "能", "会", "一个", "一种",
    "等",
}

_NUM_RE = re.compile(r"(?<!\d)\d+(?:\.\d+)?(?!\d)")
_CITE_RE = re.compile(r"\[\s*(\d+(?:\s*[,，、]\s*\d+)*)\s*\]")
_PLACEHOLDER_RE = re.compile(r"\[(?:citation|n|ref|引用|\d+)\]", re.I)

_SAFETY = ("涉及安全、接线、故障排查或拆装时：只陈述证据内容，并提醒由授权人员核对原页；"
           "不要把安装说明表述为现场 SOP，不要给出证据里没有的步骤。")

_INTENT_HINT = {
    "attribute": "用户在询问设备属性/参数，先给出准确数值与单位，再补充必要说明。",
    "fault": "用户在描述故障，按故障现象→可能原因→处理/排查方法组织回答。",
    "maintenance": "用户在询问保养维护，给出保养项目与周期。",
    "install": "用户在询问安装/接线，给出安装接线要点与注意事项。",
    "sop": "用户在询问维修/操作流程，给出证据中明确列出的步骤，不做推断。",
    "contact": "用户在询问联系方式，只引用证据里出现的联系信息，不得编造。",
    "identity": "用户在做型号/身份识别，依据证据中的型号名称回答。",
    "general": "按证据直接回答用户问题。",
}


def content_terms(query: str) -> list[str]:
    try:
        raw = words(query or "")
    except Exception:
        raw = (query or "").split()
    out: list[str] = []
    for w in raw or []:
        w = (w or "").strip()
        if not w:
            continue
        low = w.lower()
        if w in _STOP_WORDS or low in _STOP_WORDS:
            continue
        if w not in out:
            out.append(w)
    return out


def assess(hits: list[dict], lexical_query: str,
           confidence: float | None) -> dict:
    hits = hits or []
    if not hits:
        return {"sufficient": False, "coverage": 0.0, "missing": [],
                "confidence": confidence, "reason": "no_hits"}
    terms = content_terms(lexical_query)
    if not terms:
        return {"sufficient": False, "coverage": 0.0, "missing": [],
                "confidence": confidence, "reason": "no_terms"}
    blob = " ".join(str(h.get("text") or "") for h in hits).lower()
    present = [t for t in terms if t.lower() in blob]
    missing = [t for t in terms if t not in present]
    coverage = round(len(present) / len(terms), 3)
    # 英中混排手册（如 CR）经改写后会带中英同义词；0.40 能容纳
    # 真实故障问答约 0.45 的覆盖率，而实测无答案问题均为 0。
    if coverage < 0.40:
        reason = "low_coverage"
    elif confidence is not None and confidence < 0.20:
        reason = "low_confidence"
    else:
        return {"sufficient": True, "coverage": coverage, "missing": missing,
                "confidence": confidence, "reason": "ok"}
    return {"sufficient": False, "coverage": coverage, "missing": missing,
            "confidence": confidence, "reason": reason}


def excerpts(hits: list[dict]) -> list[str]:
    return [f"{h.get('title', '')} · {h.get('loc', '')}\n{h.get('text', '')}"
            for h in (hits or [])]


def generate(key: str, question: str, plan: dict, hits: list[dict]) -> dict:
    ex = excerpts(hits)
    intent = (plan or {}).get("intent", "general")
    hint = _INTENT_HINT.get(intent, _INTENT_HINT["general"])
    instruction = (
        "你是设备手册问答助手。只依据给出的证据片段作答，使用中文，2-4 句，"
        "先直接回答问题。数字、单位、型号必须与证据完全一致，不得换算或自行计算。"
        "每一条结论后用 [n] 标注所依据的证据编号；citations 字段不能省略，"
        "只列实际引用的编号。"
        "不要编造联系方式、网址或证据中没有的步骤；证据不足时明确说明缺少什么。"
        + hint + _SAFETY +
        " 输出 JSON：{\"answer\": str, \"citations\": [int]}。"
    )
    task_parts = [f"问题：{question}", f"意图：{intent}"]
    sem = (plan or {}).get("semantic_query")
    if sem:
        task_parts.append(f"改写问句：{sem}")
    task_parts.append(f"证据片段共 {len(ex)} 条，编号从 1 开始，与 citations 对应。")
    task = "\n".join(task_parts)
    result = complete(key, instruction, task, ex)
    validate(result, ex)
    return result


def validate(generation: dict, excerpts: list[str]) -> None:
    try:
        if not isinstance(generation, dict):
            raise GenerationError("invalid")
        answer = generation.get("answer")
        if not isinstance(answer, str) or not (8 <= len(answer.strip()) <= 800):
            raise GenerationError("invalid")
        cites = generation.get("citations")
        if not isinstance(cites, list) or not cites:
            raise GenerationError("invalid")
        if any(not isinstance(c, int) or isinstance(c, bool) for c in cites):
            raise GenerationError("invalid")
        if len(set(cites)) != len(cites):
            raise GenerationError("invalid")
        if not isinstance(excerpts, (list, tuple)) or any(
            not isinstance(x, str) for x in excerpts
        ):
            raise GenerationError("invalid")
        ex = list(excerpts)
        n = len(ex)
        if any(c < 1 or c > n for c in cites):
            raise GenerationError("invalid")
        cite_set = set(cites)
        for match in _CITE_RE.finditer(answer):
            for part in re.split(r"\s*[,，、]\s*", match.group(1)):
                idx = int(part)
                if idx < 1 or idx > n or idx not in cite_set:
                    raise GenerationError("invalid")
        cited_text = "\n".join(ex[c - 1] for c in cites)
        cited_clean = _PLACEHOLDER_RE.sub(" ", cited_text)
        answer_clean = _CITE_RE.sub(" ", answer)
        for m in _NUM_RE.finditer(answer_clean):
            if m.group(0) not in cited_clean:
                raise GenerationError("invalid")
    except GenerationError:
        raise
    except Exception:
        raise GenerationError("invalid")
