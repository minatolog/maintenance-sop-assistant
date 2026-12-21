#!/usr/bin/env python3
"""
一键使用新版结构化切块器重建 manuals.sqlite 全库索引：
- 自动保留每个文档的 PDF 原件 bytes（raw）与元数据；
- 自动合并 data/parsed/*.parsed.json 中已做好的高保真页级清洗（pages / patch_pages）；
- 输出每份手册的切块诊断报告：过滤的目录页、标记的扉页、分块数变化、带章节标题占比；
- 支持 --dry-run 仅预览切块与目录/章节识别结果，不写库。

示例（在 backend/ 下执行）：
  ../.venv/bin/python scripts/reindex_all.py --dry-run
  ../.venv/bin/python scripts/reindex_all.py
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
from ragkit.chunking import chunk_pages  # noqa: E402
from ragkit.extract import extract  # noqa: E402
from ragkit.store import Library  # noqa: E402


def _load_parsed_specs(parsed_dir: Path) -> dict[str, dict]:
    specs: dict[str, dict] = {}
    if not parsed_dir.is_dir():
        return specs
    for p in sorted(parsed_dir.glob("*.parsed.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        fname = data.get("file_name")
        if fname:
            specs[fname] = data
    return specs


def _resolve_pages(row: sqlite3.Row, spec: dict | None) -> tuple[list[tuple[str, str]], str]:
    if spec and "pages" in spec:
        return [(p["loc"], p["text"]) for p in spec["pages"]], "parsed:full"
    base_pages = extract(row["name"], row["raw"])
    if spec and "patch_pages" in spec:
        patches = {p["loc"]: p["text"] for p in spec["patch_pages"]}
        pages = [(loc, patches.get(loc, text)) for loc, text in base_pages]
        existing = {loc for loc, _ in base_pages}
        for loc, text in patches.items():
            if loc not in existing:
                pages.append((loc, text))
        return pages, f"parsed:patch({len(patches)}页)"
    return base_pages, "pdf:raw"


def reindex_all(
    db_path: Path,
    parsed_dir: Path,
    *,
    dense: bool = True,
    dry_run: bool = False,
) -> None:
    specs = _load_parsed_specs(parsed_dir)
    lib = Library(db_path)

    with closing(lib.connect()) as db:
        rows = db.execute(
            """
            SELECT f.id, f.owner, f.series, f.revision, f.name, f.title, f.kind,
                   f.scopes, f.attributes, f.raw,
                   (SELECT COUNT(*) FROM chunks c WHERE c.file_id = f.id) AS old_chunks
            FROM files f
            WHERE NOT EXISTS (
                SELECT 1 FROM files n
                WHERE n.owner = f.owner AND n.series = f.series AND n.revision > f.revision
            )
            ORDER BY f.name ASC, f.id ASC
            """
        ).fetchall()

    if not rows:
        print(f"数据库 {db_path} 中没有可重建的文档。")
        return

    print(
        f"{'[DRY-RUN 预览] ' if dry_run else ''}共发现 {len(rows)} 份活跃文档"
        f"（已匹配 parsed 精修配置 {len(specs)} 份）：\n"
    )

    total_old = 0
    total_new = 0
    total_toc = 0
    total_fm = 0

    for row in rows:
        name = row["name"]
        kind = row["kind"]
        if kind == "维保联系人":
            continue
        spec = specs.get(name)
        pages, source_tag = _resolve_pages(row, spec)
        chunks, stats = chunk_pages(pages, kind=kind, size=560, overlap=80)

        old_cnt = int(row["old_chunks"])
        new_cnt = stats["chunks"]
        sec_cnt = stats["chunks_with_section"]
        sec_pct = (100.0 * sec_cnt / new_cnt) if new_cnt else 0.0
        toc_list = stats["toc_skipped"]
        fm_list = stats["front_matter_pages"]

        total_old += old_cnt
        total_new += new_cnt
        total_toc += len(toc_list)
        total_fm += len(fm_list)

        sample_secs = list(dict.fromkeys(c["section"] for c in chunks if c["section"]))[:4]

        print(f"• {name} [{source_tag}]")
        print(
            f"  页数={stats['total_pages']} | 分块 {old_cnt} -> {new_cnt} "
            f"| 章节覆盖 {sec_cnt}/{new_cnt} ({sec_pct:.0f}%)"
        )
        print(
            f"  过滤目录页({len(toc_list)}): {toc_list or '无'} "
            f"| 降权扉页({len(fm_list)}): {fm_list or '无'}"
        )
        if sample_secs:
            print(f"  章节样例: {' | '.join(sample_secs)}")

        if not dry_run:
            scopes = json.loads(row["scopes"])
            attributes = json.loads(row["attributes"])
            try:
                new_id = lib.put(
                    row["owner"],
                    name,
                    row["raw"],
                    title=row["title"],
                    kind=kind,
                    scopes=scopes,
                    attributes=attributes,
                    dense=dense,
                    pages=pages,
                    force=True,
                )
            except (ImportError, OSError):
                print("  [提示] 本地 BGE 模型不可用，回退为仅重建 FTS5。")
                new_id = lib.put(
                    row["owner"],
                    name,
                    row["raw"],
                    title=row["title"],
                    kind=kind,
                    scopes=scopes,
                    attributes=attributes,
                    dense=False,
                    pages=pages,
                    force=True,
                )
            print(f"  ✓ 已重建写入 file_id={new_id}")

    print("\n" + "=" * 68)
    print(
        f"汇总: 总分块 {total_old} -> {total_new} | 共过滤纯目录页 {total_toc} 页 "
        f"| 共标记降权扉页 {total_fm} 页"
    )
    print("=" * 68)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DATABASE, help="SQLite 数据库路径")
    parser.add_argument(
        "--parsed-dir",
        type=Path,
        default=ROOT / "data" / "parsed",
        help="精修 .parsed.json 目录",
    )
    parser.add_argument("--bm25", action="store_true", help="仅重建 FTS5，不计算 BGE 向量")
    parser.add_argument("--dry-run", action="store_true", help="仅打印切块诊断，不写入数据库")
    args = parser.parse_args()
    reindex_all(
        args.db,
        args.parsed_dir,
        dense=not args.bm25,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
