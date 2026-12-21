"""通用文档入库预处理与结构化切块器（零品牌硬编码）。

核心能力：
1. 自动识别多页文档的重复页眉/页脚（running chrome），避免污染标题识别；
2. 自动过滤纯目录页（TOC），避免目录页靠堆砌全书关键词霸占检索 Top-K；
3. 自动识别前言/封面/版权/致用户信等扉页（role='front_matter'），保留在库中以便查热线/警示说明，但检索时自动降权；
4. 跨页追踪章节/小节标题（Contextual Chunking），让长文档中间页的孤立片段也能自带所属章节身份；
5. 结构感知切块：优先在标题与完整段落/表格行边界切分，长 Markdown 表格跨块时自动补回表头。
"""

from __future__ import annotations

import re
from collections import Counter

_PAGE_LOC_RE = re.compile(r"^第\s*(\d+)\s*页")
_DIGIT_RE = re.compile(r"\d+")
_WS_RE = re.compile(r"\s+")

# 目录页识别：点线/省略号引导符 + 页码（支持 P41 格式），或行尾独立页码
_TOC_LEADER_RE = re.compile(
    r"(?:\.{3,}|…{2,}|(?:\.\s){3,}|·{3,}|-{4,}|_{4,})\s*[Pp]?\d{1,3}\s*$"
)
_TOC_END_NUM_RE = re.compile(r"^.{2,52}\s+[Pp]?(\d{1,3})\s*$")
_TOC_TITLE_RE = re.compile(
    r"^(?:目\s*录|contents|table\s+of\s+contents)\b", re.IGNORECASE
)
_UNIT_TAIL_RE = re.compile(
    r"(?:mm|cm|m|kg|g|kw|w|v|a|hz|pa|mpa|bar|db|℃|°c|%|小时|分钟|秒|天|年|次|台|路)\s*$",
    re.IGNORECASE,
)
_QUANTITY_UNIT_START_RE = re.compile(
    r"^(?:个?月|小时|分钟|秒|年|天|周|次|倍|米|厘米|毫米|公斤|千克|克|升|伏|安|瓦|路|台|根|块|条|级|组|个|种|项|页|步|名|人|点|层|档)"
)
_PROSE_STARTER_RE = re.compile(
    r"^(?:以下|以上|如果|假如|若|当|请|切勿|不要|严禁|禁止|必须|务必|应当|本[手文机设产]|这|该|所有|任何)"
)

# 扉页/前言通用特征（不绑死任何品牌名）
_FRONT_MATTER_MARKERS = (
    "版权所有",
    "保留所有权利",
    "原稿说明",
    "本手册随每种新型号提供",
    "尊敬的用户",
    "感谢您选择",
    "感谢您购买",
    "对施工代理店的要求",
    "批准纪录",
    "修改纪录",
    "修订记录",
    "重 要 事 项",
    "重要事项",
    "标志性词语",
    "关于本手册",
    "引言",
)
# 若页面包含实质故障/参数/维护操作表，绝不误标为 front_matter
_SUBSTANTIVE_BODY_MARKERS = (
    "故障代码",
    "故障现象",
    "故障排除",
    "故障的排除",
    "常见故障",
    "应急故障处理",
    "性能参数",
    "产品规格",
    "技术参数",
    "接线图",
    "每天使用后",
    "保养内容",
    "断路器",
    "紧急运行",
    "清洁和消毒",
)

