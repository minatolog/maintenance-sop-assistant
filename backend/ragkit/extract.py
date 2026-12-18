"""Extract text and source locations locally. No OCR, formula evaluation or external reads."""

import io
import re
import zipfile
from html.parser import HTMLParser

from defusedxml import ElementTree as DET
from threading import Lock

import pypdfium2 as pdf

# PDFium requires serialized calls even for different documents.
_pdf_lock = Lock()

MAX_FILE = 32 * 1024 * 1024
MAX_CHARS = 1_000_000
MAX_ITEMS = 3000
MAX_ITEM = 12_000
MAX_ZIP_TOTAL = 32 * 1024 * 1024
MAX_ZIP_MEMBER = 16 * 1024 * 1024
MAX_ZIP_COUNT = 512

NS_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
NS_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
NS_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
NS_PKG = "{http://schemas.openxmlformats.org/package/2006/relationships}"


class _Acc:
    def __init__(self) -> None:
        self.items: list[tuple[str, str]] = []
        self.chars = 0

    def add(self, loc: str, text: str) -> None:
        text = text.strip()
        if not text:
            return
        pieces = [text[i : i + MAX_ITEM] for i in range(0, len(text), MAX_ITEM)]
        for n, piece in enumerate(pieces):
            where = loc if len(pieces) == 1 else f"{loc}（{n + 1}/{len(pieces)}）"
            if len(self.items) >= MAX_ITEMS:
                raise ValueError("提取条目超过 3000 条上限")
            if self.chars + len(piece) > MAX_CHARS:
                raise ValueError("提取文本超过 1000000 字符上限")
            self.items.append((where, piece))
            self.chars += len(piece)


def _safe_xml(data: bytes):
    try:
        return DET.fromstring(
            data, forbid_dtd=True, forbid_entities=True, forbid_external=True
        )
    except ValueError:
        raise ValueError("XML 内容格式错误或包含被禁止的声明") from None
    except Exception:
        raise ValueError("XML 内容格式错误") from None


def _open_zip(raw: bytes) -> zipfile.ZipFile:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except Exception:
        raise ValueError("压缩包格式错误或已损坏") from None
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_COUNT:
        raise ValueError("压缩包成员数量超过 512 个上限")
    total = 0
    seen: set[str] = set()
    for info in infos:
        name = info.filename.replace("\\", "/")
        parts = name.split("/")
        if name.startswith("/") or ".." in parts or re.match(r"^[A-Za-z]:", name):
            raise ValueError("压缩包包含异常路径")
        if name in seen:
            raise ValueError("压缩包包含重复成员")
        seen.add(name)
        if info.flag_bits & 0x1:
            raise ValueError("文件已加密，无法处理")
        if info.file_size > MAX_ZIP_MEMBER:
            raise ValueError("压缩包成员超过 16MiB 上限")
        total += info.file_size
        if total > MAX_ZIP_TOTAL:
            raise ValueError("压缩包总展开大小超过 32MiB 上限")
        if parts[-1].lower() == "vbaproject.bin":
            raise ValueError("文件包含宏，已拒绝处理")
    return zf


def _read_member(zf: zipfile.ZipFile, name: str) -> bytes:
    try:
        data = zf.read(name)
    except KeyError:
        raise ValueError(f"压缩包缺少必要成员：{name}") from None
    except Exception:
        raise ValueError("压缩包成员读取失败") from None
    if len(data) > MAX_ZIP_MEMBER:
        raise ValueError("压缩包成员超过 16MiB 上限")
    return data


def _pdf(raw: bytes, acc: _Acc) -> None:
    try:
        with _pdf_lock, pdf.PdfDocument(raw) as doc:
            if len(doc) > 500:
                raise ValueError("单份手册最多 500 页")
            for i in range(len(doc)):
                page = doc[i]
                text = (
                    page.get_textpage()
                    .get_text_bounded()
                    .replace("\r", "")
                    .replace("\x00", "")
                )
                acc.add(f"第 {i + 1} 页", text)
                page.close()
    except pdf.PdfiumError as exc:
        raise ValueError("PDF 无法打开或已加密") from exc


def page_count(raw: bytes) -> int:
    with _pdf_lock, pdf.PdfDocument(raw) as doc:
        return len(doc)


