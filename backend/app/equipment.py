"""Equipment policy belongs here. ragkit knows only scopes, files and passages."""

import re
from .config import CATALOG
from ragkit.context import expand_continuations
from ragkit.generate import extract_answer
from ragkit.deepseek import GenerationError
from ragkit.pipeline import search as search_evidence
from . import chat, intent, qa, router
from .report import report_evidence, generate_report

SOP = "现场 SOP"
CONTACT = "维保联系人"
KINDS = ("产品资料", "使用手册", "安装说明", SOP)
QA_KINDS = ("产品资料", "使用手册", "安装说明")
UNKNOWN_MODEL_REASON = "未收录这个型号，请核对铭牌或添加资料。"


def catalog(lib, owner):
    files = lib.catalog(owner)
    assets = {
        a["code"]: {**a, "maker": CATALOG["manufacturers"].get(a["brand"])}
        for a in CATALOG["assets"]
    }
    for d in files:
        if d["kind"] == CONTACT:
            continue
        for code in d["scopes"]:
            if code not in assets:
                attr = d["attributes"]
                assets[code] = dict(
                    code=code,
                    name=attr.get("name") or code,
                    brand=attr.get("brand", ""),
                    aliases=[],
                    maker=None,
                )
    for code, asset in assets.items():
        asset["supplier"] = next(
            (
                {**d["attributes"], "file_id": d["id"]}
                for d in files
                if d["kind"] == CONTACT and code in d["scopes"]
            ),
            None,
        )
    return {"assets": list(assets.values()), "files": files}


def resolve(q, assets, selected):
    q = q.upper().replace("－", "-").replace("–", "-")
    known = {a["code"]: a for a in assets}
    # Never guess an unknown suffix from a family prefix.
    identifiers = re.findall(
        r"(?<![A-Z0-9])[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+|(?<![A-Z0-9])[A-Z]+\d+[A-Z0-9]*", q
    )
    exact = set()
    for code in known:
        # 允许型号里的短横线匹配空格或短横线（如 EASY-UPS-3S 匹配 "Easy UPS 3S"），仍保持严格词边界
        code_pat = r"[\s-]+".join(re.escape(seg) for seg in code.split("-"))
        if re.search(r"(?<![A-Z0-9-])" + code_pat + r"(?![A-Z0-9-])", q):
            exact.add(code)
    for a in assets:
        variants = set(a.get("variants", []))
        if variants.intersection(identifiers) - known.keys():
            exact.add(a["code"])
            identifiers = [i for i in identifiers if i not in variants or i in known]
    # 仅当问题里没有精确命中任何已知设备型号时，才把未知编号拦为“未收录这个型号”；
    # 若已命中已知主设备（如 SJT-WVF5-F / SANI-M / EASY-UPS-3S / TM-M30II-H），
    # 其余编号通常是故障码（DF4/DF12）或配套附件号（OP-V6/EC-L/E3SBTH4/DM-D30），不应误杀。
    if not exact and any(
        x not in known and not re.fullmatch(r"(?:IP|PT|NTC)\d+", x) for x in identifiers
    ):
        return [], UNKNOWN_MODEL_REASON
    if selected:
        if selected not in known:
            return [], "所选设备与问题中的型号不一致，请重新选择。"
        if exact and selected not in exact:
            return [], "所选设备与问题中的型号不一致，请重新选择。"
        if exact and len(exact) > 1:
            return sorted(exact), ""
        return [selected], ""
    if exact:
        return sorted(exact), ""
    matches = [
        a["code"]
        for a in assets
        if any(w and w.upper() in q for w in [a["name"], a["brand"], *a["aliases"]])
    ]
    return matches, ""


def _shared_manual_code(codes, q, files, selected=None):
    """若命中的多个型号均归属于同一份手册（如 SC-386 / SC-386A / SC-386C 共享一份手册），
    且不存在互相冲突的其他专属手册，则无文档歧义，允许直接进入检索。"""
    if len(codes) <= 1:
        return None
    code_set = set(codes)
    non_contact = [d for d in files if d.get("kind") != CONTACT]
    shared = [
        d for d in non_contact
        if code_set.issubset(set(d.get("scopes") or []))
    ]
    if not shared:
        return None
    # 若任一候选型号还拥有该共享集合之外的独立手册，则存在跨手册歧义，仍走人工选择
    shared_ids = {d["id"] for d in shared}
    for d in non_contact:
        if d["id"] not in shared_ids and code_set.intersection(set(d.get("scopes") or [])):
            return None
    return selected if selected in code_set else codes[0]