# 章节/小节标题正则
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_CN_CHAPTER_RE = re.compile(
    r"^(第\s*[一二三四五六七八九十百0-9]+\s*章(?:\s*[^\n]{0,28})?)$"
)
_APPENDIX_RE = re.compile(
    r"^(附\s*录\s*[0-9A-Za-z一二三四五六七八九十]+(?:\s*[^\n]{0,28})?)$"
)
_MULTI_NUM_HEADING_RE = re.compile(
    r"^(\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)\s*\.?\s*([\u4e00-\u9fffA-Za-z][^\n]{0,30})$"
)
_SINGLE_NUM_DOT_RE = re.compile(
    r"^(\d{1,2})\s*[.、]\s*([\u4e00-\u9fffA-Za-z][^\n]{1,24})$"
)
_SINGLE_NUM_SPACE_RE = re.compile(
    r"^(\d{1,2})\s+([\u4e00-\u9fffA-Za-z][^\n]{1,22})$"
)
_TABLE_TITLE_RE = re.compile(
    r"^(表(?:格)?\s*\d+(?:\.\d+)?\s*[\u4e00-\u9fffA-Za-z][^\n]{1,28})$"
)
_FIG_LABEL_RE = re.compile(r"^(?:图|Fig\.?|Figure)\s*\d+", re.IGNORECASE)
_STANDALONE_TOPIC_RE = re.compile(
    r"^[\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9/（()）\-\s]{3,17}$"
)
_SENTENCE_PUNCT_RE = re.compile(r"[。；！？!?;,，：:]")
_PURE_NUM_OR_CODE_RE = re.compile(r"^[\d\s./\-–—+%°℃A-Za-z]{1,18}$")
_ADMONITION_WORDS = {
    "危险",
    "警告",
    "小心",
    "注意",
    "备注",
    "提示",
    "说明",
    "注",
    "操作",
    "维护",
    "安装",
    "安全",
    "规格",
    "问题",
    "原因",
    "解决方案",
    "确认事项",
    "处理",
    "项目",
    "参数",
    "名称",
    "描述",
    "功能",
    "含义",
    "序号",
    "步骤",
    "图示",
    "正常状态",
    "火警状态",
    "反馈状态",
    "屏蔽状态",
    "信息状态",
    "单开式",
    "双开式",
    "顶部和前部",
    "前部出纸位置",
    "顶部出纸位置",
}
_BULLET_PREFIX_RE = re.compile(r"^[•●❏■▪\-*−–—≠►▾✓▶]\s*")
_MD_TABLE_SEP_RE = re.compile(r"^\|\s*[-:]+(?:\s*\|\s*[-:]+)+\s*\|?$")


def _norm_chrome(line: str) -> str:
    """将行内数字替换为 #，用于统计跨页重复页眉/页脚。"""
    return _WS_RE.sub(" ", _DIGIT_RE.sub("#", line.strip())).strip()


def _detect_running_chrome(pages: list[tuple[str, str]]) -> set[str]:
    """自动识别多页文档中高频重复的页眉/页脚模式（零品牌硬编码）。"""
    if len(pages) < 5:
        return set()
    counter: Counter[str] = Counter()
    for _, text in pages:
        lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        if not lines:
            continue
        edge_lines = set()
        for ln in lines[:2] + lines[-2:]:
            norm = _norm_chrome(ln)
            if norm:
                edge_lines.add(norm)
        for norm in edge_lines:
            counter[norm] += 1
    min_pages = max(3, int(len(pages) * 0.25))
    return {norm for norm, cnt in counter.items() if cnt >= min_pages}


def _page_number(loc: str, fallback_idx: int) -> int:
    m = _PAGE_LOC_RE.match(str(loc or "").strip())
    return int(m.group(1)) if m else fallback_idx + 1


def _strip_chrome_lines(text: str, chrome_patterns: set[str]) -> list[str]:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not chrome_patterns:
        return lines
    out: list[str] = []
    for idx, ln in enumerate(lines):
        if (idx < 2 or idx >= len(lines) - 2) and _norm_chrome(ln) in chrome_patterns:
            continue
        out.append(ln)
    return out


def is_toc_page(
    text: str,
    *,
    total_pages: int,
    page_index: int = 0,
    chrome_patterns: set[str] | None = None,
) -> bool:
    """判断一页是否为纯目录页（仅对 >=5 页文档启用，严防误伤正文参数设置表）。"""
    if total_pages < 5:
        return False
    lines = _strip_chrome_lines(text, chrome_patterns or set())
    if len(lines) < 5:
        return False
    # 含 Markdown 表格的页绝不是目录页
    if sum(1 for ln in lines if ln.startswith("|")) >= 3:
        return False

    has_toc_title = any(_TOC_TITLE_RE.match(ln) for ln in lines[:5])
    leader_lines = 0
    end_nums: list[int] = []
    for ln in lines:
        if _TOC_LEADER_RE.search(ln):
            leader_lines += 1
            m_num = re.search(r"(\d{1,3})\s*$", ln)
            if m_num:
                end_nums.append(int(m_num.group(1)))
        else:
            m = _TOC_END_NUM_RE.match(ln)
            if m and not _UNIT_TAIL_RE.search(ln):
                if not any(ch in ln for ch in ("：", ":", "×", "±", "~", "°", "℃")):
                    end_nums.append(int(m.group(1)))

    total = len(lines)
    end_num_lines = len(end_nums)
    # 规则 1：显式点线引导符（仅在前 12 页或有“目录”标题时生效）
    if leader_lines >= 4 and (leader_lines / total) >= 0.25 and (page_index < 12 or has_toc_title):
        return True
    # 规则 2：页首有“目录 / Contents”标题，且多行以页码/P页码结尾
    if has_toc_title and end_num_lines >= 4 and (end_num_lines / total) >= 0.25:
        return True
    # 规则 3：无点线、无“目录”标题的续目录页——只允许出现在前 8 页，且页码须基本单调递增
    if page_index < 8 and end_num_lines >= 8 and (end_num_lines / total) >= 0.55:
        non_dec = sum(1 for a, b in zip(end_nums, end_nums[1:]) if b >= a)
        if non_dec / max(1, len(end_nums) - 1) >= 0.70:
            return True
    return False


