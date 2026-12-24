"""基于 MinerU 真实版面块（title / text / table）的结构化切块器。

设计原则：
1. 严格不跨物理页（loc 保持 '第 N 页'），确保前端原页预览与页码引用完全对齐；
2. Markdown 表格按行边界切分并自动重复表头，绝不腰斩参数表/故障表；
3. 按真实章节标题自然分段，维持 ~380 字粒度，兼容检索层页级 group_score 排序。
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from .store import split


def split_markdown_table(table_text: str, max_chars: int = 700) -> List[str]:
    """保护 Markdown 表格完整性：超长表格严格按行边界切分并重复表头。"""
    text = (table_text or "").strip()
    if len(text) <= max_chars:
        return [text] if text else []

    lines = [ln for ln in text.splitlines() if ln.strip()]
    sep_idx = -1
    for i in range(1, min(len(lines), 6)):
        if lines[i].lstrip().startswith("|") and "---" in lines[i]:
            sep_idx = i
            break

    if sep_idx == -1:
        return list(split(text, size=max_chars, overlap=48))

    prefix = lines[: sep_idx + 1]
    prefix_text = "\n".join(prefix)
    body_rows = lines[sep_idx + 1 :]
    if not body_rows:
        return [text]

    chunks: List[str] = []
    cur_rows: List[str] = []
    cur_len = len(prefix_text)
    for row in body_rows:
        row_len = len(row) + 1
        if cur_rows and cur_len + row_len > max_chars:
            chunks.append(prefix_text + "\n" + "\n".join(cur_rows))
            cur_rows = [row]
            cur_len = len(prefix_text) + row_len
        else:
            cur_rows.append(row)
            cur_len += row_len
    if cur_rows:
        chunks.append(prefix_text + "\n" + "\n".join(cur_rows))
    return chunks


def struct_chunk_blocks(
    blocks: List[Dict[str, Any]],
    *,
    chunk_size: int = 380,
    overlap: int = 48,
    table_max: int = 700,
) -> List[Tuple[str, str]]:
    """把 MinerU 输出的 blocks 列表转为页内结构化 (loc, text) 片段列表。"""
    by_page: Dict[int, List[Dict[str, Any]]] = {}
    for blk in blocks or []:
        page_no = int(blk.get("page") or 1)
        by_page.setdefault(page_no, []).append(blk)

    parts: List[Tuple[str, str]] = []
    for page_no in sorted(by_page):
        loc = f"第 {page_no} 页"
        page_blocks = by_page[page_no]

        buf: List[str] = []
        buf_len = 0
        last_title = ""

        def _flush_buf() -> None:
            nonlocal buf, buf_len
            if not buf:
                return
            joined = "\n".join(buf).strip()
            buf = []
            buf_len = 0
            if not joined:
                return
            for seg in split(joined, size=chunk_size, overlap=overlap):
                if seg.strip():
                    parts.append((loc, seg.strip()))

        for blk in page_blocks:
            btype = str(blk.get("type") or "text").lower()
            text = str(blk.get("text") or "").strip()
            if not text:
                continue

            if btype == "table":
                _flush_buf()
                table_chunks = split_markdown_table(text, max_chars=table_max)
                for idx, tc in enumerate(table_chunks):
                    if idx == 0 and last_title and last_title not in tc and len(last_title) <= 45:
                        if not parts or parts[-1][0] != loc or last_title not in parts[-1][1]:
                            tc = f"{last_title}\n{tc}"
                    parts.append((loc, tc))
                continue

            if btype == "title":
                if buf_len >= 120:
                    _flush_buf()
                last_title = text.lstrip("# ").strip()
                buf.append(text)
                buf_len += len(text) + 1
                continue

            if buf and buf_len + len(text) + 1 > chunk_size:
                _flush_buf()
            if len(text) > chunk_size:
                _flush_buf()
                for seg in split(text, size=chunk_size, overlap=overlap):
                    if seg.strip():
                        parts.append((loc, seg.strip()))
            else:
                buf.append(text)
                buf_len += len(text) + 1

        _flush_buf()

    return parts
