#!/usr/bin/env python3
"""
MinerU v4 Cloud API 批量 PDF 清洗脚本（不占本机算力，不污染主库）

功能：
1. 默认直接从 data/equipment/manuals.sqlite 读取全部最新版本的原始 PDF（也支持 --pdf-dir 指定目录）。
2. 调用 MinerU v4 Cloud API（默认 model_version=vlm）批量上传、轮询进度、下载并解压结果到 data/mineru_output/。
3. 自动将 MinerU 输出的 *_content_list.json 转为带物理页码和干净 Markdown 表格的
   data/mineru_parsed/<文件名>.parsed.json（同时保留结构化 blocks，供“纯清洗 v5a”与“结构化切块 v5b”复用）。
4. 支持断点续跑（已解析的文档自动跳过，--resume-batch 可断点续拉，--convert-only 可本地秒级重转格式）。

准备步骤：
  在项目根目录 .env 中添加一行（或通过环境变量导出）：
    MINERU_API_KEY=你的MinerU_Token
  （Token 申请地址：https://mineru.net/apiManage/token）

常用命令（在 backend/ 目录下，激活 .venv 后执行）：
  # ① 先只拿 1 份文档试跑验证 API 通畅（例如 09 号冷柜）
  ../.venv/bin/python scripts/mineru_batch.py --only 09_

  # ② 批量清洗全部 10 份 PDF（已跑完的会自动跳过）
  ../.venv/bin/python scripts/mineru_batch.py

  # ③ 如果中途断网，用上次保存的 batch_id 断点续拉（不重传、不扣重复额度）
  ../.venv/bin/python scripts/mineru_batch.py --resume-batch

  # ④ 本地调整 Markdown 转换规则后，不调 API 直接重转 parsed.json
  ../.venv/bin/python scripts/mineru_batch.py --convert-only
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sqlite3
import sys
import time
import zipfile
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.config import DATABASE  # noqa: E402

API_BASE = "https://mineru.net/api/v4"
DEFAULT_OUT_DIR = ROOT / "data" / "mineru_output"
DEFAULT_PARSED_DIR = ROOT / "data" / "mineru_parsed"


# =============================================================================
# 1. 配置与输入读取
# =============================================================================

def mineru_key() -> str:
    """从环境变量或项目根目录 .env 读取 MINERU_API_KEY。"""
    if "MINERU_API_KEY" in os.environ:
        return os.environ["MINERU_API_KEY"].strip()
    try:
        with (ROOT / ".env").open(encoding="utf-8") as env:
            for line in env:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                name, _, value = line.partition("=")
                if name.strip() == "MINERU_API_KEY":
                    return value.strip().strip("'\"")
    except OSError:
        pass
    return ""


def load_pdfs_from_db(db_path: Path, only: Optional[str] = None) -> List[Tuple[str, bytes]]:
    """从 manuals.sqlite 提取每份 PDF 最新版本的原件 bytes。"""
    if not db_path.exists():
        raise SystemExit(f"找不到数据库: {db_path}")
    with closing(sqlite3.connect(db_path, timeout=20)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """
            SELECT name, raw FROM files f
            WHERE lower(name) LIKE '%.pdf'
              AND NOT EXISTS (
                SELECT 1 FROM files n
                WHERE n.name = f.name AND (n.revision > f.revision OR (n.revision = f.revision AND n.id > f.id))
              )
            ORDER BY name
            """
        ).fetchall()
    pdfs: List[Tuple[str, bytes]] = []
    for r in rows:
        name = str(r["name"])
        if only and only.lower() not in name.lower():
            continue
        pdfs.append((name, bytes(r["raw"])))
    return pdfs


def load_pdfs_from_dir(pdf_dir: Path, only: Optional[str] = None) -> List[Tuple[str, bytes]]:
    if not pdf_dir.exists():
        raise SystemExit(f"找不到 PDF 目录: {pdf_dir}")
    pdfs: List[Tuple[str, bytes]] = []
    for p in sorted(pdf_dir.glob("*.pdf")):
        if only and only.lower() not in p.name.lower():
            continue
        pdfs.append((p.name, p.read_bytes()))
    return pdfs


# =============================================================================
# 2. HTML 表格 -> Markdown 表格转换（处理 colspan / rowspan）
# =============================================================================

class _HTMLTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: List[List[Tuple[str, int, int]]] = []
        self._cur_row: Optional[List[Tuple[str, int, int]]] = None
        self._in_cell = False
        self._buf: List[str] = []
        self._colspan = 1
        self._rowspan = 1

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t == "tr":
            self._cur_row = []
        elif t in ("td", "th"):
            self._in_cell = True
            self._buf = []
            amap = dict(attrs)
            self._colspan = self._safe_span(amap.get("colspan"))
            self._rowspan = self._safe_span(amap.get("rowspan"))
        elif t == "br" and self._in_cell:
            self._buf.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._in_cell = False
            text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            text = text.replace("|", "\\|")
            if self._cur_row is not None:
                self._cur_row.append((text, self._colspan, self._rowspan))
        elif t == "tr" and self._cur_row is not None:
            if self._cur_row:
                self.rows.append(self._cur_row)
            self._cur_row = None

    def handle_data(self, data: str) -> None:
        if self._in_cell and data:
            self._buf.append(data)

    @staticmethod
    def _safe_span(val: Optional[str]) -> int:
        try:
            n = int(val or 1)
            return max(1, min(n, 30))
        except ValueError:
            return 1


def html_table_to_markdown(html: str) -> str:
    """将 MinerU 输出的 HTML 表格展开为规整 Markdown 表格（兼容合并单元格）。"""
    if not html or "<table" not in html.lower():
        return html.strip()
    parser = _HTMLTableParser()
    parser.feed(html)
    if not parser.rows:
        return re.sub(r"<[^>]+>", " ", html).strip()

    # 展开 colspan / rowspan 到二维网格
    grid: List[List[Optional[str]]] = []
    for r_idx, row in enumerate(parser.rows):
        while len(grid) <= r_idx:
            grid.append([])
        c_idx = 0
        for text, cspan, rspan in row:
            while c_idx < len(grid[r_idx]) and grid[r_idx][c_idx] is not None:
                c_idx += 1
            for dr in range(rspan):
                while len(grid) <= r_idx + dr:
                    grid.append([])
                while len(grid[r_idx + dr]) < c_idx + cspan:
                    grid[r_idx + dr].append(None)
                for dc in range(cspan):
                    # 纵向合并单元格重复填入文本，防止后续分块或检索丢失归属值
                    grid[r_idx + dr][c_idx + dc] = text
            c_idx += cspan

    max_cols = max((len(r) for r in grid), default=0)
    if max_cols == 0:
        return ""
    norm_rows = [[(cell or "") for cell in (r + [""] * (max_cols - len(r)))] for r in grid]

    lines = [
        "| " + " | ".join(norm_rows[0]) + " |",
        "| " + " | ".join(["---"] * max_cols) + " |",
    ]
    for row in norm_rows[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


# =============================================================================
# 3. MinerU 输出目录 -> 标准 .parsed.json（pages + blocks）
# =============================================================================

_DISCARD_TYPES = {"header", "footer", "page_number", "page_footnote", "aside_text", "discarded"}


def _join_list_or_str(val: Any) -> str:
    if isinstance(val, list):
        return " ".join(str(x).strip() for x in val if str(x).strip())
    return str(val or "").strip()


def convert_mineru_dir_to_parsed(
    extract_dir: Path,
    file_name: str,
    out_path: Optional[Path],
    *,
    page_offset: int = 0,
) -> Dict[str, Any]:
    """
    将 MinerU 解压目录中的 *_content_list.json 转换为：
    - pages: [{"loc": "第 N 页", "text": "..."}]（直接兼容 apply_parsed.py）
    - blocks: [{"page": N, "loc": "第 N 页", "type": "title|text|table|equation|image", "level": ..., "text": "..."}]
    支持 page_offset（超长 PDF 自动分段解析后还原真实物理页码）。
    """
    content_files = sorted(extract_dir.rglob("*_content_list.json"))
    if not content_files:
        content_files = sorted(extract_dir.rglob("*_content_list_v2.json"))

    blocks: List[Dict[str, Any]] = []
    pages_map: Dict[int, List[str]] = {}

    if content_files:
        raw_items = json.loads(content_files[0].read_text(encoding="utf-8"))
        # 兼容 v1 (flat list) 与 v2 (list of pages)
        flat_items: List[Tuple[int, Dict[str, Any]]] = []
        if raw_items and isinstance(raw_items[0], list):
            for p_idx, page_items in enumerate(raw_items):
                for it in page_items:
                    if isinstance(it, dict):
                        flat_items.append((p_idx, it))
        else:
            for it in raw_items:
                if isinstance(it, dict):
                    flat_items.append((int(it.get("page_idx", 0)), it))

        for page_idx, item in flat_items:
            btype = str(item.get("type") or "text").lower()
            if btype in _DISCARD_TYPES:
                continue

            page_no = page_offset + page_idx + 1
            loc = f"第 {page_no} 页"
            rendered = ""
            norm_type = btype
            level: Optional[int] = None

            if btype in ("text", "title"):
                txt = str(item.get("text") or "").strip()
                if not txt:
                    continue
                tlevel = item.get("text_level")
                if tlevel is not None or btype == "title":
                    norm_type = "title"
                    try:
                        level = max(1, min(int(tlevel or 1), 6))
                    except (TypeError, ValueError):
                        level = 1
                    rendered = f"{'#' * level} {txt}"
                else:
                    norm_type = "text"
                    rendered = txt
            elif btype == "table":
                caption = _join_list_or_str(item.get("table_caption"))
                body = html_table_to_markdown(str(item.get("table_body") or ""))
                footnote = _join_list_or_str(item.get("table_footnote"))
                parts = [p for p in (caption, body, footnote) if p]
                rendered = "\n".join(parts)
            elif btype == "equation":
                rendered = str(item.get("text") or "").strip()
            elif btype == "image":
                caption = _join_list_or_str(item.get("image_caption") or item.get("img_caption"))
                footnote = _join_list_or_str(item.get("image_footnote") or item.get("img_footnote"))
                parts = [p for p in (caption, footnote) if p]
                rendered = "\n".join(parts)
            else:
                rendered = str(item.get("text") or "").strip()

            rendered = rendered.strip()
            if not rendered:
                continue

            blocks.append({
                "page": page_no,
                "loc": loc,
                "type": norm_type,
                "level": level,
                "text": rendered,
            })
            pages_map.setdefault(page_no, []).append(rendered)
    else:
        # 兜底：仅有 full.md 时整份作为第 page_offset+1 页
        md_files = sorted(extract_dir.rglob("*.md"))
        if not md_files:
            raise RuntimeError(f"未在 {extract_dir} 中找到 content_list.json 或 .md 文件")
        full_md = md_files[0].read_text(encoding="utf-8").strip()
        pno = page_offset + 1
        pages_map[pno] = [full_md]
        blocks.append({"page": pno, "loc": f"第 {pno} 页", "type": "text", "level": None, "text": full_md})

    pages = [
        {"loc": f"第 {p} 页", "text": "\n\n".join(chunks)}
        for p, chunks in sorted(pages_map.items())
    ]
    parsed_doc = {
        "file_name": file_name,
        "source": "mineru_api_v4",
        "page_count": len(pages),
        "block_count": len(blocks),
        "pages": pages,
        "blocks": blocks,
    }
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(parsed_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return parsed_doc


def split_pdf_for_mineru(raw: bytes, max_pages: int = 180) -> List[Tuple[int, int, bytes]]:
    """
    若 PDF 超过 max_pages（MinerU 云端单文件上限 200 页），使用 pypdfium2 无损切分为多段。
    返回 [(start_0based, end_exclusive, part_bytes), ...]
    """
    import pypdfium2 as pdf

    with pdf.PdfDocument(raw) as src:
        total = len(src)
        if total <= max_pages:
            return [(0, total, raw)]
        parts: List[Tuple[int, int, bytes]] = []
        for start in range(0, total, max_pages):
            end = min(start + max_pages, total)
            dst = pdf.PdfDocument.new()
            dst.import_pages(src, pages=list(range(start, end)))
            buf = io.BytesIO()
            dst.save(buf)
            dst.close()
            parts.append((start, end, buf.getvalue()))
        return parts


def stitch_parsed_parts(file_name: str, part_docs: List[Tuple[int, Dict[str, Any]]], out_path: Path) -> Dict[str, Any]:
    """将分段解析的多个 parsed_doc 按真实物理页码合并为一份完整 .parsed.json。"""
    all_pages: List[Dict[str, Any]] = []
    all_blocks: List[Dict[str, Any]] = []
    for _, doc in sorted(part_docs, key=lambda kv: kv[0]):
        all_pages.extend(doc.get("pages") or [])
        all_blocks.extend(doc.get("blocks") or [])
    merged = {
        "file_name": file_name,
        "source": "mineru_api_v4",
        "page_count": len(all_pages),
        "block_count": len(all_blocks),
        "pages": all_pages,
        "blocks": all_blocks,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return merged


# =============================================================================
# 4. MinerU v4 Cloud API 调用流程
# =============================================================================

def submit_and_upload_batch(
    client: httpx.Client,
    token: str,
    pdfs: List[Tuple[str, bytes]],
    *,
    model_version: str,
    is_ocr: bool,
    language: str,
    max_pages_per_part: int = 180,
) -> Tuple[str, Dict[str, Dict[str, Any]]]:
    """
    Step 1: 自动检测超 180 页的 PDF 并拆段，POST /api/v4/file-urls/batch 申请上传链接与 batch_id
    Step 2: PUT 原始字节上传到预签名 OSS URL（不带多余 Content-Type 头）
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    upload_jobs: List[Tuple[str, str, bytes, Dict[str, Any]]] = []
    id_to_meta: Dict[str, Dict[str, Any]] = {}
    seq = 0
    for name, raw_bytes in pdfs:
        segments = split_pdf_for_mineru(raw_bytes, max_pages=max_pages_per_part)
        total_parts = len(segments)
        if total_parts > 1:
            print(f"  [自动拆段] {name} 超过 {max_pages_per_part} 页，已无损拆为 {total_parts} 段以适配 MinerU 上限")
        for part_idx, (start_0, end_0, part_bytes) in enumerate(segments, start=1):
            seq += 1
            data_id = f"doc_{seq:03d}"
            upload_name = name if total_parts == 1 else f"{Path(name).stem}__part{part_idx}.pdf"
            meta = {
                "file_name": name,
                "upload_name": upload_name,
                "part_idx": part_idx,
                "total_parts": total_parts,
                "page_offset": start_0,
            }
            id_to_meta[data_id] = meta
            upload_jobs.append((data_id, upload_name, part_bytes, meta))

    files_payload = [
        {"name": upload_name, "data_id": data_id, "is_ocr": is_ocr}
        for data_id, upload_name, _, _ in upload_jobs
    ]
    body = {
        "files": files_payload,
        "model_version": model_version,
        "enable_formula": True,
        "enable_table": True,
        "language": language,
    }
    print(f"[Step 1] 向 MinerU 申请 {len(upload_jobs)} 个上传任务的批量链接 (model_version={model_version})...")
    resp = client.post(f"{API_BASE}/file-urls/batch", headers=headers, json=body)
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("code") != 0:
        raise RuntimeError(f"申请上传链接失败: {payload}")

    data = payload["data"]
    batch_id = data["batch_id"]
    file_urls = data["file_urls"]
    if len(file_urls) != len(upload_jobs):
        raise RuntimeError(f"返回上传链接数量不匹配: {len(file_urls)} != {len(upload_jobs)}")
    print(f"  ✓ batch_id = {batch_id}")

    print("[Step 2] 逐个上传 PDF 字节到 OSS（完成后 MinerU 自动启动解析）...")
    for idx, ((_, upload_name, part_bytes, _), upload_url) in enumerate(zip(upload_jobs, file_urls), start=1):
        size_mb = len(part_bytes) / (1024 * 1024)
        print(f"  [{idx}/{len(upload_jobs)}] 上传 {upload_name} ({size_mb:.2f} MB)...", end=" ", flush=True)
        put_resp = client.put(upload_url, content=part_bytes)
        if put_resp.status_code not in (200, 201, 204):
            raise RuntimeError(f"上传失败 ({upload_name}): HTTP {put_resp.status_code} {put_resp.text[:200]}")
        print("OK")

    return batch_id, id_to_meta