def classify_page_role(
    text: str,
    *,
    page_index: int,
    total_pages: int,
    chrome_patterns: set[str] | None = None,
) -> str:
    """将单页分类为 'toc' | 'front_matter' | 'body'。"""
    if is_toc_page(
        text,
        total_pages=total_pages,
        page_index=page_index,
        chrome_patterns=chrome_patterns,
    ):
        return "toc"
    if total_pages < 8:
        return "body"
    # 扉页/前言/封底通常只出现在前 5 页或最后 1 页
    if page_index >= 5 and page_index < total_pages - 1:
        return "body"
    raw = text or ""
    if any(m in raw for m in _SUBSTANTIVE_BODY_MARKERS):
        return "body"
    # 含 Markdown 表格的页视为正文
    if sum(1 for ln in raw.splitlines() if ln.strip().startswith("|")) >= 3:
        return "body"
    if any(m in raw for m in _FRONT_MATTER_MARKERS):
        return "front_matter"
    # 封面页通常字数极少
    body_lines = _strip_chrome_lines(raw, chrome_patterns or set())
    if page_index == 0 and sum(len(ln) for ln in body_lines) < 140:
        return "front_matter"
    return "body"


def _clean_heading(text: str) -> str:
    """压缩标题内部多余空格（例如 '第五章 维 护' -> '第五章 维护'）。"""
    s = _WS_RE.sub(" ", text.strip())
    # 保留章号与标题之间的分隔，只合并汉字间的排版空格。
    prefix = re.match(r"^第\s*[一二三四五六七八九十百0-9]+\s*章 ", s)
    split = prefix.end() if prefix else 0
    s = s[:split] + re.sub(r"(?<=[\u4e00-\u9fff]) +(?=[\u4e00-\u9fff])", "", s[split:])
    # 去掉“ - 续 / （续）”后缀，让续页与主页共享同一章节名
    s = re.sub(r"\s*(?:-\s*续|（续）|\(续\)|续表)\s*$", "", s)
    return s.strip()


