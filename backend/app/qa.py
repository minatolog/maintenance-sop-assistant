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
    "等", "咋", "咋办", "怎么办", "啊", "吧", "呀", "么", "好", "很",
    "老", "都", "还是", "是不是", "突然", "弄",
}

_NUM_RE = re.compile(r"(?<!\d)\d+(?:\.\d+)?(?!\d)")
_LIST_MARKER_RE = re.compile(r"(?:^|\n)\s*\d+[.、)）]\s*")
_CITE_RE = re.compile(r"\[\s*(\d+(?:\s*[,，、]\s*\d+)*)\s*\]")
_PLACEHOLDER_RE = re.compile(r"\[(?:citation|n|ref|引用|\d+)\]", re.I)
_MATH_BLOCK_RE = re.compile(r"\$\$[\s\S]*?\$\$|\$[^$\n]+\$")
_SUPERSCRIPT_TRANS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")


def _normalize_numeric_text(text: str) -> str:
    """规范化 OCR/LaTeX 造成的数字排版差异，避免误杀忠实回答。"""
    def _collapse_math_digits(match: re.Match) -> str:
        body = re.sub(r"(?<=\d)\s+(?=\d)", "", match.group(0))
        body = re.sub(r"(?<=\d)\s*\.\s*(?=\d)", ".", body)
        return body

    out = _MATH_BLOCK_RE.sub(_collapse_math_digits, text or "")
    out = out.translate(_SUPERSCRIPT_TRANS)
    out = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", out)
    return out

# 证据门槛阈值：
# - 有 Cross-Encoder 重排分时，语义优先：
#   confidence < _CONF_MIN 直接拦；confidence >= _CONF_HIGH 直接放行给 LLM（由 LLM 结合原文精判/拒答）；
#   中间灰区 [0.20, 0.65) 再用字面覆盖率 >= _COV_MIN 辅助把关。
# - 无重排分（纯 BM25 降级）时，退回到字面覆盖率 >= _COV_MIN。
_CONF_MIN = 0.20
_CONF_HIGH = 0.65
_COV_MIN = 0.25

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

    if confidence is not None:
        if confidence < _CONF_MIN:
            return {"sufficient": False, "coverage": coverage, "missing": missing,
                    "confidence": confidence, "reason": "low_confidence"}
        if confidence >= _CONF_HIGH:
            return {"sufficient": True, "coverage": coverage, "missing": missing,
                    "confidence": confidence, "reason": "high_confidence"}
        if coverage < _COV_MIN:
            return {"sufficient": False, "coverage": coverage, "missing": missing,
                    "confidence": confidence, "reason": "low_coverage"}
        return {"sufficient": True, "coverage": coverage, "missing": missing,
                "confidence": confidence, "reason": "ok"}

    # 无重排模型（纯 BM25 降级）时用字面覆盖率兜底
    if coverage < _COV_MIN:
        return {"sufficient": False, "coverage": coverage, "missing": missing,
                "confidence": confidence, "reason": "low_coverage"}
    return {"sufficient": True, "coverage": coverage, "missing": missing,
            "confidence": confidence, "reason": "ok"}


def excerpts(hits: list[dict]) -> list[str]:
    return [f"{h.get('title', '')} · {h.get('loc', '')}\n{h.get('text', '')}"
            for h in (hits or [])]


