#!/usr/bin/env python3
"""
基于 MinerU 清洗结果构建独立实验库（绝不修改原 data/equipment/manuals.sqlite）：

支持两种单变量实验模式：
1. --mode clean  -> 生成 manuals_mineru_v5a.sqlite
   仅替换 10 份 PDF 的清洗正文（沿用原 380 字 / overlap=48 固定切块），验证“纯 MinerU 清洗”的净收益。
2. --mode struct -> 生成 manuals_mineru_v5b.sqlite
   利用 MinerU 真实版面 blocks（title / text / table）做结构化切块：
   - 表格按行边界切分并自动重复表头，绝不腰斩参数表/故障表；
   - 按真实章节标题起新块，保持 ~380 字粒度避免撞上 group_score 双块断崖；
   - 严格不跨物理页，完整保留原 PDF 字节与前端原页预览能力。

示例（在 backend/ 目录下执行）：
  # ① 构建实验 A（纯清洗库）与实验 B（清洗+结构化切块库）
  ../.venv/bin/python scripts/build_mineru_db.py --mode clean  --out-db ../data/equipment/manuals_mineru_v5a.sqlite
  ../.venv/bin/python scripts/build_mineru_db.py --mode struct --out-db ../data/equipment/manuals_mineru_v5b.sqlite

  # ② 跑 100 题全量对照（直接对比 v4_1_all100）
  ../.venv/bin/python tests/eval_golden.py --db ../data/equipment/manuals_mineru_v5a.sqlite \
      --exp v5a_mineru_clean --live --compare ../evaluation/runs/v4_1_all100/summary.json
  ../.venv/bin/python tests/eval_golden.py --db ../data/equipment/manuals_mineru_v5b.sqlite \
      --exp v5b_mineru_struct --live --compare ../evaluation/runs/v4_1_all100/summary.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.config import DATABASE  # noqa: E402
from ragkit import embedding  # noqa: E402
from ragkit.chunk import split_markdown_table as _split_markdown_table, struct_chunk_blocks  # noqa: E402
from ragkit.store import Library, split, words  # noqa: E402

DEFAULT_PARSED_DIR = ROOT / "data" / "mineru_parsed"


# =============================================================================
# 2. 写入独立实验 SQLite 库
# =============================================================================

def insert_prechunked(
    lib: Library,
    *,
    owner: str,
    name: str,
    raw: bytes,
    title: str,
    kind: str,
    scopes: List[str],
    attributes: Dict[str, Any],
    parts: List[Tuple[str, str]],
    dense: bool,
) -> int:
    scopes = sorted(set(scopes))
    scope_json = json.dumps(scopes)
    series = json.dumps([scopes, kind, name])
    sha = hashlib.sha256(raw).hexdigest()
    meta = json.dumps(attributes or {}, sort_keys=True)

    with closing(lib.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        file_id = db.execute(
            """INSERT INTO files(owner,series,revision,name,title,kind,scopes,attributes,sha,raw)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (owner, series, 1, name, title, kind, scope_json, meta, sha, raw),
        ).lastrowid
        for loc, text in parts:
            key = db.execute(
                "INSERT INTO chunks(file_id,loc,text) VALUES(?,?,?)",
                (file_id, loc, text),
            ).lastrowid
            db.execute(
                "INSERT INTO terms(rowid,body) VALUES(?,?)",
                (key, " ".join(words(text))),
            )
        if dense:
            pending = db.execute(
                "SELECT id,text FROM chunks WHERE file_id=? ORDER BY id",
                (file_id,),
            ).fetchall()
            for start in range(0, len(pending), 12):
                batch = pending[start : start + 12]
                vectors = embedding.encode([title + "\n" + p["text"] for p in batch])
                db.executemany(
                    "UPDATE chunks SET vector=?,encoder=? WHERE id=?",
                    (
                        (v.tobytes(), embedding.MODEL, r["id"])
                        for v, r in zip(vectors, batch, strict=True)
                    ),
                )
    return int(file_id)