def _resolve_from_history(history, assets, files):
    """多轮追问时，从最近几轮历史对话继承正在讨论的设备型号。"""
    for turn in reversed(history or []):
        text = str(turn.get("content") or "").strip()
        if not text:
            continue
        hist_codes, hist_reason = resolve(text, assets, None)
        if hist_reason:
            continue
        if len(hist_codes) == 1:
            return hist_codes
        shared = _shared_manual_code(hist_codes, text, files)
        if shared:
            return [shared]
    return []


def _semantic_infer_code(lib, owner, q, data, *, dense):
    """用户未提型号但非闲聊时，跨库做一次高置信度语义路由，支持“冰箱/冷柜”等口语泛称。"""
    if not dense:
        return [], []
    found = search_evidence(
        lib,
        owner,
        None,
        lexical_query=q,
        semantic_query=q,
        rerank_query=q,
        kinds=QA_KINDS,
        dense=True,
        rerank=True,
        limit=3,
    )
    hits = found.get("hits") or []
    conf = found.get("confidence")
    if not hits or not found.get("reranked") or conf is None or conf < 0.72:
        return [], []
    by_id = {d["id"]: d for d in data.get("files") or []}
    ranked_files = []
    seen_files = set()
    for h in hits:
        fid = h.get("file_id")
        if fid in seen_files or fid not in by_id:
            continue
        seen_files.add(fid)
        score = h.get("rerank_score")
        if score is not None and score >= 0.72:
            ranked_files.append((score, by_id[fid]))
    if not ranked_files:
        return [], []
    top_score, top_file = ranked_files[0]
    top_scopes = set(top_file.get("scopes") or [])
    competing = [
        f["scopes"][0]
        for sc, f in ranked_files[1:]
        if (top_score - sc) < 0.08
        and f.get("scopes")
        and not top_scopes.intersection(f.get("scopes") or [])
    ]
    if competing and top_file.get("scopes"):
        return [], [top_file["scopes"][0], *competing]
    if top_file.get("scopes"):
        return [top_file["scopes"][0]], []
    return [], []


def _split_multi_questions(question: str, code: str = "") -> list[str]:
    """当单次提问包含多个独立问句（如连问 2~3 个不同维度）时，拆出子问句用于跨章节补搜。"""
    q = (question or "").strip()
    if not q:
        return []
    parts = [p.strip(" ？?，,。.;；") for p in re.split(r"[？?]+", q) if p.strip()]
    if len(parts) < 2:
        return []
    out: list[str] = []
    prefix = f"{code} " if code else ""
    for p in parts:
        # 过滤纯语气短句，保留有实质检索价值的问句
        if len(p) < 5:
            continue
        sq = p if (code and code.upper() in p.upper()) else f"{prefix}{p}".strip()
        if sq not in out:
            out.append(sq)
    return out[:3] if len(out) >= 2 else []


