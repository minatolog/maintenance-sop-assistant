# backend/ragkit/context.py
"""上下文去重与补全：把候选片段按 (file_id, loc) 聚合成页级上下文。"""
from __future__ import annotations

from contextlib import closing

_OVERLAP_MAX = 200


def merge_texts(texts: list[str]) -> str:
    """按顺序拼接同一页的 chunk 文本，去掉相邻块之间重复的 overlap 前缀，并去空。"""
    parts: list[str] = []
    for raw in texts:
        if not raw:
            continue
        cur = raw.strip()
        if not cur:
            continue
        if not parts:
            parts.append(cur)
            continue
        prev = parts[-1]
        tail = prev[-_OVERLAP_MAX:]
        head = cur[:_OVERLAP_MAX]
        cut = 0
        for k in range(min(len(head), len(tail)), 0, -1):
            if tail.endswith(head[:k]):
                cut = k
                break
        rest = cur[cut:].strip()
        if rest:
            parts.append(rest)
    return "\n".join(parts)


def _merge_for_page(db, file_id, loc) -> tuple[str, list[int]]:
    rows = db.execute(
        "SELECT id, text FROM chunks WHERE file_id = ? AND loc = ? ORDER BY id",
        (file_id, loc),
    ).fetchall()
    merged = merge_texts([r["text"] for r in rows])
    return merged, [int(r["id"]) for r in rows]


def _truncate(text: str, max_chars: int, focus: int) -> str:
    """超过上限时截断：优先保留 focus 位置附近的部分，仍以 max_chars 为硬上限。"""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    focus = max(0, min(focus, len(text)))
    start = max(0, focus - max_chars // 2)
    if start + max_chars > len(text):
        start = len(text) - max_chars
    return text[start : start + max_chars]


def build_context(
    library, hits: list[dict], *, limit: int = 3, max_page_chars: int = 5000
) -> list[dict]:
    """把已排序的候选片段，按 (file_id, loc) 聚合成页级上下文；最多 limit 组，顺序按首次出现。"""
    if not hits or limit <= 0:
        return []
    groups: list[dict] = []
    seen: set[tuple] = set()
    with closing(library.connect()) as db:
        for hit in hits:
            if len(groups) >= limit:
                break
            file_id = hit.get("file_id")
            loc = hit.get("loc")
            key = (file_id, loc)
            if key in seen:
                continue
            seen.add(key)
            merged, chunk_ids = _merge_for_page(db, file_id, loc)
            if not chunk_ids:
                continue
            # 定位被选中 chunk 在合并文本中的位置，截断时优先保留该处。
            sel_id = hit.get("id")
            focus = 0
            if sel_id in chunk_ids:
                idx = chunk_ids.index(sel_id)
                focus = sum(len(x) for x in [merged]) if idx == 0 else len(merged) // 2
            text = _truncate(merged, max_page_chars, focus)
            group = {
                "id": hit.get("id") if sel_id in chunk_ids else chunk_ids[0],
                "file_id": file_id,
                "loc": loc,
                "text": text,
                "title": hit.get("title"),
                "kind": hit.get("kind"),
                "revision": hit.get("revision"),
                "chunk_ids": chunk_ids,
                "expanded": len(chunk_ids) > 1,
            }
            for extra in ("rrf_score", "rerank_score"):
                if extra in hit:
                    group[extra] = hit[extra]
            groups.append(group)
    return groups
