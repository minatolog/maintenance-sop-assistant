#!/usr/bin/env python3
"""
10 份新设备 PDF 泛化盲测建库脚本（绝不修改主库 data/equipment/manuals.sqlite）

流程：
1. --build-raw
   扫描 data/blind_pdfs/*.pdf，自动解析元数据并生成 data/blind_manifest.json，
   使用原生 pypdfium2（extract.py）+ 380 字切块 + BGE 向量构建裸盲测库：
   data/equipment/manuals_blind_raw.sqlite
   同时输出每份 PDF 的裸解析体检表（页数、总字数、疑似转曲/扫描漏字页数）。

2. 跑 MinerU 批处理清洗（复用已有 scripts/mineru_batch.py）：
   ../.venv/bin/python scripts/mineru_batch.py \
       --pdf-dir ../data/blind_pdfs \
       --out-dir ../data/blind_mineru_output \
       --parsed-dir ../data/blind_mineru_parsed

3. --build-mineru
   使用完全相同的 manifest 元数据（owner/scopes/title/brand/name），
   将 MinerU 清洗后的 10 份文档导入独立对比库：
   data/equipment/manuals_blind_mineru.sqlite
   同时打印「裸 pypdfium2 字数 vs MinerU 清洗字数」对照表。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from ragkit import embedding  # noqa: E402
from ragkit.extract import extract, page_count  # noqa: E402
from ragkit.store import Library, PUBLIC, split, words  # noqa: E402

DEFAULT_PDF_DIR = ROOT / "data" / "blind_pdfs"
DEFAULT_MANIFEST = ROOT / "data" / "blind_manifest.json"
DEFAULT_RAW_DB = ROOT / "data" / "equipment" / "manuals_blind_raw.sqlite"
DEFAULT_MINERU_DIR = ROOT / "data" / "blind_mineru_parsed"
DEFAULT_MINERU_DB = ROOT / "data" / "equipment" / "manuals_blind_mineru.sqlite"
DEFAULT_MINERU_STRUCT_DB = ROOT / "data" / "equipment" / "manuals_blind_mineru_struct.sqlite"
DEFAULT_MINERU_PC_DB = ROOT / "data" / "equipment" / "manuals_blind_mineru_pc.sqlite"


def _parse_pdf_meta(pdf_path: Path, idx: int) -> Dict[str, Any]:
    """
    兼容命名：
    - 标准 4 段：11_变频器_ABB_ACS510.pdf -> category=变频器, brand=ABB, code=ACS510
    - 任意文件名：自动提取英数型号片段，找不到则回退 BLIND-XX
    """
    stem = pdf_path.stem
    parts = [p.strip() for p in stem.split("_") if p.strip()]
    category = ""
    brand = ""
    code = ""

    if len(parts) >= 4 and re.fullmatch(r"\d{1,3}", parts[0]):
        category = parts[1]
        brand = parts[2]
        code = "_".join(parts[3:]).upper()
    elif len(parts) >= 3 and re.fullmatch(r"\d{1,3}", parts[0]):
        category = parts[1]
        code = parts[2].upper()
    else:
        m = re.search(r"[A-Za-z][A-Za-z0-9\-]{2,24}", stem)
        code = m.group(0).upper() if m else f"BLIND-{idx:02d}"
        category = stem

    # 清洗 code，确保符合型号格式
    clean_code = re.sub(r"[^A-Z0-9._-]", "-", code).strip("-")
    if not clean_code or not re.match(r"^[A-Z0-9]", clean_code):
        clean_code = f"BLIND-{idx:02d}"

    title_parts = [p for p in (brand, clean_code) if p]
    title_head = " ".join(title_parts) if title_parts else clean_code
    title = f"{title_head} · {category}" if category and category != stem else stem
    name = category or stem

    return {
        "file_name": pdf_path.name,
        "code": clean_code,
        "brand": brand,
        "name": name,
        "title": title,
        "kind": "使用手册",
        "scopes": [clean_code],
    }


def build_raw(pdf_dir: Path, out_db: Path, manifest_path: Path, *, dense: bool) -> None:
    if not pdf_dir.exists():
        raise SystemExit(f"找不到盲测 PDF 目录: {pdf_dir}")
    pdf_files = sorted(pdf_dir.glob("*.pdf"))
    if not pdf_files:
        raise SystemExit(f"{pdf_dir} 下没有找到任何 .pdf 文件。")

    if out_db.exists():
        out_db.unlink()
    lib = Library(out_db)

    manifest: List[Dict[str, Any]] = []
    print(f"[裸盲测建库] 共发现 {len(pdf_files)} 份 PDF | dense={dense} | 输出: {out_db}")
    print(f"{'文件名':<38} | {'型号':<14} | {'总页':>4} | {'有效页':>5} | {'裸抽字数':>8} | {'疑似漏字页':>8}")
    print("-" * 92)

    for idx, pdf_path in enumerate(pdf_files, start=1):
        meta = _parse_pdf_meta(pdf_path, idx)
        raw = pdf_path.read_bytes()
        total_pages = page_count(raw)
        try:
            extracted = extract(pdf_path.name, raw)
            raw_chars = sum(len(t) for _, t in extracted)
            valid_pages = len(extracted)
            low_pages = (total_pages - valid_pages) + sum(1 for _, t in extracted if len(t.strip()) < 80)
            lib.put(
                PUBLIC,
                pdf_path.name,
                raw,
                title=meta["title"],
                kind=meta["kind"],
                scopes=meta["scopes"],
                attributes={"name": meta["name"], "brand": meta["brand"]},
                dense=dense,
            )
            status_note = ""
        except ValueError as exc:
            # 纯扫描件 PDF（pypdfium2 抽不出任何字）：记录在案，不中断其他文件
            raw_chars = 0
            valid_pages = 0
            low_pages = total_pages
            status_note = f" [纯扫描件/无文字层: {exc}]"

        meta.update({
            "total_pages": total_pages,
            "raw_valid_pages": valid_pages,
            "raw_chars": raw_chars,
            "raw_low_text_pages": low_pages,
        })
        manifest.append(meta)
        short = pdf_path.name if len(pdf_path.name) <= 38 else pdf_path.name[:35] + "..."
        print(
            f"{short:<38} | {meta['code']:<14} | {total_pages:>4} | {valid_pages:>5} "
            f"| {raw_chars:>8} | {low_pages:>8}{status_note}"
        )

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print("-" * 92)
    print(f"✓ 裸盲测库完成: {out_db}")
    print(f"✓ 元数据清单已保存: {manifest_path}")


def build_mineru(
    pdf_dir: Path,
    parsed_dir: Path,
    out_db: Path,
    manifest_path: Path,
    *,
    dense: bool,
) -> None:
    if not manifest_path.exists():
        raise SystemExit(f"请先运行 --build-raw 生成元数据清单: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    if out_db.exists():
        out_db.unlink()
    lib = Library(out_db)

    print(f"[MinerU 盲测建库] 共 {len(manifest)} 份 | dense={dense} | 输出: {out_db}")
    print(f"{'文件名':<38} | {'裸抽字数':>8} | {'MinerU字数':>10} | {'字数变化':>9} | {'分块数':>5}")
    print("-" * 84)

    for meta in manifest:
        file_name = meta["file_name"]
        pdf_path = pdf_dir / file_name
        parsed_path = parsed_dir / f"{Path(file_name).stem}.parsed.json"
        if not pdf_path.exists():
            print(f"[跳过] 缺少原件 PDF: {file_name}")
            continue
        if not parsed_path.exists():
            print(f"[跳过] 缺少 MinerU 解析稿: {parsed_path.name}")
            continue

        spec = json.loads(parsed_path.read_text(encoding="utf-8"))
        pages = [(p["loc"], p["text"]) for p in spec.get("pages", []) if str(p.get("text") or "").strip()]
        mineru_chars = sum(len(t) for _, t in pages)
        raw_chars = int(meta.get("raw_chars") or 0)
        if raw_chars > 0:
            diff_str = f"{(mineru_chars - raw_chars) / raw_chars * 100:+8.1f}%"
        else:
            diff_str = "  +∞(扫)"

        new_id = lib.put(
            PUBLIC,
            file_name,
            pdf_path.read_bytes(),
            title=meta["title"],
            kind=meta["kind"],
            scopes=meta["scopes"],
            attributes={"name": meta["name"], "brand": meta["brand"]},
            dense=dense,
            pages=pages,
        )
        doc = lib.read(PUBLIC, new_id)
        short = file_name if len(file_name) <= 38 else file_name[:35] + "..."
        print(f"{short:<38} | {raw_chars:>8} | {mineru_chars:>10} | {diff_str:>9} | {len(doc['parts']):>5}")

    print("-" * 84)
    print(f"✓ MinerU 盲测库完成: {out_db}")


def build_mineru_struct(
    pdf_dir: Path,
    parsed_dir: Path,
    out_db: Path,
    manifest_path: Path,
    *,
    dense: bool,
    chunk_size: int = 380,
    table_max: int = 700,
) -> None:
    """使用 MinerU 真实版面 blocks（表格按行保表头 + 真实标题起块）构建盲测结构化切块库。"""
    if not manifest_path.exists():
        raise SystemExit(f"请先运行 --build-raw 生成元数据清单: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    # 复用 build_mineru_db.py 中与旧 10 份完全一致的结构化切块逻辑（严格控制变量）
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    from build_mineru_db import insert_prechunked, struct_chunk_blocks

    if out_db.exists():
        out_db.unlink()
    lib = Library(out_db)

    print(
        f"[MinerU 结构化切块盲测建库] 共 {len(manifest)} 份 | dense={dense} "
        f"| chunk_size={chunk_size} table_max={table_max} | 输出: {out_db}"
    )
    print(f"{'文件名':<38} | {'页数':>4} | {'块数':>5} | {'均长':>5} | {'总字数':>8}")
    print("-" * 74)

    total_chunks = 0
    total_chars = 0
    for meta in manifest:
        file_name = meta["file_name"]
        pdf_path = pdf_dir / file_name
        parsed_path = parsed_dir / f"{Path(file_name).stem}.parsed.json"
        if not pdf_path.exists() or not parsed_path.exists():
            print(f"[跳过] 缺少文件或解析稿: {file_name}")
            continue

        spec = json.loads(parsed_path.read_text(encoding="utf-8"))
        parts = struct_chunk_blocks(
            spec.get("blocks", []),
            chunk_size=chunk_size,
            overlap=48,
            table_max=table_max,
        )
        if not parts:
            print(f"[警告] 无有效分块，跳过: {file_name}")
            continue

        insert_prechunked(
            lib,
            owner=PUBLIC,
            name=file_name,
            raw=pdf_path.read_bytes(),
            title=meta["title"],
            kind=meta["kind"],
            scopes=meta["scopes"],
            attributes={"name": meta["name"], "brand": meta["brand"]},
            parts=parts,
            dense=dense,
        )
        chars = sum(len(t) for _, t in parts)
        avg_len = round(chars / len(parts), 1)
        total_chunks += len(parts)
        total_chars += chars
        short = file_name if len(file_name) <= 38 else file_name[:35] + "..."
        print(f"{short:<38} | {spec.get('page_count', 0):>4} | {len(parts):>5} | {avg_len:>5} | {chars:>8}")

    print("-" * 74)
    print(f"✓ MinerU 结构化切块盲测库完成: {out_db}（总块数={total_chunks}, 总字数={total_chars}）")


def _parent_child_chunks(
    blocks: List[Dict[str, Any]],
    *,
    child_size: int = 160,
    child_overlap: int = 32,
    table_child_max: int = 280,
) -> List[Tuple[str, str, str]]:
    """
    精细父子切块（Small-to-Big + 章节上下文锚定）：
    - 子块（Child，用于精准检索）：普通正文切至 ~160 字（overlap 32），表格按行边界切至 ~280 字并重复表头；
    - 索引增强文本（index_text，用于 FTS5 + BGE 向量）：自动附带所属真实 MinerU 章节标题（跨页延续），避免小块丢失语境；
    - 父块（Parent，用于喂给 LLM）：线上 build_context() 命中子块后自动回溯合并整页父上下文，无需改动任何线上代码。
    返回 [(loc, clean_child_text, index_text), ...]
    """
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    from build_mineru_db import _split_markdown_table

    by_page: Dict[int, List[Dict[str, Any]]] = {}
    for blk in blocks:
        by_page.setdefault(int(blk.get("page") or 1), []).append(blk)

    results: List[Tuple[str, str, str]] = []
    cur_section = ""

    for page_no in sorted(by_page):
        loc = f"第 {page_no} 页"
        buf: List[str] = []
        buf_len = 0

        def _flush_text() -> None:
            nonlocal buf, buf_len
            if not buf:
                return
            joined = "\n".join(buf).strip()
            buf = []
            buf_len = 0
            if not joined:
                return
            for seg in split(joined, size=child_size, overlap=child_overlap):
                seg = seg.strip()
                if not seg:
                    continue
                idx_txt = (
                    f"{cur_section}\n{seg}"
                    if cur_section and cur_section not in seg
                    else seg
                )
                results.append((loc, seg, idx_txt))

        for blk in by_page[page_no]:
            btype = str(blk.get("type") or "text").lower()
            text = str(blk.get("text") or "").strip()
            if not text:
                continue

            if btype == "table":
                _flush_text()
                for tc in _split_markdown_table(text, max_chars=table_child_max):
                    tc = tc.strip()
                    if not tc:
                        continue
                    idx_txt = (
                        f"{cur_section}\n{tc}"
                        if cur_section and cur_section not in tc
                        else tc
                    )
                    results.append((loc, tc, idx_txt))
                continue

            if btype == "title":
                if buf_len >= 60:
                    _flush_text()
                clean_title = text.lstrip("# ").strip()
                if 2 <= len(clean_title) <= 36 and not clean_title.startswith("图 "):
                    cur_section = clean_title
                buf.append(text)
                buf_len += len(text) + 1
                continue

            if buf and buf_len + len(text) + 1 > child_size:
                _flush_text()
            if len(text) > child_size:
                _flush_text()
                for seg in split(text, size=child_size, overlap=child_overlap):
                    seg = seg.strip()
                    if not seg:
                        continue
                    idx_txt = (
                        f"{cur_section}\n{seg}"
                        if cur_section and cur_section not in seg
                        else seg
                    )
                    results.append((loc, seg, idx_txt))
            else:
                buf.append(text)
                buf_len += len(text) + 1

        _flush_text()

    return results


def build_mineru_pc(
    pdf_dir: Path,
    parsed_dir: Path,
    out_db: Path,
    manifest_path: Path,
    *,
    dense: bool,
    child_size: int = 160,
    table_child_max: int = 280,
) -> None:
    """构建精细父子切块盲测库（160字细子块+章节上下文索引 -> 命中后回溯整页父块）。"""
    if not manifest_path.exists():
        raise SystemExit(f"请先运行 --build-raw 生成元数据清单: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    if out_db.exists():
        out_db.unlink()
    lib = Library(out_db)

    print(
        f"[MinerU 父子切块盲测建库] 共 {len(manifest)} 份 | dense={dense} "
        f"| child_size={child_size} table_child_max={table_child_max} | 输出: {out_db}"
    )
    print(f"{'文件名':<38} | {'页数':>4} | {'子块数':>6} | {'均长':>5} | {'总字数':>8}")
    print("-" * 76)

    total_chunks = 0
    total_chars = 0
    for meta in manifest:
        file_name = meta["file_name"]
        pdf_path = pdf_dir / file_name
        parsed_path = parsed_dir / f"{Path(file_name).stem}.parsed.json"
        if not pdf_path.exists() or not parsed_path.exists():
            print(f"[跳过] 缺少文件或解析稿: {file_name}")
            continue

        spec = json.loads(parsed_path.read_text(encoding="utf-8"))
        triples = _parent_child_chunks(
            spec.get("blocks", []),
            child_size=child_size,
            child_overlap=32,
            table_child_max=table_child_max,
        )
        if not triples:
            print(f"[警告] 无有效子块，跳过: {file_name}")
            continue

        raw = pdf_path.read_bytes()
        scopes = sorted(set(meta["scopes"]))
        scope_json = json.dumps(scopes)
        series = json.dumps([scopes, meta["kind"], file_name])
        sha = hashlib.sha256(raw).hexdigest()
        attr_json = json.dumps({"name": meta["name"], "brand": meta["brand"]}, sort_keys=True)

        with closing(lib.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            file_id = db.execute(
                """INSERT INTO files(owner,series,revision,name,title,kind,scopes,attributes,sha,raw)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (PUBLIC, series, 1, file_name, meta["title"], meta["kind"], scope_json, attr_json, sha, raw),
            ).lastrowid
            inserted_ids: List[int] = []
            for loc, clean_text, index_text in triples:
                cid = db.execute(
                    "INSERT INTO chunks(file_id,loc,text) VALUES(?,?,?)",
                    (file_id, loc, clean_text),
                ).lastrowid
                db.execute(
                    "INSERT INTO terms(rowid,body) VALUES(?,?)",
                    (cid, " ".join(words(index_text))),
                )
                inserted_ids.append(int(cid))
            if dense:
                for start in range(0, len(triples), 24):
                    batch_t = triples[start : start + 24]
                    batch_ids = inserted_ids[start : start + 24]
                    vectors = embedding.encode([meta["title"] + "\n" + t[2] for t in batch_t])
                    db.executemany(
                        "UPDATE chunks SET vector=?,encoder=? WHERE id=?",
                        (
                            (v.tobytes(), embedding.MODEL, cid)
                            for v, cid in zip(vectors, batch_ids, strict=True)
                        ),
                    )

        chars = sum(len(t[1]) for t in triples)
        avg_len = round(chars / len(triples), 1)
        total_chunks += len(triples)
        total_chars += chars
        short = file_name if len(file_name) <= 38 else file_name[:35] + "..."
        print(f"{short:<38} | {spec.get('page_count', 0):>4} | {len(triples):>6} | {avg_len:>5} | {chars:>8}")

    print("-" * 76)
    print(f"✓ MinerU 父子切块盲测库完成: {out_db}（总子块数={total_chunks}, 总字数={total_chars}）")