def preview(raw: bytes, number: int, width: int) -> bytes:
    with _pdf_lock, pdf.PdfDocument(raw) as doc:
        if not 1 <= number <= len(doc):
            raise ValueError("无此页")
        page = doc[number - 1]
        scale = min(width / max(page.get_width(), 1), 2000 / max(page.get_height(), 1))
        bitmap = page.render(scale=scale)
        buffer = io.BytesIO()
        bitmap.to_pil().save(buffer, format="PNG")
        return buffer.getvalue()


def _docx(raw: bytes, acc: _Acc) -> None:
    with _open_zip(raw) as zf:
        root = _safe_xml(_read_member(zf, "word/document.xml"))
    body = root.find(NS_W + "body")
    if body is None:
        raise ValueError("DOCX 缺少正文")
    for idx, p in enumerate(body.iter(NS_W + "p"), 1):
        parts: list[str] = []
        for el in p.iter():
            tag = el.tag
            if tag == NS_W + "t" and el.text:
                parts.append(el.text)
            elif tag == NS_W + "tab":
                parts.append("\t")
            elif tag in (NS_W + "br", NS_W + "cr"):
                parts.append("\n")
        acc.add(f"第 {idx} 段", "".join(parts))


def _col_name(ref: str) -> str:
    m = re.match(r"^([A-Za-z]+)", ref)
    return m.group(1).upper() if m else ""


def _shared_string(si) -> str:
    return "".join(t.text or "" for t in si.iter(NS_S + "t"))


def _xlsx(raw: bytes, acc: _Acc) -> None:
    with _open_zip(raw) as zf:
        wb = _safe_xml(_read_member(zf, "xl/workbook.xml"))
        rels = _safe_xml(_read_member(zf, "xl/_rels/workbook.xml.rels"))
        shared: list[str] = []
        names = set(zf.namelist())
        if "xl/sharedStrings.xml" in names:
            sroot = _safe_xml(_read_member(zf, "xl/sharedStrings.xml"))
            total = 0
            for si in sroot.findall(NS_S + "si"):
                text = _shared_string(si)
                total += len(text)
                if total > MAX_CHARS:
                    raise ValueError("共享字符串总长度超过 1000000 字符上限")
                shared.append(text)
        rel_map: dict[str, str] = {}
        for rel in rels.findall(NS_PKG + "Relationship"):
            target = (rel.get("Target") or "").strip()
            if (rel.get("TargetMode") or "").lower() == "external":
                raise ValueError("工作簿包含外部链接，已拒绝处理")
            rid = rel.get("Id") or ""
            rel_map[rid] = target.lstrip("/")
        sheets = wb.find(NS_S + "sheets")
        if sheets is None:
            raise ValueError("XLSX 缺少工作表定义")
        visited: set[str] = set()
        for sheet in sheets.findall(NS_S + "sheet"):
            if (sheet.get("state") or "visible") != "visible":
                continue
            name = (sheet.get("name") or "工作表")[:31]
            rid = sheet.get(NS_R + "id") or ""
            target = rel_map.get(rid)
            if not target:
                continue
            if not target.startswith("xl/"):
                target = "xl/" + target
            if target in visited or target not in names:
                continue
            visited.add(target)
            sroot = _safe_xml(_read_member(zf, target))
            data = sroot.find(NS_S + "sheetData")
            if data is None:
                continue
            for row in data.findall(NS_S + "row"):
                rnum = row.get("r")
                if not rnum or not re.fullmatch(r"[1-9][0-9]{0,6}", rnum):
                    continue
                cells: list[str] = []
                row_chars = 0
                for c in row.findall(NS_S + "c"):
                    if c.find(NS_S + "f") is not None:
                        continue
                    ref = c.get("r") or ""
                    ctype = c.get("t") or ""
                    if ctype == "inlineStr":
                        isn = c.find(NS_S + "is")
                        val = (
                            "".join(t.text or "" for t in isn.iter(NS_S + "t"))
                            if isn is not None
                            else ""
                        )
                    elif ctype == "s":
                        v = c.find(NS_S + "v")
                        raw_idx = (v.text or "").strip() if v is not None else ""
                        if not raw_idx:
                            continue
                        try:
                            idx = int(raw_idx)
                        except ValueError:
                            raise ValueError("共享字符串索引格式错误") from None
                        if idx < 0 or idx >= len(shared):
                            raise ValueError("共享字符串索引超出范围")
                        val = shared[idx]
                    elif ctype in ("str", "", "n"):
                        v = c.find(NS_S + "v")
                        val = v.text or "" if v is not None else ""
                    else:
                        continue
                    val = val.strip()
                    if not val:
                        continue
                    col = _col_name(ref)
                    piece = f"{col}:{val}" if col else val
                    row_chars += len(piece) + 1
                    if row_chars > MAX_CHARS:
                        raise ValueError("单行文本超过 1000000 字符上限")
                    cells.append(piece)
                if cells:
                    acc.add(f"{name} · 第 {int(rnum)} 行", "\t".join(cells))


