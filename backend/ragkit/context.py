# backend/ragkit/context.py
"""上下文去重与补全：把候选片段按 (file_id, loc) 聚合成页级上下文。"""
from __future__ import annotations

from contextlib import closing
import re

_OVERLAP_MAX = 200
_PAGE_LOC_RE = re.compile(r"^第\s*(\d+)\s*页$")
_STEP_START_RE = re.compile(r"^\s*([2-9]|[1-9]\d)\s*[.、)）]\s*")
_HAS_STEPS_RE = re.compile(r"(?:^|\n)\s*[1-9]\s*[.、)）]\s*")
_CONT_HINT_RE = re.compile(r"(?:-\s*续|（续）|\(续\)|续表|续前页)")
_RUNNING_HDR_RE = re.compile(
    r"^(?:操作|维护|安装|安全|规格|故障排除|第\s*\d+\s*页|\d+\s+[A-Za-z0-9\- ()]+|[A-Za-z0-9\- ()]+\s+\d+)$"
)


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


def _merge_for_page(db, file_id, loc) -> tuple[str, list[int], str, str, str]:
    rows = db.execute(
        "SELECT id, text, section, role FROM chunks WHERE file_id = ? AND loc = ? ORDER BY id",
        (file_id, loc),
    ).fetchall()
    merged = merge_texts([r["text"] for r in rows])
    sections = [str(r["section"] or "").strip() for r in rows if str(r["section"] or "").strip()]
    start_sec = sections[0] if sections else ""
    end_sec = sections[-1] if sections else ""
    roles = [str(r["role"] or "body") for r in rows]
    page_role = "front_matter" if roles and all(x == "front_matter" for x in roles) else "body"
    return merged, [int(r["id"]) for r in rows], start_sec, end_sec, page_role


def _with_inherited_section(text: str, section: str) -> str:
    """若本页承接上一页章节、正文顶部未重复出现该节标题，则补回一次章节归属提示。"""
    if not section or not text:
        return text
    leaf = section.split(" > ")[-1].strip()
    head = text[:260]
    if leaf and leaf not in head:
        return f"【所属章节：{section}】\n{text}"
    return text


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
            merged, chunk_ids, start_sec, end_sec, page_role = _merge_for_page(
                db, file_id, loc
            )
            if not chunk_ids:
                continue
            # 定位被选中 chunk 在合并文本中的位置，截断时优先保留该处。
            sel_id = hit.get("id")
            focus = 0
            if sel_id in chunk_ids:
                idx = chunk_ids.index(sel_id)
                focus = 0 if idx == 0 else len(merged) // 2
            text = _truncate(merged, max_page_chars, focus)
            text = _with_inherited_section(text, start_sec)
            group = {
                "id": hit.get("id") if sel_id in chunk_ids else chunk_ids[0],
                "file_id": file_id,
                "loc": loc,
                "text": text,
                "section": start_sec,
                "end_section": end_sec,
                "role": page_role,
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


def _looks_like_continuation(prev_text: str, next_text: str) -> bool:
    """判断 next_text 是否为 prev_text 的跨页延续（续表、连续编号步骤或未完句子）。"""
    if not prev_text or not next_text:
        return False
    head_lines = [ln.strip() for ln in next_text.splitlines() if ln.strip()][:6]
    if not head_lines:
        return False
    # 信号 1：页首出现“- 续 / （续） / 续表”
    if any(_CONT_HINT_RE.search(ln) for ln in head_lines[:4]):
        return True
    # 跳过页眉（章节名 / 页码 + 型号行），找第一行实质正文
    first_body = ""
    for ln in head_lines:
        if _RUNNING_HDR_RE.fullmatch(ln) or len(ln) <= 3:
            continue
        first_body = ln
        break
    # 信号 2：上一页包含编号步骤（1. 2. 3.），且下一页正文从 >=2 的编号续接
    if first_body and _HAS_STEPS_RE.search(prev_text) and _STEP_START_RE.match(first_body):
        return True
    # 信号 3：上一页末尾未以句末标点结束，呈现跨页截断
    tail = prev_text.rstrip()
    if tail and tail[-1] not in "。！？.!?）)》」”":
        return True
    return False


def _same_section_continuation(prev_end: str, next_start: str) -> bool:
    if not prev_end or not next_start:
        return False
    return (
        prev_end == next_start
        or next_start.startswith(prev_end + " > ")
        or prev_end.startswith(next_start + " > ")
    )


def expand_continuations(
    library,
    groups: list[dict],
    *,
    top_k: int = 2,
    max_extra: int = 2,
    max_page_chars: int = 5000,
) -> list[dict]:
    """针对长文档的跨页断节：检查前 top_k 个高分页，若其下一页（第 N+1 页）是同章节延续、连续步骤或续表，则自动补全。"""
    if not groups or max_extra <= 0:
        return groups
    seen = {(g.get("file_id"), g.get("loc")) for g in groups}
    added: list[dict] = []
    with closing(library.connect()) as db:
        for g in groups[:top_k]:
            if len(added) >= max_extra:
                break
            m = _PAGE_LOC_RE.fullmatch(str(g.get("loc") or "").strip())
            if not m:
                continue
            next_loc = f"第 {int(m.group(1)) + 1} 页"
            fid = g.get("file_id")
            if (fid, next_loc) in seen:
                continue
            merged, chunk_ids, next_start, next_end, next_role = _merge_for_page(
                db, fid, next_loc
            )
            if not chunk_ids or next_role == "front_matter":
                continue
            same_sec = _same_section_continuation(
                str(g.get("end_section") or g.get("section") or ""),
                next_start,
            )
            if not same_sec and not _looks_like_continuation(str(g.get("text") or ""), merged):
                continue
            seen.add((fid, next_loc))
            cont_text = _with_inherited_section(
                _truncate(merged, max_page_chars, 0), next_start
            )
            cont = {
                "id": chunk_ids[0],
                "file_id": fid,
                "loc": next_loc,
                "text": cont_text,
                "section": next_start,
                "end_section": next_end,
                "role": next_role,
                "title": g.get("title"),
                "kind": g.get("kind"),
                "revision": g.get("revision"),
                "chunk_ids": chunk_ids,
                "expanded": True,
                "continuation_of": g.get("loc"),
            }
            if "rerank_score" in g:
                cont["rerank_score"] = g["rerank_score"]
            added.append(cont)
    return [*groups, *added]