def main() -> None:
    parser = argparse.ArgumentParser(description="10 份新 PDF 泛化盲测建库工具")
    parser.add_argument("--pdf-dir", type=Path, default=DEFAULT_PDF_DIR)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--raw-db", type=Path, default=DEFAULT_RAW_DB)
    parser.add_argument("--parsed-dir", type=Path, default=DEFAULT_MINERU_DIR)
    parser.add_argument("--mineru-db", type=Path, default=DEFAULT_MINERU_DB)
    parser.add_argument("--mineru-struct-db", type=Path, default=DEFAULT_MINERU_STRUCT_DB)
    parser.add_argument("--mineru-pc-db", type=Path, default=DEFAULT_MINERU_PC_DB)
    parser.add_argument("--build-raw", action="store_true", help="构建裸 pypdfium2 盲测库并生成体检清单")
    parser.add_argument("--build-mineru", action="store_true", help="构建 MinerU 清洗盲测库并对比字数")
    parser.add_argument("--build-mineru-struct", action="store_true", help="构建 MinerU 清洗+结构化切块盲测库")
    parser.add_argument("--build-mineru-pc", action="store_true", help="构建 MinerU 清洗+精细父子切块盲测库")
    parser.add_argument("--bm25", action="store_true", help="仅建 FTS5，不计算 BGE 向量")
    args = parser.parse_args()

    if not any((args.build_raw, args.build_mineru, args.build_mineru_struct, args.build_mineru_pc)):
        raise SystemExit("请指定 --build-raw、--build-mineru、--build-mineru-struct 或 --build-mineru-pc")

    dense = not args.bm25
    if args.build_raw:
        build_raw(args.pdf_dir, args.raw_db, args.manifest, dense=dense)
    if args.build_mineru:
        build_mineru(args.pdf_dir, args.parsed_dir, args.mineru_db, args.manifest, dense=dense)
    if args.build_mineru_struct:
        build_mineru_struct(args.pdf_dir, args.parsed_dir, args.mineru_struct_db, args.manifest, dense=dense)
    if args.build_mineru_pc:
        build_mineru_pc(args.pdf_dir, args.parsed_dir, args.mineru_pc_db, args.manifest, dense=dense)


if __name__ == "__main__":
    main()