class _HTML(HTMLParser):
    """Pull visible text out of HTML without running scripts, forms or external fetches."""

    _SKIP = {"script", "style", "noscript", "template", "head", "svg"}
    _BLOCK = {
        "p", "div", "section", "article", "main", "header", "footer", "aside",
        "nav", "ul", "ol", "li", "table", "thead", "tbody", "tfoot", "tr",
        "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "figure",
        "figcaption", "dl", "dt", "dd", "hr",
    }

    def __init__(self, acc):
        super().__init__(convert_charrefs=True)
        self.acc = acc
        self.buf: list[str] = []
        self.n = 0
        self.ignored = 0
        self.cell = False

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self._SKIP:
            self.ignored += 1
            return
        if self.ignored:
            return
        if tag == "br":
            self.buf.append(" ")
            return
        if tag in ("td", "th"):
            if self.cell:
                self.buf.append(" | ")
            self.cell = True
            return
        if tag in self._BLOCK:
            self._flush()

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self._SKIP:
            if self.ignored:
                self.ignored -= 1
            return
        if self.ignored:
            return
        if tag in self._BLOCK:
            self._flush()
            if tag == "tr":
                self.cell = False

    def handle_data(self, data):
        if not self.ignored and data:
            self.buf.append(data)

    def _flush(self):
        if not self.buf:
            return
        text = re.sub(r"\s+", " ", "".join(self.buf)).strip()
        self.buf = []
        if text:
            self.n += 1
            self.acc.add(f"第 {self.n} 段", text)

    def close(self):
        super().close()
        self._flush()


def _html(raw: bytes, acc: _Acc) -> None:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("请上传 UTF-8 编码的 HTML 文件") from None
    if "\x00" in text:
        raise ValueError("HTML 内容包含空字符")
    parser = _HTML(acc)
    try:
        parser.feed(text)
        parser.close()
    except ValueError:
        raise
    except Exception:
        raise ValueError("HTML 内容格式错误") from None


def extract(filename: str, raw: bytes) -> list[tuple[str, str]]:
    if not isinstance(filename, str) or not isinstance(raw, (bytes, bytearray)):
        raise ValueError("输入参数类型错误")
    raw = bytes(raw)
    if not raw:
        raise ValueError("文件内容为空")
    if len(raw) > MAX_FILE:
        raise ValueError("文件超过 32MiB 上限")
    lower = filename.lower()
    acc = _Acc()
    if lower.endswith((".md", ".txt")):
        text = raw.decode("utf-8-sig").replace("\r", "")
        if "\x00" in text:
            raise ValueError("请上传 UTF-8 纯文本")
        for n, section in enumerate(re.split(r"\n\s*\n", text), 1):
            acc.add(f"第 {n} 段", section)
    elif lower.endswith(".pdf"):
        if not raw.startswith(b"%PDF-"):
            raise ValueError("PDF 文件标识无效，无法识别")
        _pdf(raw, acc)
    elif lower.endswith(".docx"):
        if not raw.startswith(b"PK"):
            raise ValueError("DOCX 压缩结构标识无效，无法识别")
        _docx(raw, acc)
    elif lower.endswith(".xlsx"):
        if not raw.startswith(b"PK"):
            raise ValueError("XLSX 压缩结构标识无效，无法识别")
        _xlsx(raw, acc)
    elif lower.endswith((".html", ".htm")):
        _html(raw, acc)
    else:
        raise ValueError("不支持的文件类型，仅支持 PDF/DOCX/XLSX/MD/TXT/HTML")
    if not acc.items:
        raise ValueError("未提取到文字。扫描件请先做文字识别，表格请提供非公式值")
    return acc.items
