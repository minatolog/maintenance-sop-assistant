"""Document labels shared by the evaluation CLI and the dashboard."""
import json
from pathlib import Path

LEGACY = "商场设备10类_评测集_100条_5311.json"


def load_dataset(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8").strip()
    rows = (json.loads(text) if text.startswith("[") else
            [json.loads(line) for line in text.splitlines() if line.strip()])
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(k), str) and row[k].strip() for k in ("id", "query")
        ):
            raise ValueError("题目需要 id 和 query")
        if row["id"] in seen:
            raise ValueError("重复题号 " + row["id"])
        seen.add(row["id"])
        evidence = row.get("golden_evidence", [])
        if not isinstance(evidence, list) or not all(
            isinstance(e, dict) and isinstance(e.get("doc_name", ""), str) for e in evidence
        ):
            raise ValueError("golden_evidence 格式错误")
        if not isinstance(row.get("target_doc", ""), str):
            raise ValueError("target_doc 需为文件名")
    return rows


def document_labels(path: Path, rows: list[dict]) -> dict[str, str]:
    labels = {}
    for row in rows:
        docs = sorted({e["doc_name"].strip() for e in row.get("golden_evidence", [])
                       if e.get("doc_name", "").strip()})
        labels[row["id"]] = row.get("target_doc", "").strip() or " + ".join(docs) or "未标注文档"
    # Only the original ten refusal questions have a known positional convention.
    if path.name == LEGACY:
        for end in range(10, 101, 10):
            key = f"CASE-{end:03}"
            docs = {labels.get(f"CASE-{n:03}") for n in range(end - 9, end)}
            if labels.get(key) == "未标注文档" and len(docs) == 1 and None not in docs:
                labels[key] = docs.pop()
    return labels
