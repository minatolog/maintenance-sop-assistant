import io
import unittest
import zipfile

from reportlab.pdfgen.canvas import Canvas

from ragkit.extract import extract

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def _pdf() -> bytes:
    buf = io.BytesIO()
    c = Canvas(buf)
    c.drawString(72, 720, "First page text")
    c.showPage()
    c.drawString(72, 720, "Second page text")
    c.showPage()
    c.save()
    return buf.getvalue()


def _docx(paragraphs) -> bytes:
    body = "".join("<w:p><w:r><w:t>%s</w:t></w:r></w:p>" % t for t in paragraphs)
    doc = (
        '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="%s"><w:body>%s</w:body></w:document>'
        % (W, body)
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", doc)
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        )
    return buf.getvalue()


def _xlsx(rows) -> bytes:
    shared = []
    sheet_rows = []
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, (kind, value) in enumerate(row):
            ref = "%s%d" % (chr(ord("A") + c), r)
            if kind == "s":
                shared.append(value)
                cells.append('<c r="%s" t="s"><v>%d</v></c>' % (ref, len(shared) - 1))
            elif kind == "inline":
                cells.append(
                    '<c r="%s" t="inlineStr"><is><t>%s</t></is></c>' % (ref, value)
                )
            elif kind == "formula":
                cells.append('<c r="%s"><f>%s</f><v>999</v></c>' % (ref, value))
            else:
                cells.append('<c r="%s"><v>%s</v></c>' % (ref, value))
        sheet_rows.append('<row r="%d">%s</row>' % (r, "".join(cells)))
    sheet = (
        '<?xml version="1.0"?><worksheet xmlns="%s"><sheetData>%s</sheetData></worksheet>'
        % (
            S,
            "".join(sheet_rows),
        )
    )
    wb = (
        '<?xml version="1.0"?><workbook xmlns="%s" xmlns:r="%s"><sheets><sheet name="日报" sheetId="1" r:id="rId1"/></sheets></workbook>'
        % (S, R)
    )
    rels = (
        '<?xml version="1.0"?><Relationships xmlns="%s"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
        % PKG
    )
    ss = '<?xml version="1.0"?><sst xmlns="%s" count="%d" uniqueCount="%d">%s</sst>' % (
        S,
        len(shared),
        len(shared),
        "".join("<si><t>%s</t></si>" % s for s in shared),
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", rels)
        z.writestr("xl/worksheets/sheet1.xml", sheet)
        z.writestr("xl/sharedStrings.xml", ss)
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
    return buf.getvalue()


class FormatTests(unittest.TestCase):
    def test_extract_pdf_two_pages(self):
        parts = extract("report.pdf", _pdf())
        self.assertEqual([p[0] for p in parts], ["第 1 页", "第 2 页"])
        self.assertIn("First page text", parts[0][1])
        self.assertIn("Second page text", parts[1][1])

    def test_extract_docx_paragraph_index(self):
        data = _docx(["标题", "第一段内容", "第二段内容"])
        parts = extract("doc.docx", data)
        self.assertEqual(parts[0], ("第 1 段", "标题"))
        self.assertEqual(parts[2], ("第 3 段", "第二段内容"))

    def test_extract_xlsx_rows_and_kinds(self):
        data = _xlsx(
            [
                [("s", "型号"), ("inline", "流水")],
                [("s", "HSH-E"), ("n", "128")],
            ]
        )
        parts = extract("book.xlsx", data)
        joined = "".join(t for _, t in parts)
        self.assertIn("日报", "".join(loc for loc, _ in parts))
        self.assertIn("HSH-E", joined)
        self.assertIn("128", joined)
        self.assertIn("第 2 行", "".join(loc for loc, _ in parts))

    def test_extract_ignores_formula_cached_value(self):
        data = _xlsx(
            [
                [("inline", "金额"), ("formula", "A1*1")],
                [("inline", "可见"), ("n", "42")],
            ]
        )
        parts = extract("f.xlsx", data)
        joined = "".join(t for _, t in parts)
        self.assertNotIn("999", joined)
        self.assertIn("42", joined)

    def test_extract_html_blocks_tables_and_hidden_content(self):
        data = (
            "<!doctype html><html><head><title>隐藏标题</title>"
            "<style>.x{color:red}</style></head><body>"
            "<h1>设备说明</h1><p>防护等级 <b>IP 65</b>。</p>"
            "<table><tr><th>型号</th><th>值</th></tr>"
            "<tr><td>HSH-E</td><td>65</td></tr></table>"
            "<script>alert('not text')</script></body></html>"
        ).encode()
        parts = extract("manual.html", data)
        locations = [p[0] for p in parts]
        joined = "\n".join(p[1] for p in parts)
        self.assertTrue(all(loc.startswith("第 ") for loc in locations))
        self.assertIn("设备说明", joined)
        self.assertIn("IP 65", joined)
        self.assertIn("HSH-E | 65", joined)
        self.assertNotIn("隐藏标题", joined)
        self.assertNotIn("not text", joined)
        with self.assertRaises(ValueError):
            extract("manual.html", b"\xff\xfe")
