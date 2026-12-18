"""Equipment policy belongs here. ragkit knows only scopes, files and passages."""

import re
from .config import CATALOG
from ragkit.generate import extract_answer
from ragkit.deepseek import GenerationError
from ragkit.pipeline import search as search_evidence
from . import chat, intent, qa
from .report import report_evidence, generate_report

SOP = "现场 SOP"
CONTACT = "维保联系人"
KINDS = ("产品资料", "使用手册", "安装说明", SOP)
QA_KINDS = ("产品资料", "使用手册", "安装说明")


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
    exact = {
        code
        for code in known
        if re.search(r"(?<![A-Z0-9-])" + re.escape(code) + r"(?![A-Z0-9-])", q)
    }
    if re.search(r"(?<![A-Z])CR[IN](?![A-Z])", q):
        exact.add("CR")
    for a in assets:
        variants = set(a.get("variants", []))
        if variants.intersection(identifiers) - known.keys():
            exact.add(a["code"])
            identifiers = [i for i in identifiers if i not in variants or i in known]
    if any(
        x not in known and not re.fullmatch(r"(?:IP|PT|NTC)\d+", x) for x in identifiers
    ):
        return [], "未收录这个型号，请核对铭牌或添加资料。"
    if selected:
        if selected not in known or (exact and exact != {selected}):
            return [], "所选设备与问题中的型号不一致，请重新选择。"
        return [selected], ""
    if exact:
        return sorted(exact), ""
    matches = [
        a["code"]
        for a in assets
        if any(w and w.upper() in q for w in [a["name"], a["brand"], *a["aliases"]])
    ]
    if "风管" in q and "HSH-S" in matches:
        return ["HSH-S"], ""
    return matches, ""


def ask(lib, owner, q, selected=None, *, dense=True, model="", report_key=None, answer_key=None):
    data = catalog(lib, owner)
    codes, reason = resolve(q, data["assets"], selected)
    if not codes and not reason and chat.is_chat(q):
        return chat.respond(answer_key, q, data)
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
                else "请提供型号或选择设备，当前无法唯一定位。"
            ),
            hits=[],
        )
    code = codes[0]
    asset = next(a for a in data["assets"] if a["code"] == code)
    files = [d for d in data["files"] if code in d["scopes"] and d["kind"] != CONTACT]
    plan = intent.plan(q, asset)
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
        limit=3,
    )
    hits, mode = found["hits"], found["mode"]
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
                result["generation"] = qa.generate(answer_key, q, plan, hits)
            except GenerationError as exc:
                result["generation_error"] = str(exc)
            else:
                result["method"] = "deepseek"
                result["text"] = result["generation"]["answer"]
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