def poll_and_download_batch(
    client: httpx.Client,
    token: str,
    batch_id: str,
    id_to_meta: Dict[str, Any],
    out_dir: Path,
    parsed_dir: Path,
    *,
    poll_interval: int = 8,
) -> None:
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{API_BASE}/extract-results/batch/{batch_id}"
    downloaded: set[str] = set()
    # 收集多段文档的分段结果，待同一 file_name 全部分段完成后自动缝合
    multipart_buf: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    multipart_expected: Dict[str, int] = {}

    def _resolve_meta(data_id: str, item: Dict[str, Any]) -> Dict[str, Any]:
        raw_m = id_to_meta.get(data_id)
        if isinstance(raw_m, dict):
            return raw_m
        fname = raw_m if isinstance(raw_m, str) else str(item.get("file_name") or item.get("name") or data_id)
        return {
            "file_name": fname,
            "upload_name": fname,
            "part_idx": 1,
            "total_parts": 1,
            "page_offset": 0,
        }

    print(f"[Step 3] 轮询解析进度 (batch_id={batch_id})...")
    while True:
        resp = client.get(url, headers=headers)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != 0:
            print(f"  [重试] 轮询返回异常: {payload}")
            time.sleep(poll_interval)
            continue

        results = (payload.get("data") or {}).get("extract_result") or []
        if not results:
            print("  等待任务初始化...")
            time.sleep(poll_interval)
            continue

        status_line = []
        all_finished = True
        for item in results:
            data_id = str(item.get("data_id") or "")
            meta = _resolve_meta(data_id, item)
            file_name = meta["file_name"]
            upload_name = meta["upload_name"]
            total_parts = int(meta["total_parts"])
            page_offset = int(meta["page_offset"])
            key = data_id or upload_name

            state = str(item.get("state") or "")
            prog = item.get("extract_progress") or {}
            if prog.get("total_pages"):
                prog_str = f"{prog.get('extracted_pages', 0)}/{prog.get('total_pages')}页"
            else:
                prog_str = state
            status_line.append(f"{Path(upload_name).stem[:16]}:{prog_str}")

            if state == "done" and key not in downloaded:
                zip_url = item.get("full_zip_url")
                if not zip_url:
                    print(f"\n  [警告] {upload_name} 状态为 done 但缺少 full_zip_url")
                    downloaded.add(key)
                    continue
                target_dir = out_dir / Path(upload_name).stem
                target_dir.mkdir(parents=True, exist_ok=True)
                print(f"\n  ↓ 下载并解压: {upload_name} ...")
                zresp = client.get(zip_url)
                zresp.raise_for_status()
                with zipfile.ZipFile(io.BytesIO(zresp.content)) as zf:
                    zf.extractall(target_dir)

                if total_parts == 1:
                    parsed_out = parsed_dir / f"{Path(file_name).stem}.parsed.json"
                    doc = convert_mineru_dir_to_parsed(target_dir, file_name, parsed_out, page_offset=0)
                    print(f"  ✓ 已转换: {parsed_out.name} ({doc['page_count']} 页, {doc['block_count']} 块)")
                else:
                    part_doc = convert_mineru_dir_to_parsed(target_dir, file_name, None, page_offset=page_offset)
                    multipart_expected[file_name] = total_parts
                    multipart_buf.setdefault(file_name, []).append((page_offset, part_doc))
                    got = len(multipart_buf[file_name])
                    print(f"  ✓ 分段完成 ({got}/{total_parts}): {upload_name} (起始第 {page_offset + 1} 页, {part_doc['page_count']} 页)")
                    if got == total_parts:
                        parsed_out = parsed_dir / f"{Path(file_name).stem}.parsed.json"
                        stitched = stitch_parsed_parts(file_name, multipart_buf[file_name], parsed_out)
                        print(
                            f"  ★ 已自动缝合完整文档: {parsed_out.name} "
                            f"({stitched['page_count']} 页, {stitched['block_count']} 块)"
                        )
                downloaded.add(key)
            elif state == "failed":
                if key not in downloaded:
                    print(f"\n  ✗ 解析失败: {upload_name} | err_msg={item.get('err_msg')}")
                    downloaded.add(key)
            elif state not in ("done", "failed"):
                all_finished = False

        if all_finished:
            print("\n[完成] 本批次所有文档处理结束！")
            break

        print("  进度 | " + " , ".join(status_line), flush=True)
        time.sleep(poll_interval)