def ask(
    lib,
    owner,
    q,
    selected=None,
    *,
    history=None,
    dense=True,
    model="",
    report_key=None,
    answer_key=None,
):
    data = catalog(lib, owner)
    codes, reason = resolve(q, data["assets"], selected)
    routed = None
    clarification = "设备铭牌上的品牌和完整型号是什么？"
    if not codes and (not reason or (reason == UNKNOWN_MODEL_REASON and not selected and answer_key)):
        elevator = re.search(r"扶梯|电梯|升降梯", q)
        is_elevator_fault = bool(
            elevator
            and re.search(r"坏了|坏掉|故障|失灵|停了|停运|不工作|没反应|不动", q)
        )
        if is_elevator_fault and not reason:
            clarification = (
                f"这台{elevator.group()}铭牌上的品牌和完整型号是什么？"
                "如果有故障代码，也可以一起发来。"
            )
        if not reason and not is_elevator_fault and chat.is_chat(q):
            return chat.respond(answer_key, q, data)
        if answer_key:
            cards = router.build_manual_cards(data, contact_kind=CONTACT)
            routed = router.route(answer_key, q, cards, history=history)
        if routed:
            if not reason and routed["action"] == "chat" and not is_elevator_fault:
                return chat.respond(answer_key, q, data)
            if routed["action"] == "search" and routed["codes"]:
                codes = routed["codes"]
                reason = ""
            elif routed["action"] == "clarify" and routed["codes"]:
                codes = routed["codes"]
                reason = ""
        elif not reason:
            # 无密钥或 Router 不可用时的本地回退：先看历史，再看语义粗筛
            if history:
                codes = _resolve_from_history(history, data["assets"], data["files"])
            if not codes and not is_elevator_fault:
                inferred, ambiguous = _semantic_infer_code(
                    lib, owner, q, data, dense=dense
                )
                if inferred:
                    codes = inferred
                elif ambiguous:
                    codes = ambiguous
    if len(codes) > 1:
        shared_code = _shared_manual_code(codes, q, data["files"], selected=selected)
        if shared_code:
            codes = [shared_code]
    if len(codes) != 1:
        return dict(
            state="choose",
            choices=codes,
            can_select=not reason
            and not any(
                re.search(
                    r"(?<![A-Z0-9-])" + re.escape(c) + r"(?![A-Z0-9-])", q.upper()
                )
                for c in codes
            ),
            text=reason
            or (
                "有多个可能的型号，请对照设备铭牌选择。"
                if codes
                else clarification
            ),
            hits=[],
        )
    code = codes[0]
    asset = next(a for a in data["assets"] if a["code"] == code)
    files = [d for d in data["files"] if code in d["scopes"] and d["kind"] != CONTACT]
    plan = intent.plan(q, asset)
    if routed and routed.get("rewritten_query"):
        rq = routed["rewritten_query"]
        plan["semantic_query"] = rq
        plan["rerank_query"] = rq
        if plan["lexical_query"]:
            plan["lexical_query"] = f"{plan['lexical_query']} {rq}"
        else:
            plan["lexical_query"] = rq
    result = dict(
        state="answer",
        asset=asset,
        files=files,
        hits=[],
        mode="catalog",
        text="",
        intent=plan["intent"],
        rewrite={
            "lexical_query": plan["lexical_query"],
            "semantic_query": plan["semantic_query"],
            "rerank_query": plan["rerank_query"],
        },
    )
    if routed:
        result["router"] = routed
    if plan["intent"] == "identity":
        return result

    if plan["intent"] == "sop":
        procedures = [d for d in files if d["kind"] == SOP]
        if not procedures:
            return dict(
                result,
                state="missing",
                text="没有已登记的现场 SOP。请核对型号并联系维保负责人，安装说明不能代替维修规程。",
            )
        if len(procedures) > 1:
            return dict(
                result,
                state="missing",
                files=procedures,
                text="有多份现场 SOP，请与负责人确认适用版本。",
            )
        proc = procedures[0]
        parts = lib.read(owner, proc["id"])["parts"]
        return dict(
            result,
            text="已找到现场 SOP，按原文顺序展示。请核对适用范围及授权。",
            files=procedures,
            hits=[
                dict(
                    **p,
                    file_id=proc["id"],
                    title=proc["title"],
                    kind=SOP,
                    revision=proc["revision"],
                )
                for p in parts
            ],
        )

    if plan["intent"] == "incident":
        hits, mode = report_evidence(lib, code, dense)
        if hits:
            procedures = [d for d in files if d["kind"] == SOP]
            sop_note = (
                "没有已登记的现场 SOP，安装说明不能代替维修规程。"
                if not procedures
                else "有多份现场 SOP，请与负责人核实适用版本。"
                if len(procedures) > 1
                else "已登记现场 SOP，请点击下方按钮核对原文。"
            )
            contact_note = (
                "请联系下方登记的签约维保商。"
                if asset["supplier"]
                else "未登记签约维保商。可先咨询下方厂家支持。"
            )
            result.update(
                hits=hits,
                mode=mode,
                text=sop_note + "\n" + contact_note,
                report_available=True,
                method="local_notice",
            )
            if report_key is not None:
                try:
                    result["generation"] = generate_report(report_key, q, code, hits)
                    result["method"] = "deepseek"
                except GenerationError as exc:
                    result["generation_error"] = str(exc)
            return result

    if plan["intent"] == "contact":
        result["text"] = (
            "已找到登记的维保联系人。"
            if asset["supplier"]
            else "未登记签约维保商。"
            + ("可先咨询下方厂家支持。" if asset["maker"] else "请补充维保联系人。")
        )
        return result

    if not files:
        return dict(result, state="missing", text="该设备尚无手册，请先添加资料。")

    found = search_evidence(
        lib,
        owner,
        code,
        lexical_query=plan["lexical_query"],
        semantic_query=plan["semantic_query"],
        rerank_query=plan["rerank_query"],
        kinds=QA_KINDS,
        dense=dense,
        rerank=dense,
        limit=5,
    )
    hits, mode = found["hits"], found["mode"]
    # 1) 多子问题/多跳互补检索：先为每个子问句补齐跨章节遗漏页（每条子问句最多补 1 页，确保各子问句均被覆盖）
    sub_queries = list((routed or {}).get("sub_queries") or [])
    if not sub_queries:
        sub_queries = _split_multi_questions(q, code)
    if sub_queries and hits and len(hits) < 8:
        seen_pages = {(h.get("file_id"), h.get("loc")) for h in hits}
        for sq in sub_queries[:3]:
            if len(hits) >= 8:
                break
            sub_found = search_evidence(
                lib,
                owner,
                code,
                lexical_query=sq,
                semantic_query=sq,
                rerank_query=sq,
                kinds=QA_KINDS,
                dense=dense,
                rerank=dense,
                limit=4,
            )
            added_for_sq = 0
            for sh in sub_found.get("hits") or []:
                key = (sh.get("file_id"), sh.get("loc"))
                if key in seen_pages:
                    continue
                if sub_found.get("reranked") and (sh.get("rerank_score") or 0.0) < 0.72:
                    continue
                seen_pages.add(key)
                hits.append(sh)
                added_for_sq += 1
                if added_for_sq >= 1 or len(hits) >= 8:
                    break
    # 2) 长文档跨页续接补全：检查前 4 名高分页，避免排在第 3~4 名的跨页步骤/故障表被拦腰截断（总页数封顶 8 页）
    if hits and len(hits) < 8:
        hits = expand_continuations(
            lib, hits, top_k=4, max_extra=min(2, 8 - len(hits))
        )
    result.update(
        hits=hits,
        mode=mode,
        reranked=found["reranked"],
        confidence=found["confidence"],
        retrieval=found["trace"],
    )
    evidence = qa.assess(hits, plan["lexical_query"], found["confidence"])
    result["evidence"] = evidence
    if not evidence["sufficient"]:
        if plan["intent"] == "install":
            guides = [d for d in files if d["kind"] in ("安装说明", "使用手册")]
            if guides:
                return dict(
                    result,
                    state="answer",
                    text="请打开对应型号的安装原图，并核对图注和适用条件。",
                    files=guides,
                    hits=[],
                )
            return dict(
                result,
                state="missing",
                text="未找到该型号的安装说明。请向厂家确认，不要自行接线。",
                hits=[],
            )
        if plan["intent"] in ("fault", "maintenance"):
            text = (
                "现有文字依据不足以回答这个问题。请核对相关手册原页，"
                "或联系维保负责人；现场操作请以已登记的 SOP 为准。"
            )
        elif plan["intent"] == "attribute":
            text = "手册中没有找到能直接回答这个问题的文字依据。请核对铭牌和手册原页，或补充资料。"
        else:
            text = "证据不足，请查阅原文或补充资料。"
        return dict(result, state="missing", text=text, hits=hits[:2])

    if answer_key is not None:
        if not answer_key:
            result["generation_error"] = "disabled"
        else:
            try:
                result["generation"] = qa.generate(
                    answer_key, q, plan, hits, history=history
                )
            except GenerationError as exc:
                if str(exc) == "invalid":
                    # 引用编号或数字格式偶发偏差导致校验失败时自动自愈重试 1 次，避免直接退回残缺 extract
                    detail_note = (
                        f"（本次校验未通过原因：{exc.detail}）"
                        if getattr(exc, "detail", "")
                        else ""
                    )
                    try:
                        result["generation"] = qa.generate(
                            answer_key,
                            q,
                            plan,
                            hits,
                            history=history,
                            retry_hint=(
                                f"上次回答未通过引用与数字一致性校验{detail_note}。请严格确认："
                                "1) 正文里出现的每个 [n] 编号都在 citations 数组中；"
                                "2) 答案中涉及的每一个参数/数值/电话号码都必须原样出现在所标注 [n] 对应的那条证据文本内；"
                                "3) 不要自行做加减差值计算或换算。"
                            ),
                        )
                    except GenerationError as retry_exc:
                        result["generation_error"] = str(retry_exc)
                    else:
                        result["method"] = "deepseek"
                        result["text"] = result["generation"]["answer"]
                        if result["generation"].get("sufficient") is False:
                            result["state"] = "missing"
                        return result
                else:
                    result["generation_error"] = str(exc)
            else:
                result["method"] = "deepseek"
                result["text"] = result["generation"]["answer"]
                if result["generation"].get("sufficient") is False:
                    result["state"] = "missing"
                return result

    if plan["intent"] in ("fault", "maintenance", "install"):
        notice = {
            "fault": "已找到故障查找表相关原页。请由授权人员对照原页核实，注意表格列和完整警示。",
            "maintenance": "已找到保养维护相关原页。请由授权人员对照原页核实周期和安全要求。",
            "install": "请打开对应型号的安装原图，并核对图注和适用条件。",
        }[plan["intent"]]
        return dict(result, text=notice, method="page_notice")

    text, ref, method = extract_answer(plan["lexical_query"], hits, model)
    if not ref:
        return dict(result, state="missing", text="证据不足，请查阅原文或补充资料。", hits=hits[:2])
    hits.sort(key=lambda h: h["id"] != ref)
    result["hits"] = hits
    result.update(text=text, ref=ref, method=method)
    return result
