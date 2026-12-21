#!/usr/bin/env python3
"""
将高保真解析后的 `.parsed.json` 重新入库到 manuals.sqlite：
- 保留数据库里原有的 PDF 原件 bytes（raw）、owner、title、kind、scopes、attributes；
- 用 `.parsed.json` 的逐页干净文本重建分块、FTS5 全文索引与本地 BGE 向量索引（新 revision）；
- 原页 PNG 预览与引用溯源完全保持正常。

示例（在 backend/ 下执行）：
  ../.venv/bin/python scripts/apply_parsed.py ../data/parsed/09_商用冷藏展示柜_澳柯玛_SC-386.parsed.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.config import DATABASE  # noqa: E402
from ragkit.extract import extract  # noqa: E402
from ragkit.store import Library  # noqa: E402


def apply_parsed(parsed_path: Path, db_path: Path, *, dense: bool = True) -> None:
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
        raise SystemExit(f"在 {db_path} 中未找到原文件记录: {file_name}")

    if "pages" in spec:
        pages = [(p["loc"], p["text"]) for p in spec["pages"]]
    elif "patch_pages" in spec:
        # 仅替换指定的脏页/复杂表格页，其余干净页面保留原 PDF 抽取结果
        patches = {p["loc"]: p["text"] for p in spec["patch_pages"]}
        base_pages = extract(row["name"], row["raw"])
        pages = [(loc, patches.get(loc, text)) for loc, text in base_pages]
        existing_locs = {loc for loc, _ in base_pages}
        for loc, text in patches.items():
            if loc not in existing_locs:
                pages.append((loc, text))
    else:
        raise SystemExit(f"{parsed_path} 必须包含 pages 或 patch_pages 字段")

    lib = Library(db_path)
    scopes = json.loads(row["scopes"])
    attributes = json.loads(row["attributes"])
    try:
        new_id = lib.put(
            row["owner"],
            row["name"],
            row["raw"],
            title=row["title"],
            kind=row["kind"],
            scopes=scopes,
            attributes=attributes,
            dense=dense,
            pages=pages,
        )
    except (ImportError, OSError):
        print("[提示] 本地 BGE 模型不可用，回退为仅重建 FTS5 索引。")
        new_id = lib.put(
            row["owner"],
            row["name"],
            row["raw"],
            title=row["title"],
            kind=row["kind"],
            scopes=scopes,
            attributes=attributes,
            dense=False,
            pages=pages,
        )
    doc = lib.read(row["owner"], new_id)
    print(
        f"✓ 重建索引完成: {file_name} | file_id={new_id} | revision={doc['revision']} "
        f"| 页数={doc['pages']} | 分块数={len(doc['parts'])} | scopes={doc['scopes']}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parsed_json", type=Path, help=".parsed.json 文件路径")
    parser.add_argument("--db", type=Path, default=DATABASE, help="SQLite 数据库路径")
    parser.add_argument("--bm25", action="store_true", help="仅重建 FTS5，不计算 BGE 向量")
    args = parser.parse_args()
    apply_parsed(args.parsed_json, args.db, dense=not args.bm25)


if __name__ == "__main__":
    main()