def _detect_heading(
    line: str,
    *,
    next_line: str = "",
    allow_unnumbered: bool = False,
) -> tuple[int, str] | None:
    """识别一行是否为章节/小节标题，返回 (level, clean_title) 或 None。"""
    s = line.strip()
    if not s or len(s) > 48:
        return None
    if s.startswith("|") or _BULLET_PREFIX_RE.match(s) or _FIG_LABEL_RE.match(s):
        return None

    # 1) Markdown 标题
    m = _MD_HEADING_RE.match(s)
    if m:
        level = 1 if len(m.group(1)) == 1 else 2
        title = _clean_heading(m.group(2))
        return (level, title) if title else None

    # 2) 中文章节 / 附录（一级）
    m = _CN_CHAPTER_RE.match(s) or _APPENDIX_RE.match(s)
    if m and not _SENTENCE_PUNCT_RE.search(s):
        return (1, _clean_heading(m.group(1)))

    # 3) 多级编号标题，如 9.2 风机段 / 8.3.1 液位控制装置故障 / 5.2 驱动故障及处理方法（二级）
    m = _MULTI_NUM_HEADING_RE.match(s)
    if m:
        rest = m.group(2).strip()
        if not _SENTENCE_PUNCT_RE.search(rest) and len(rest) <= 24:
            return (2, _clean_heading(f"{m.group(1)} {rest}"))

    # 4) 表标题，如 表 5.2 驱动故障列表 / 表9.3皮带张紧力控制范围（二级）
    m = _TABLE_TITLE_RE.match(s)
    if m and not _SENTENCE_PUNCT_RE.search(s):
        return (2, _clean_heading(m.group(1)))

    # 5) 单级编号标题，如 21.故障的排除 / 9.日常维护 / 22. 如何进行系统自检
    m = _SINGLE_NUM_DOT_RE.match(s)
    if m:
        num = int(m.group(1))
        rest = m.group(2).strip()
        # 排除长操作步骤（通常带句号/逗号）和过大编号
        if (
            1 <= num <= 40
            and not _SENTENCE_PUNCT_RE.search(rest)
            and len(rest) <= 20
        ):
            # 若下一行以相邻编号开头且本行像简短操作步骤则保守处理
            nxt = next_line.strip()
            if not re.match(rf"^{num + 1}\s*[.、]\s*", nxt):
                level = 1 if len(rest) <= 12 else 2
                return (level, _clean_heading(f"{num}. {rest}"))

    # 6) 空格分隔单级章节，如 1 目的 / 4 产品描述（排除图例编号 1 集水箱 \n 2 检视窗）
    m = _SINGLE_NUM_SPACE_RE.match(s)
    if m:
        num = int(m.group(1))
        rest = m.group(2).strip()
        nxt = next_line.strip()
        is_diagram_legend = bool(re.match(rf"^{num + 1}\s+\S", nxt))
        has_columns = "  " in rest or "\t" in rest
        if (
            1 <= num <= 15
            and not is_diagram_legend
            and not has_columns
            and not _QUANTITY_UNIT_START_RE.match(rest)
            and not _SENTENCE_PUNCT_RE.search(rest)
            and 2 <= len(rest) <= 18
            and any("\u4e00" <= ch <= "\u9fff" for ch in rest)
        ):
            return (1, _clean_heading(f"{num} {rest}"))

    # 7) 无编号独立短主题标题（用于坦能/施耐德/爱普生等无章节号手册）
    if allow_unnumbered:
        if (
            _STANDALONE_TOPIC_RE.match(s)
            and not _SENTENCE_PUNCT_RE.search(s)
            and not _PURE_NUM_OR_CODE_RE.match(s)
            and not _PROSE_STARTER_RE.match(s)
            and any("\u4e00" <= ch <= "\u9fff" for ch in s)
        ):
            cleaned = _clean_heading(s)
            if cleaned not in _ADMONITION_WORDS and len(cleaned) >= 4:
                nxt = next_line.strip()
                # 后面必须跟着实质正文、列表或步骤行，避免把碎词/表格表头误判为标题
                if len(nxt) >= 16 or _BULLET_PREFIX_RE.match(nxt) or re.match(r"^[1A][.、\s]", nxt):
                    return (2, cleaned)
    return None


def _compose_section(chapter: str, sub: str) -> str:
    if chapter and sub:
        if sub == chapter or sub in chapter:
            return chapter
        return f"{chapter} > {sub}"
    return chapter or sub


