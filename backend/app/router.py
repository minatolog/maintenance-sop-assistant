"""轻量级按需 LLM Router（设备分诊台）。

设计目标：
1. 零硬编码设备词表：通过“每份手册一张设备名片”交给轻量模型（deepseek-flash）理解口语泛称与多轮指代。
2. 支持大规模扩展：
   - 当手册名片数 <= MAX_CANDIDATES（默认 15）时，直接全量送入 Router；
   - 当手册名片数 > MAX_CANDIDATES（如 500～5000 份手册）时，先用本地 Reranker/词面粗筛 Top-15 候选名片，
     再交由 LLM Router 精判，保证延迟与 Token 成本恒定。
3. 失败安全回退：无密钥、超时或返回异常时返回 None，由调用方安全退回本地确定性逻辑。
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from ragkit import rerank as _rerank
from ragkit.deepseek import MODEL
from ragkit.store import words

MAX_CANDIDATES = 15

_SYSTEM_PROMPT = """你是商业物业设备手册查询系统的“前置分诊台”。
你的任务是根据【当前资料库设备清单】、【最近对话历史】和【用户当前提问】，判断该把问题路由给哪份设备手册，并把口语改写为便于检索手册的书面查询词。

请严格遵守以下规则，仅输出合法 JSON：
1. action 只能是 "search"、"clarify"、"chat" 之一：
   - "chat"：纯打招呼、致谢、闲聊或询问系统功能/上传格式等与具体设备无关的问题。
   - "search"：能明确对应到清单中的某 1 份手册（包含：用户用口语俗称如“冰箱/冷柜/冰柜”对应“冷藏展示柜”；或结合最近对话历史可消解指代；或用户明确对比同一份手册内的多个型号）。
     * 重要（防串设备）：如果【用户当前提问】已经明确提到了另一类设备（例如历史对话在聊电梯，但当前提问突然说“冰箱坏了”“空调漏水”），必须立刻切换到当前提问的新设备，绝对不要沿用历史对话里的旧设备！只有当前提问省略主语或含指代词（如“那它/调到最大档/还有别的办法吗”）时，才从历史对话继承设备。
     * 区分背景原因与实际报错设备：如果句子同时提到背景诱因和真正报警/待排查的目标设备（例如“机房空调坏了屋里很热，大电源屏幕报警进风口太热”），必须路由到真正报警待查的目标设备（UPS 电源），而不是背景原因提到的设备。
     * 区分垂直客梯与自动扶梯：口语说“电梯/直梯/客梯/轿厢/机房钢带或监控盒”时对应垂直客梯，说“扶梯/自动扶梯/手扶梯/梯级/梳齿”时才对应自动扶梯，不要因两者都含“梯”字而误判为歧义。
     * 区分主设备内置部件与独立外设：当用户问某台主机/主设备上面自带的小部件（例如“消防主机上面那个小打印机”、“空调机组的风机”）时，必须路由到该主设备，切勿误路由到独立的同类外设（如独立收银票据打印机）。
     * 区分系列子型号/完整订货码/非型号技术代号与未收录型号：
       - 若提问中的字母数字编号属于清单中某份手册的系列子型号或扩展订货代码（例如清单登记的是某系列主型号，用户提问同系列下的具体子型号或带配置后缀的完整订货码），或属于非设备型号的技术代号（如外形尺寸代号、端子号、接口/协议标准、故障码、十六进制地址段等），且结合品牌/设备品类能唯一对应清单中 1 份手册，应判为 "search" 并填入该手册的主型号；
       - 若结合品类后清单中仍有 2 份及以上不同手册可能匹配，判为 "clarify" 并填入这些候选手册的主型号列表。
     * codes 填对应手册清单里的主型号（字符串数组，必须严格从清单中选取）。
     * rewritten_query 填改写后的书面检索问句（保留关键症状/操作词，补上设备正式名称或常见手册术语，不要编造答案）。
     * sub_queries（可选，字符串数组，0~2 条）：当用户一句问了多个独立主题，或者问了一个可能牵涉“故障表 + 断路器/保护复位/日常操作条件”的排查问题时，补充 1~2 条互补的简短检索词（例如问刷盘不转可补“断路器 复位 电量指示灯 自动关闭保护”），帮助长手册跨章节召回；简单单主题问题填 [] 即可。
   - "clarify"：
     * 情况 A（跨设备歧义）：清单里有 2 份及以上不同设备手册都可能匹配用户的泛称，且历史对话无法区分 → codes 填这些候选手册的主型号列表。
     * 情况 B（库内无对应设备）：用户问的设备品类或独立型号在清单中完全不存在（例如问电梯/消防栓，或明确指定了清单中未收录的另一不兼容型号/未知品牌型号，而非某系列主型号下的子型号或订货码）→ codes 必须填 []！严禁强行凑一个不相关的设备！
