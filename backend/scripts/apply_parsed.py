#!/usr/bin/env python3
"""
将高保真解析后的 `.parsed.json`（单文件或整个目录）正式入库到 manuals.sqlite：
- 保留数据库里原有的 PDF 原件 bytes（raw）、owner、title、kind、scopes、attributes 及历史版本；
- 当 JSON 包含 MinerU `blocks` 且 `--mode struct`（默认）时，采用结构化切块（保护表格行边界并重复表头）；
- 否则退回按页 `pages` / `patch_pages` 的 380 字固定切块；
- 重建 FTS5 全文索引与本地 BGE 向量索引（新 revision），原页 PNG 预览与引用溯源完全保持正常。

示例（在 backend/ 下执行）：
  # 单份文件入库
  ../.venv/bin/python scripts/apply_parsed.py ../data/mineru_parsed/09_商用冷藏展示柜_澳柯玛_SC-386.parsed.json
  # 批量升级目录内全部 MinerU 解析结果（推荐用于正式库升级）
  ../.venv/bin/python scripts/apply_parsed.py ../data/mineru_parsed --mode struct
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.config import DATABASE  # noqa: E402
from ragkit.chunk import struct_chunk_blocks  # noqa: E402
from ragkit.extract import extract  # noqa: E402
from ragkit.store import Library  # noqa: E402


def apply_parsed(
    parsed_path: Path,
    db_path: Path,
    *,
    dense: bool = True,
    mode: str = "struct",
    chunk_size: int = 380,
    table_max: int = 700,
) -> None:
    spec = json.loads(parsed_path.read_text(encoding="utf-8"))
    file_name = spec["file_name"]

    with closing(sqlite3.connect(db_path, timeout=20)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute(
            "SELECT id, owner, name, title, kind, scopes, attributes, raw, revision "
            "FROM files WHERE name = ? ORDER BY revision DESC, id DESC LIMIT 1",
            (file_name,),
        ).fetchone()
    if row is None:
        print(f"[跳过] 在 {db_path} 中未找到原文件记录: {file_name}")
        return

    pages: Optional[List[Tuple[str, str]]] = None
    parts: Optional[List[Tuple[str, str]]] = None
    used_mode = "clean"

    if mode == "struct" and spec.get("blocks"):
        parts = struct_chunk_blocks(
            spec["blocks"],
            chunk_size=chunk_size,
            overlap=48,
            table_max=table_max,
        )
        used_mode = "struct"
    elif "pages" in spec:
        pages = [(p["loc"], p["text"]) for p in spec["pages"]]
    elif "patch_pages" in spec:
        patches = {p["loc"]: p["text"] for p in spec["patch_pages"]}
        base_pages = extract(row["name"], row["raw"])
        pages = [(loc, patches.get(loc, text)) for loc, text in base_pages]
        existing_locs = {loc for loc, _ in base_pages}
        for loc, text in patches.items():
            if loc not in existing_locs:
                pages.append((loc, text))
    else:
        raise SystemExit(f"{parsed_path} 必须包含 blocks、pages 或 patch_pages 字段")

    lib = Library(db_path)
    scopes = json.loads(row["scopes"])
    attributes = json.loads(row["attributes"])
    kwargs = dict(
        title=row["title"],
        kind=row["kind"],
        scopes=scopes,
        attributes=attributes,
        pages=pages,
        parts=parts,
    )
    try:
        new_id = lib.put(row["owner"], row["name"], row["raw"], dense=dense, **kwargs)
    except (ImportError, OSError):
        print("[提示] 本地 BGE 模型不可用，回退为仅重建 FTS5 索引。")
        new_id = lib.put(row["owner"], row["name"], row["raw"], dense=False, **kwargs)
    doc = lib.read(row["owner"], new_id)
    print(
        f"✓ 重建索引完成 ({used_mode}): {file_name} | file_id={new_id} | revision={doc['revision']} "
        f"| 页数={doc['pages']} | 分块数={len(doc['parts'])} | scopes={doc['scopes']}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path, help=".parsed.json 文件路径或目录路径")
    parser.add_argument("--db", type=Path, default=DATABASE, help="SQLite 数据库路径（默认主库 manuals.sqlite）")
    parser.add_argument("--mode", choices=["struct", "clean"], default="struct", help="切块模式：struct=表格保护结构化切块（默认），clean=380字固定切块")
    parser.add_argument("--chunk-size", type=int, default=380, help="目标文本块长度（默认 380）")
    parser.add_argument("--table-max", type=int, default=700, help="struct 模式单表块上限（默认 700）")
    parser.add_argument("--bm25", action="store_true", help="仅重建 FTS5，不计算 BGE 向量")
    args = parser.parse_args()

    if args.target.is_dir():
        targets = sorted(args.target.glob("*.parsed.json"))
        if not targets:
            raise SystemExit(f"目录 {args.target} 下未找到任何 .parsed.json 文件。")
    else:
        targets = [args.target]

    for pf in targets:
        apply_parsed(
            pf,
            args.db,
            dense=not args.bm25,
            mode=args.mode,
            chunk_size=args.chunk_size,
            table_max=args.table_max,
        )


if __name__ == "__main__":
    main()