def load_source_records(src_db: Path) -> Dict[str, Dict[str, Any]]:
    """读取原主库中每份 PDF 最新版本的元数据与原始 bytes（只读，不修改原库）。"""
    if not src_db.exists():
        raise SystemExit(f"找不到源数据库: {src_db}")
    with closing(sqlite3.connect(src_db, timeout=20)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """
            SELECT id, owner, name, title, kind, scopes, attributes, raw, revision
            FROM files f
            WHERE lower(name) LIKE '%.pdf'
              AND NOT EXISTS (
                SELECT 1 FROM files n
                WHERE n.name = f.name AND (n.revision > f.revision OR (n.revision = f.revision AND n.id > f.id))
              )
            ORDER BY name
            """
        ).fetchall()
    return {str(r["name"]): dict(r) for r in rows}


def main() -> None:
    parser = argparse.ArgumentParser(description="从 MinerU 解析结果构建独立对比实验库")
    parser.add_argument("--src-db", type=Path, default=DATABASE, help="源主库路径（只读，默认 manuals.sqlite）")
    parser.add_argument("--parsed-dir", type=Path, default=DEFAULT_PARSED_DIR, help="MinerU .parsed.json 目录")
    parser.add_argument("--out-db", type=Path, required=True, help="新建独立实验库路径")
    parser.add_argument("--mode", choices=["clean", "struct"], required=True, help="clean=纯清洗380字切块 | struct=MinerU结构化切块")
    parser.add_argument("--chunk-size", type=int, default=380, help="目标文本块长度（默认 380）")
    parser.add_argument("--table-max", type=int, default=700, help="struct 模式单表块上限（默认 700）")
    parser.add_argument("--bm25", action="store_true", help="仅建 FTS5，不计算 BGE 向量")
    args = parser.parse_args()

    if args.out_db.resolve() == args.src_db.resolve():
        raise SystemExit("安全拦截：--out-db 不能覆盖源主库 --src-db，请指定独立的实验库文件名！")

    if args.out_db.exists():
        args.out_db.unlink()

    src_records = load_source_records(args.src_db)
    parsed_files = sorted(args.parsed_dir.glob("*.parsed.json"))
    if not parsed_files:
        raise SystemExit(f"在 {args.parsed_dir} 下未找到任何 .parsed.json 文件。")

    lib = Library(args.out_db)
    dense = not args.bm25

    print(f"[开始] mode={args.mode} | dense={dense} | 输出实验库: {args.out_db}")
    print(f"{'文档名':<42} | {'页数':>4} | {'块数':>4} | {'均长':>5} | {'总字数':>7}")
    print("-" * 76)

    total_chunks = 0
    total_chars = 0
    for pf in parsed_files:
        spec = json.loads(pf.read_text(encoding="utf-8"))
        file_name = spec["file_name"]
        rec = src_records.get(file_name)
        if rec is None:
            print(f"[跳过] 源库中未找到: {file_name}")
            continue

        if args.mode == "clean":
            pages = [(p["loc"], p["text"]) for p in spec.get("pages", [])]
            parts = [
                (loc, seg)
                for loc, text in pages
                for seg in split(text, size=args.chunk_size, overlap=48)
            ]
        else:
            parts = struct_chunk_blocks(
                spec.get("blocks", []),
                chunk_size=args.chunk_size,
                overlap=48,
                table_max=args.table_max,
            )

        if not parts:
            print(f"[警告] 无有效分块，跳过: {file_name}")
            continue

        insert_prechunked(
            lib,
            owner=rec["owner"],
            name=rec["name"],
            raw=bytes(rec["raw"]),
            title=rec["title"],
            kind=rec["kind"],
            scopes=json.loads(rec["scopes"]),
            attributes=json.loads(rec["attributes"]),
            parts=parts,
            dense=dense,
        )
        chars = sum(len(t) for _, t in parts)
        avg_len = round(chars / len(parts), 1)
        total_chunks += len(parts)
        total_chars += chars
        short_name = file_name if len(file_name) <= 42 else file_name[:39] + "..."
        print(f"{short_name:<42} | {spec.get('page_count', 0):>4} | {len(parts):>4} | {avg_len:>5} | {chars:>7}")

    print("-" * 76)
    print(f"[完成] 共导入 {len(parsed_files)} 份文档 | 总块数={total_chunks} | 总字数={total_chars} | 库={args.out_db}")


if __name__ == "__main__":
    main()
