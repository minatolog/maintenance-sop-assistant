"""确定性意图识别与查询改写（纯函数，无联网、无状态）。"""
from __future__ import annotations

import re

_ANSWER_TYPES = ("identity", "sop", "incident", "contact", "install",
                 "fault", "maintenance", "attribute", "general")

_ASCII_BOUND_RE = re.compile(r"(?<![A-Z0-9])|(?![A-Z0-9])")

_STOP = ("请问|支持|怎么|哪些|多少|什么|是否|是多少|可以|如何|查询|这个|"
         "一下|关于|能否|由谁|进行|应该|需要|负责|怎样|怎么办|怎么做|吗|呢")

_IDENTITY_FORMS = ("identification", "identity", "识别", "识别判断")

_ATTR_SYNONYMS = [
    (r"防水|防尘|防护|IP", "防护等级 IP 等级"),
    (r"量程|测温|测量范围|温度测量范围", "温度测量范围"),
    (r"响应", "响应时间"),
    (r"供电|电源|电压|电流", "供电 电源"),
    (r"材质|材料|外壳", "材料 材质"),
    (r"精度", "精度"),
    (r"重量", "重量"),
    (r"尺寸", "尺寸"),
    (r"功率", "功率"),
    (r"流量", "流量"),
    (r"扬程", "扬程"),
    (r"扭矩", "扭矩"),
    (r"转速", "转速"),
    (r"噪声|噪音", "噪声"),
    (r"保修|质保", "保修"),
    (r"储存|环境|温度范围", "环境 储存"),
    (r"液体|介质|输送|抽送|泵送", "pumped liquids liquid applications 输送 液体 介质"),
    (r"起吊|吊装|吊起|搬运", "handling lifting lift 起吊 吊装"),
    (r"电气|电工", "electrical connection authorised authorized electrician 电气连接 电工"),
    (r"启动|开机|排气|注水|灌泵", "start-up priming venting 启动 排气"),
    (r"防冻|冻结", "frost protection 防冻"),
    (r"备件|维修包|服务", "service kits service 备件 服务"),
]

_SOP_RE = re.compile(
    r"SOP|标准流程|操作规程|维修流程|报修流程|怎么维修|怎么修|坏了怎么修|"
    r"维修步骤|如何维修|维修方法|拆卸|更换步骤", re.I)
_INCIDENT_RE = re.compile(
    r"坏了|坏掉|报修|失灵|不工作|没反应|无读数|损坏")
_INCIDENT_EXCLUDE_RE = re.compile(
    r"SOP|流程|步骤|怎么修|如何修|拆卸|接线", re.I)
_CONTACT_RE = re.compile(
    r"电话|联系|供应商|厂商|厂家|售后|谁修|找谁|报修|客服|维保商")
_CONTACT_EXCLUDE_RE = re.compile(
    r"流程|步骤|SOP|保修|质保|维护|保养|周期|间隔|参数|规定|要求|文件|说明|手册|"
    r"更换|换|费用|报价|多少钱|价格|收费|上门|怎么|如何|能否|可以|安全|资质|故障|报警|异常|危险",
    re.I,
)
_INSTALL_RE = re.compile(r"安装|接线|图示|图纸|端子|布线")
_FAULT_RE = re.compile(
    r"故障|异常|不启动|不转|不运行|不出水|噪音|异响|振动|漏水|漏液|过热|"
    r"跳闸|报警|压力不足|流量不足|吸不上水|不上水|无法启动|停机")
_MAINT_RE = re.compile(r"维护|保养|检修|更换周期|润滑|维护周期")
_ATTR_RE = re.compile(
    r"防护|IP|量程|温度范围|温度测量范围|测量范围|响应时间|供电|电源|电压|"
    r"电流|材料|材质|外壳|储存|环境|精度|重量|尺寸|湿度|温度|扭矩|功率|"
    r"流量|扬程|转速|噪声|保修|质保", re.I)

_SYMPTOM_RE = re.compile(
    r"不出水|不启动|不转|不运行|噪音|异响|振动|漏水|漏液|过热|跳闸|报警|"
    r"压力不足|流量不足|吸不上水|不上水|无法启动|停机|没反应|不工作")


def _norm(q: str) -> str:
    return re.sub(r"\s+", "", (q or "")).lower()


def _labels(asset: dict) -> list[str]:
    out = [asset.get("code"), asset.get("name"), asset.get("brand")]
    out.extend(asset.get("variants") or [])
    aliases = asset.get("aliases") or []
    if "传感器" in aliases:
        out.extend(["温湿度传感器", "温度传感器", "湿度传感器"])
    out.extend(a for a in aliases if a not in {"温度", "湿度", "温湿度"})
    return [x for x in out if x]