2. 严禁编造清单之外的型号。

输出 JSON 格式：
{"action": "search", "codes": ["SC-386"], "rewritten_query": "SC-386 商用冷藏展示柜 清洗 保养 注意事项", "sub_queries": [], "reason": "简短理由"}"""


def build_manual_cards(data: dict, *, contact_kind: str = "维保联系人") -> list[dict[str, Any]]:
    """按“一份手册一张名片”聚合资料库文件，避免同一手册多型号重复占 Token。"""
    files = [d for d in (data.get("files") or []) if d.get("kind") != contact_kind]
    assets_by_code = {a["code"]: a for a in (data.get("assets") or []) if a.get("code")}

    cards: list[dict[str, Any]] = []
    seen_groups: set[tuple[str, tuple[str, ...]]] = set()
    covered_codes: set[str] = set()

    for d in files:
        scopes = [str(s) for s in (d.get("scopes") or []) if s]
        if not scopes:
            continue
        title = str(d.get("title") or d.get("name") or scopes[0]).strip()
        key = (title, tuple(scopes))
        if key in seen_groups:
            continue
        seen_groups.add(key)
        covered_codes.update(scopes)
        attr = d.get("attributes") or {}
        asset = assets_by_code.get(scopes[0]) or {}
        name = str(attr.get("name") or asset.get("name") or "").strip()
        brand = str(attr.get("brand") or asset.get("brand") or "").strip()
        cards.append({
            "code": scopes[0],
            "scopes": scopes,
            "title": title,
            "brand": brand,
            "name": name,
        })

    # 若存在已登记但暂无文件的设备，也作为可选名片补充（便于准确识别/提示缺少手册）
    for code, asset in assets_by_code.items():
        if code in covered_codes:
            continue
        name = str(asset.get("name") or code).strip()
        brand = str(asset.get("brand") or "").strip()
        title = f"{brand} {code} · {name}".strip()
        cards.append({
            "code": code,
            "scopes": [code],
            "title": title,
            "brand": brand,
            "name": name,
        })

    return cards


def _card_text(card: dict[str, Any]) -> str:
    scopes = " / ".join(card.get("scopes") or [card.get("code", "")])
    parts = [p for p in (card.get("brand"), card.get("name"), card.get("title")) if p]
    desc = " ".join(dict.fromkeys(parts))
    return f"主型号: {card['code']} | 涵盖型号: {scopes} | 设备与手册: {desc}"


def select_candidate_cards(
    question: str,
    cards: list[dict[str, Any]],
    *,
    limit: int = MAX_CANDIDATES,
) -> list[dict[str, Any]]:
    """大规模扩展口：超过 limit 张名片时先本地粗筛 Top-K，再送给 LLM Router。"""
    if len(cards) <= limit:
        return cards

    card_texts = [_card_text(c) for c in cards]
    try:
        scores = _rerank.scores(question, card_texts)
        if len(scores) == len(cards):
            ranked = sorted(
                zip(scores, range(len(cards)), cards),
                key=lambda item: (-float(item[0]), item[1]),
            )
            return [c for _, _, c in ranked[:limit]]
    except Exception:
        pass

    # 重排模型不可用时退化为词面交集粗筛
    q_terms = set(words(question or ""))
    scored = []
    for idx, (card, txt) in enumerate(zip(cards, card_texts)):
        overlap = len(q_terms & set(words(txt)))
        scored.append((-overlap, idx, card))
    scored.sort()
    return [c for _, _, c in scored[:limit]]


def _extract_json(text: str) -> dict[str, Any]:
    cleaned = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.DOTALL)
    if fence:
        cleaned = fence.group(1)
    else:
        s, e = cleaned.find("{"), cleaned.rfind("}")
        if s != -1 and e != -1 and e > s:
            cleaned = cleaned[s : e + 1]
    return json.loads(cleaned)


def route(
    key: str | None,
    question: str,
    cards: list[dict[str, Any]],
    *,
    history: list[dict[str, str]] | None = None,
    limit: int = MAX_CANDIDATES,
) -> dict[str, Any] | None:
    """调用轻量模型做设备路由与口语改写；任何异常返回 None 以便安全回退。"""
    if not key or not (question or "").strip() or not cards:
        return None

    candidates = select_candidate_cards(question, cards, limit=limit)
    valid_by_scope: dict[str, str] = {}
    for c in candidates:
        primary = c["code"]
        valid_by_scope[primary.upper()] = primary
        for sc in c.get("scopes") or []:
            valid_by_scope[sc.upper()] = primary

    hist_lines = []
    for turn in (history or [])[-4:]:
        content = str(turn.get("content") or "").strip()
        if content:
            role = "用户" if turn.get("role") == "user" else "助手"
            hist_lines.append(f"- {role}：{content[:240]}")
    hist_block = "\n".join(hist_lines) if hist_lines else "无"

    catalog_block = "\n".join(
        f"{i + 1}. {_card_text(c)}" for i, c in enumerate(candidates)
    )
    user_content = (
        f"【当前资料库设备清单（共 {len(candidates)} 项）】\n{catalog_block}\n\n"
        f"【最近对话历史】\n{hist_block}\n\n"
        f"【用户当前提问】\n{question.strip()}"
    )

    payload = {
        "model": MODEL,
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
        "max_tokens": 260,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
    }

    try:
        with httpx.Client(
            trust_env=False, timeout=httpx.Timeout(15, connect=6)
        ) as client:
            resp = client.post(
                "https://api.deepseek.com/chat/completions",
                headers={"Authorization": "Bearer " + key},
                json=payload,
            )
            resp.raise_for_status()
            raw = resp.json()
        content = raw["choices"][0]["message"]["content"]
        parsed = _extract_json(content)
    except Exception:
        return None

    action = str(parsed.get("action") or "").strip().lower()
    if action not in ("search", "clarify", "chat"):
        return None

    raw_codes = parsed.get("codes") or []
    if isinstance(raw_codes, str):
        raw_codes = [raw_codes]
    resolved_codes: list[str] = []
    for item in raw_codes:
        norm = str(item or "").strip().upper()
        mapped = valid_by_scope.get(norm)
        if mapped and mapped not in resolved_codes:
            resolved_codes.append(mapped)

    rewritten = str(parsed.get("rewritten_query") or "").strip()
    raw_subs = parsed.get("sub_queries") or []
    if isinstance(raw_subs, str):
        raw_subs = [raw_subs]
    sub_queries = [
        str(s).strip()
        for s in raw_subs
        if str(s or "").strip() and str(s).strip() != rewritten
    ][:2]
    reason = str(parsed.get("reason") or "").strip()
    usage = raw.get("usage") or {}
    return {
        "action": action,
        "codes": resolved_codes,
        "rewritten_query": rewritten,
        "sub_queries": sub_queries,
        "reason": reason,
        "candidates": len(candidates),
        "tokens": int(usage.get("total_tokens", 0)),
    }