def _split_long_line(line: str, size: int, overlap: int) -> list[str]:
    """超长单行兜底切分，优先在句末标点断开。"""
    out: list[str] = []
    text = line.strip()
    while len(text) > size:
        cut = max(text.rfind(c, size // 2, size) for c in ("。", "；", ". ", " ")) + 1
        if cut <= 1:
            cut = size
        piece = text[:cut].strip()
        if piece:
            out.append(piece)
        text = text[max(1, cut - overlap) :].strip()
    if text:
        out.append(text)
    return out


def chunk_pages(
    pages: list[tuple[str, str]],
    *,
    kind: str = "",
    size: int = 560,
    overlap: int = 80,
) -> tuple[list[dict], dict]:
    """对整份文档的页面列表做预处理与结构化切块。

    返回 (chunks, stats)：
      - chunks: [{"loc": str, "text": str, "section": str, "role": str}, ...]
      - stats: {"total_pages": int, "toc_skipped": list[str],
                "front_matter_pages": list[str], "chunks": int,
                "chunks_with_section": int}
    """
    raw_pages = [(loc, (text or "").strip()) for loc, text in pages if (text or "").strip()]
    total_pages = len(raw_pages)
    stats = {
        "total_pages": total_pages,
        "toc_skipped": [],
        "front_matter_pages": [],
        "chunks": 0,
        "chunks_with_section": 0,
    }
    if not raw_pages:
        return [], stats

    # 现场 SOP 保持原样逐段入库，绝不做目录过滤或结构改写
    if kind == "现场 SOP":
        out = [
            {"loc": loc, "text": text, "section": "", "role": "body"}
            for loc, text in raw_pages
        ]
        stats["chunks"] = len(out)
        return out, stats

    chrome_patterns = _detect_running_chrome(raw_pages)
    allow_unnumbered = total_pages >= 5

    # 先对所有页分类；若全部被误判为目录，则退回全量保留
    roles = [
        classify_page_role(
            text,
            page_index=idx,
            total_pages=total_pages,
            chrome_patterns=chrome_patterns,
        )
        for idx, (_, text) in enumerate(raw_pages)
    ]
    if all(r == "toc" for r in roles):
        roles = ["body"] * total_pages

    chunks: list[dict] = []
    cur_chapter = ""
    cur_sub = ""

    for idx, ((loc, text), role) in enumerate(zip(raw_pages, roles)):
        if role == "toc":
            stats["toc_skipped"].append(loc)
            continue
        if role == "front_matter":
            stats["front_matter_pages"].append(loc)

        lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
        if not lines:
            continue

        # 用于跳过页眉/页脚的标题检测索引
        buf: list[str] = []
        buf_len = 0
        buf_body_len = 0
        buf_section = _compose_section(cur_chapter, cur_sub) if role == "body" else ""
        table_header: list[str] | None = None

        def flush() -> None:
            nonlocal buf, buf_len, buf_body_len
            body = "\n".join(buf).strip()
            if body:
                chunks.append(
                    {
                        "loc": loc,
                        "text": body,
                        "section": buf_section,
                        "role": role,
                    }
                )
            buf = []
            buf_len = 0
            buf_body_len = 0

        for i, line in enumerate(lines):
            stripped = line.strip()
            is_chrome = (
                (i < 2 or i >= len(lines) - 2)
                and _norm_chrome(stripped) in chrome_patterns
            )

            # 维护 Markdown 表格表头状态（用于表格跨块时自动补表头）
            if stripped.startswith("|"):
                if i + 1 < len(lines) and _MD_TABLE_SEP_RE.match(lines[i + 1].strip()):
                    table_header = [stripped, lines[i + 1].strip()]
            else:
                table_header = None

            # 检测章节标题（仅正文页且非重复页眉/页脚）
            heading = None
            if role == "body" and not is_chrome:
                nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
                heading = _detect_heading(
                    stripped,
                    next_line=nxt,
                    allow_unnumbered=allow_unnumbered,
                )

            if heading is not None:
                level, title = heading
                # 遇到新章节/小节标题且当前缓冲已有实质正文，优先在标题前落盘切块
                if buf and buf_body_len >= 120:
                    flush()
                if level == 1:
                    cur_chapter = title
                    cur_sub = ""
                else:
                    cur_sub = title
                new_sec = _compose_section(cur_chapter, cur_sub)
                # 若缓冲为空或仅含页眉/短标题前缀，直接更新为新章节，不沿用上一页旧章节
                if not buf or buf_body_len < 80 or not buf_section:
                    buf_section = new_sec

            # 单行超长时兜底切分
            if len(stripped) > size:
                if buf:
                    flush()
                buf_section = _compose_section(cur_chapter, cur_sub) if role == "body" else ""
                for piece in _split_long_line(stripped, size, overlap):
                    chunks.append(
                        {
                            "loc": loc,
                            "text": piece,
                            "section": buf_section,
                            "role": role,
                        }
                    )
                continue

            # 若加入当前行会超长，则按结构边界落盘并携带 overlap
            if buf and buf_len + len(stripped) + 1 > size:
                prev_lines = list(buf)
                flush()
                buf_section = _compose_section(cur_chapter, cur_sub) if role == "body" else ""
                if table_header and stripped.startswith("|") and not _MD_TABLE_SEP_RE.match(stripped):
                    # Markdown 表格跨块：自动补回表头行，保证每块都能独立看懂列名
                    buf = list(table_header)
                    buf_len = sum(len(x) + 1 for x in buf)
                    buf_body_len = buf_len
                elif overlap > 0:
                    # 非表格段落：回带末尾若干行作为上下文 overlap
                    carry: list[str] = []
                    carry_len = 0
                    for prev_ln in reversed(prev_lines):
                        if carry_len + len(prev_ln) > overlap and carry:
                            break
                        carry.insert(0, prev_ln)
                        carry_len += len(prev_ln) + 1
                    buf = carry
                    buf_len = carry_len
                    buf_body_len = carry_len

            if not buf and not buf_section and role == "body":
                buf_section = _compose_section(cur_chapter, cur_sub)
            buf.append(stripped)
            buf_len += len(stripped) + 1
            if not is_chrome:
                buf_body_len += len(stripped) + 1

        if buf:
            flush()

    stats["chunks"] = len(chunks)
    stats["chunks_with_section"] = sum(1 for c in chunks if c["section"])
    return chunks, stats