def classify(question: str, asset: dict) -> str:
    q = question or ""
    flat = _norm(q)
    if not flat:
        return "general"
    ident = {_norm(x) for x in _labels(asset) if x}
    if flat in ident:
        return "identity"
    if _SOP_RE.search(q):
        return "sop"
    if _INCIDENT_RE.search(q) and not _INCIDENT_EXCLUDE_RE.search(q):
        return "incident"
    if _CONTACT_RE.search(q) and not _CONTACT_EXCLUDE_RE.search(q):
        return "contact"
    if _INSTALL_RE.search(q):
        return "install"
    if _FAULT_RE.search(q):
        return "fault"
    if _MAINT_RE.search(q):
        return "maintenance"
    if _ATTR_RE.search(q):
        return "attribute"
    return "general"


def _strip_labels(query: str, asset: dict) -> str:
    labels = _labels(asset)
    for label in sorted(labels, key=len, reverse=True):
        pattern = re.escape(label)
        if label.isascii():
            pattern = r"(?<![A-Z0-9])" + pattern + r"(?![A-Z0-9])"
        query = re.sub(pattern, " ", query, flags=re.I)
    return query


def _dedupe_tokens(text: str) -> str:
    seen: list[str] = []
    for tok in text.split():
        if tok not in seen:
            seen.append(tok)
    return " ".join(seen)


def evidence_query(q: str, asset: dict, intent: str = "general") -> str:
    asset = asset or {}
    query = (q or "").replace("－", "-").replace("–", "-")
    query = _strip_labels(query, asset)
    query = re.sub(_STOP, " ", query)
    query = query.strip(" ？?的，,。.")
    result = _dedupe_tokens(query)
    extras: list[str] = []
    if intent in ("attribute", "general"):
        for pat, syn in _ATTR_SYNONYMS:
            if re.search(pat, query, flags=re.I):
                extras.append(syn)
    elif intent == "fault":
        extras.append("故障 故障查找表 原因 处理 fault finding chart cause remedy")
    elif intent == "maintenance":
        extras.append("保养 维护 maintenance service")
    elif intent == "install":
        extras.append("安装 接线 图示 端子 wiring diagram installation")
    elif intent == "sop":
        extras.append("维修步骤 拆卸 更换 procedure")
    elif intent == "incident":
        extras.append("故障 原因 处理 fault cause remedy")
    elif intent == "contact":
        extras.append("联系 供应商 厂家 电话 contact supplier")
    if extras:
        result = _dedupe_tokens((result + " " + " ".join(extras)).strip())
    return result


def _core_property(query: str) -> str:
    cleaned = re.sub(_STOP, " ", query)
    cleaned = cleaned.strip(" ？?的，,。.")
    return _dedupe_tokens(cleaned)


def _device_label(asset: dict) -> str:
    code = asset.get("code") or ""
    name = asset.get("name") or ""
    if code and name:
        return f"{code} {name}"
    return code or name


def plan(question: str, asset: dict) -> dict:
    asset = asset or {}
    q = question or ""
    if not q.strip():
        return {"intent": "general", "lexical_query": "", "semantic_query": "",
                "rerank_query": ""}
    intent = classify(q, asset)
    lexical = evidence_query(q, asset, intent)
    label = _device_label(asset)
    brand = asset.get("brand") or ""
    code = asset.get("code") or ""
    name = asset.get("name") or ""

    if intent == "attribute":
        prop = _core_property(_strip_labels(q, asset))
        if not prop:
            semantic = q
        else:
            semantic = f"{label}的{prop}是多少？"
    elif intent == "fault":
        symptom = _SYMPTOM_RE.search(q)
        base = f"{label}的故障查找表、故障原因和处理方法"
        semantic = (f"{base}，症状：{symptom.group(0)}：{q}" if symptom else f"{base}：{q}")
    elif intent == "maintenance":
        semantic = f"{label}的保养维护 maintenance：{q}"
    elif intent == "install":
        semantic = f"{label}的安装、接线与安全要求：{q}"
    elif intent == "sop":
        semantic = f"{label}的维修流程、步骤与拆装要求：{q}"
    elif intent == "incident":
        semantic = f"{label}出现故障/异常时的处理与报修方式：{q}"
    elif intent == "contact":
        semantic = f"{label}的供应商、厂家与售后服务联系方式"
    elif intent == "identity":
        semantic = f"识别型号：{q.strip()}"
    else:
        if name and name not in q:
            semantic = f"{code} {name}：{q}"
        else:
            semantic = q
    return {
        "intent": intent,
        "lexical_query": lexical,
        "semantic_query": semantic,
        "rerank_query": semantic,
    }