def generate(
    key: str,
    question: str,
    plan: dict,
    hits: list[dict],
    *,
    history: list[dict] | None = None,
    retry_hint: str = "",
) -> dict:
    ex = excerpts(hits)
    intent = (plan or {}).get("intent", "general")
    hint = _INTENT_HINT.get(intent, _INTENT_HINT["general"])
    instruction = (
        "你是商场物业设备手册问答助手。只依据给出的证据片段作答，使用中文，条理清晰"
        "（需要列多条要点时用“- ”分点，不要遗漏关键安全警示、禁忌项或数值条件）。"
        "数字、单位、型号必须与证据完全一致，不得换算或自行计算，严禁自行编造。"
        "对比多个型号参数时，只直接列出各型号的原始数值，严禁自行做加减差值计算（例如不要自己算“高出多少毫米”或“重多少公斤”）。"
        "每一条基于证据的结论后用 [n] 标注所依据的证据编号，务必核对编号与原文一致（表格/数值在哪条证据就标哪条编号）；citations 字段只列实际引用的编号。"
        "若用户用口语泛称设备（如冰箱/冷柜/水泵等）而未提完整型号，在回答开头自然点明当前参考的具体设备型号，"
        "并在排查或急情结尾简短反问确认现场现象或型号；若证据中记载了官方服务热线或维修部渠道，在排查无效、故障或安全急情时一并给出。"
        "先判断证据中是否包含能回答用户具体问题的实质依据："
        "1）若证据完全没有记载用户问的具体参数/规格/条款（例如仅提到相关词但无对应数值或规定），"
        "必须设置 sufficient=false、citations=[]，在 answer 中明确说明当前手册未记载该内容，并引导核对设备铭牌或联系官方售后/特约服务商（若证据中有热线可一并给出），严禁编造；"
        "2）若证据只覆盖了部分子问题，先如实回答证据已覆盖的部分并标注 [n]，再明确指出哪些部分手册未记载；"
        "3）若用户询问现场应急处置、安全管控、停运围挡、值守巡查、排队分流或作业安全"
        "（例如设备故障停运、失电黑屏、溢水、大风卡死、受限空间/单人下井、收银排队中断、疑似裂纹或异常报警等），"
        "而手册仅写了设备级故障表或维护项、未涵盖完整的现场应急或商场运营处置：先按证据给出手册安全规定与排查要点并标注 [n]，"
        "再另起一段以“【通用建议】”开头，紧扣用户当下具体场景补充务实的现场安全管控或运营应急常识"
        "（如停梯围挡与断电挂牌、外部配电箱断电勿涉水、消防失电期间上报并加强人工防火巡查、收银分流或切换备用机、受限空间禁止单人作业等，"
        "切勿脱离当前场景机械套用“烟雾/明火/焦糊味”等无关话术），并在结尾围绕当前场景的关键现象或状态简短反问；"
        "严禁在【通用建议】中编造具体设备参数、维修费用或到场时间。"
        "不要编造联系方式、网址、价格、到场时间或证据中没有的参数。"
        + hint + _SAFETY
    )
    task_parts = []
    if history:
        recent = history[-4:]
        hist_lines = [
            f"{'用户' if t.get('role') == 'user' else '助手'}：{str(t.get('content') or '')[:300]}"
            for t in recent
            if t.get("content")
        ]
        if hist_lines:
            task_parts.append("最近对话历史：\n" + "\n".join(hist_lines))
    task_parts.extend([f"问题：{question}", f"意图：{intent}"])
    sem = (plan or {}).get("semantic_query")
    if sem:
        task_parts.append(f"改写问句：{sem}")
    task_parts.append(f"证据片段共 {len(ex)} 条，编号从 1 开始，与 citations 对应。")
    if retry_hint:
        task_parts.append(f"纠错要求：{retry_hint}")
    task = "\n".join(task_parts)
    result = complete(
        key,
        instruction,
        task,
        ex,
        allow_refusal=True,
        max_tokens=1400,
    )
    validate(result, ex, question=question)
    return result


def validate(generation: dict, excerpts: list[str], *, question: str = "") -> None:
    try:
        if not isinstance(generation, dict):
            raise GenerationError("invalid")
        answer = generation.get("answer")
        if not isinstance(answer, str) or not (8 <= len(answer.strip()) <= 2400):
            raise GenerationError("invalid")
        sufficient = generation.get("sufficient", True)
        if not isinstance(sufficient, bool):
            raise GenerationError("invalid")
        cites = generation.get("citations")
        if not isinstance(cites, list):
            raise GenerationError("invalid")
        if sufficient and not cites:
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
                if idx < 1 or idx > n:
                    raise GenerationError("invalid", f"引用编号 [{idx}] 超出证据范围 1..{n}")
                if sufficient and idx not in cite_set:
                    raise GenerationError("invalid", f"正文引用了 [{idx}]，但 citations 数组中缺少 {idx}")
        if not sufficient:
            return
        cited_text = "\n".join(ex[c - 1] for c in cites)
        cited_clean = _PLACEHOLDER_RE.sub(" ", cited_text)
        cited_norm = _normalize_numeric_text(cited_clean)
        question_nums = set(_NUM_RE.findall(_normalize_numeric_text(question or "")))
        # 若答案中显式区分了【通用建议】，仅对前面的手册依据部分做严格数字核验
        evidence_part = answer.split("【通用建议】", 1)[0]
        answer_clean = _CITE_RE.sub(" ", evidence_part)
        answer_clean = _LIST_MARKER_RE.sub("\n", answer_clean)
        answer_norm = _normalize_numeric_text(answer_clean)
        for m in _NUM_RE.finditer(answer_norm):
            num = m.group(0)
            if num not in cited_clean and num not in cited_norm and num not in question_nums:
                raise GenerationError("invalid", f"数字 {num} 未原样出现在所引用的证据文本中")
    except GenerationError:
        raise
    except Exception:
        raise GenerationError("invalid")