# =============================================================================
# 5. CLI 入口
# =============================================================================

def main() -> None:
    parser = argparse.ArgumentParser(description="MinerU v4 Cloud API 批量 PDF 清洗与转换工具")
    parser.add_argument("--db", type=Path, default=DATABASE, help="从该 SQLite 读取原始 PDF（默认主库）")
    parser.add_argument("--pdf-dir", type=Path, default=None, help="可选：从本地目录而非数据库读取 PDF")
    parser.add_argument("--only", default=None, help="可选：只处理文件名包含该子串的 PDF（如 09_）")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="MinerU 解压输出目录")
    parser.add_argument("--parsed-dir", type=Path, default=DEFAULT_PARSED_DIR, help="转换后的 .parsed.json 目录")
    parser.add_argument("--model-version", choices=["vlm", "pipeline"], default="vlm", help="MinerU 模型版本（推荐 vlm）")
    parser.add_argument("--ocr", action="store_true", help="强制开启全页 OCR（默认自动识别）")
    parser.add_argument("--language", default="ch", help="文档主语言（默认 ch）")
    parser.add_argument("--force", action="store_true", help="强制重跑已下载过的结果")
    parser.add_argument("--resume-batch", nargs="?", const="LAST", default=None, help="断点续拉指定或最近一次 batch_id")
    parser.add_argument("--convert-only", action="store_true", help="不调 API，直接将本地已下载的 MinerU 目录重转为 .parsed.json")
    parser.add_argument("--poll-interval", type=int, default=8, help="轮询间隔秒数（默认 8）")
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    args.parsed_dir.mkdir(parents=True, exist_ok=True)
    meta_file = args.out_dir / "last_batch.json"

    # 模式 1：本地重转，不联网
    if args.convert_only:
        pdfs = load_pdfs_from_dir(args.pdf_dir, args.only) if args.pdf_dir else load_pdfs_from_db(args.db, args.only)
        name_by_stem = {Path(name).stem: name for name, _ in pdfs}
        count = 0
        for sub in sorted(args.out_dir.iterdir()):
            if not sub.is_dir():
                continue
            if args.only and args.only.lower() not in sub.name.lower():
                continue
            file_name = name_by_stem.get(sub.name, sub.name + ".pdf")
            out_path = args.parsed_dir / f"{sub.name}.parsed.json"
            doc = convert_mineru_dir_to_parsed(sub, file_name, out_path)
            print(f"✓ 重转完成: {out_path.name} ({doc['page_count']} 页, {doc['block_count']} 块)")
            count += 1
        print(f"[完成] 共重转 {count} 份文档。")
        return

    token = mineru_key()
    if not token:
        raise SystemExit(
            "未找到 MINERU_API_KEY。\n"
            "请先到 https://mineru.net/apiManage/token 创建 Token，\n"
            "然后添加到项目根目录 .env 文件中：MINERU_API_KEY=你的Token"
        )

    # 使用 trust_env=False 避免本机代理自签名证书导致 SSL 报错
    with httpx.Client(trust_env=False, timeout=httpx.Timeout(180, connect=15), follow_redirects=True) as client:
        # 模式 2：断点续拉
        if args.resume_batch:
            if args.resume_batch == "LAST":
                if not meta_file.exists():
                    raise SystemExit(f"未找到历史批次记录: {meta_file}")
                saved = json.loads(meta_file.read_text(encoding="utf-8"))
                batch_id = saved["batch_id"]
                id_to_name = saved["id_to_name"]
            else:
                batch_id = args.resume_batch
                saved = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {}
                id_to_name = saved.get("id_to_name", {})
            poll_and_download_batch(
                client, token, batch_id, id_to_name, args.out_dir, args.parsed_dir, poll_interval=args.poll_interval
            )
            return

        # 模式 3：批量上传 + 轮询 + 转换
        pdfs = load_pdfs_from_dir(args.pdf_dir, args.only) if args.pdf_dir else load_pdfs_from_db(args.db, args.only)
        if not pdfs:
            raise SystemExit("未找到待处理的 PDF 文件。")

        todo: List[Tuple[str, bytes]] = []
        for name, raw in pdfs:
            stem = Path(name).stem
            parsed_file = args.parsed_dir / f"{stem}.parsed.json"
            if not args.force and parsed_file.exists():
                print(f"[跳过] 已有解析结果: {parsed_file.name}（如需重跑请加 --force）")
                continue
            todo.append((name, raw))

        if not todo:
            print("所有目标 PDF 均已清洗完成！如需重转格式可运行 --convert-only。")
            return

        batch_id, id_to_name = submit_and_upload_batch(
            client,
            token,
            todo,
            model_version=args.model_version,
            is_ocr=args.ocr,
            language=args.language,
        )
        meta_file.write_text(
            json.dumps(
                {
                    "batch_id": batch_id,
                    "id_to_name": id_to_name,
                    "model_version": args.model_version,
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        poll_and_download_batch(
            client, token, batch_id, id_to_name, args.out_dir, args.parsed_dir, poll_interval=args.poll_interval
        )


if __name__ == "__main__":
    main()
