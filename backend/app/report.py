"""Use the public sensor manuals for incident intake, never as a repair SOP."""

import re

from ragkit.deepseek import GenerationError, complete
from ragkit.retrieve import retrieve
from ragkit.store import PUBLIC
from .config import CATALOG

INSTRUCTION = """你是物业报修台。根据资料用两三句简洁中文回答现场员工，包含所选系列和设备用途或名称。
仅在证据明确时提及访问和开盖限制，引用给出的全部相关证据。不要推断原因、型号后缀或现场状况。
建议记录异常现象和发现时间，交给维保负责人。不要给出维修、检测、操作步骤、参数、联系方式或假称已报修。
不写编号、引文标记、问候或标题。具体联系人和现场规程由本地系统另行显示。"""


def report_evidence(lib, code, dense):
    asset = next((a for a in CATALOG["assets"] if a["code"] == code), None)
    approved = {
        s["public_sha256"]
        for s in CATALOG["sources"]
        if code in s["codes"] and s.get("public_sha256")
    }
    if not asset or not approved:
        return [], "empty"
    allowed = {
        d["id"]
        for d in lib.catalog(PUBLIC)
        if d["sha"] in approved and code in d["scopes"]
    }
    if not allowed:
        return [], "empty"
    query = f"{code} {asset['name']} 故障 报修 维护 安全 注意事项 授权人员 禁止 请勿"
    hits, mode = retrieve(
        lib, PUBLIC, query, code, dense=dense, limit=12, file_ids=allowed
    )
    # Keep the original page and passage id. Exclude unrelated wiring tables and directory entries.
    evidence = []
    for hit in hits:
        text = hit["text"]
        if hit["kind"] == "产品资料" and text.startswith(code) and "系列" in text[:40]:
            excerpt = text.split("技术参数")[0][:160].strip()
        else:
            match = re.search(
                r"[^。\n/]*(?:授权人员|请勿|严禁|禁止|不得)[^。\n/]*。", text
            )
            if not match:
                continue
            excerpt = match.group().strip()
        if excerpt and "@" not in excerpt:
            evidence.append({**hit, "text": excerpt})
    return evidence, mode


def generate_report(key, q, code, hits):
    location = "天台" if re.search("屋顶|天台|屋面", q) else "现场"
    name = next(a["name"] for a in CATALOG["assets"] if a["code"] == code)
    task = f"{location}的 {code} 系列{name}出现故障，应该如何报修？"
    response = complete(key, INSTRUCTION, task, [h["text"] for h in hits])
    answer = response["answer"]
    # The UI renders citations using local text, not model-supplied quotes or links.
    if (
        set(response["citations"]) != set(range(1, len(hits) + 1))
        or code not in answer
        or len(answer) > 240
        or re.search(
            r"[0-9@]|https?|接线|重启|断电|送电|复位|更换|短接|万用表|已报修|已派|已联系|故障原因是|自行拆|无需授权|非授权人员可以",
            answer.replace(code, ""),
        )
        or re.search(
            r"打开|开盖|拆开|拆卸",
            re.sub(
                r"(?:请勿|切勿|不要|不得|严禁|禁止|不可)(?:自行|擅自)?(?:打开|开盖|拆开|拆卸)",
                "",
                answer,
            ),
        )
        or (
            re.search("开盖|打开|访问设备", answer)
            and not any(
                "授权人员" in h["text"] or "请勿打开" in h["text"] for h in hits
            )
        )
    ):
        raise GenerationError("invalid")
    return response
