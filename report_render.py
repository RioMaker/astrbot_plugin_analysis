"""AstrBot 报告渲染模块（report_render.py）。

把极简的报告结构 :class:`ReportDoc` 渲染成 ``word``（手写 OOXML 的 ``.docx``）、
``pdf``（reportlab）、``md``、``txt`` 四种格式。

依赖策略：``.docx`` 由内置 OOXML 写入器生成（标准库 ``zipfile`` + 手写 XML，
不使用 python-docx，不新增任何第三方依赖）；``reportlab`` 只在生成 PDF 的函数
内部惰性导入，所以环境里没有 reportlab 时本模块仍可 ``import``，只有 PDF 会抛
:class:`ReportRenderError`；PDF 中文字体依次尝试 ``msyh.ttc`` / ``simhei.ttf`` /
``simsun.ttc``（可用 :func:`set_pdf_font_file` 指定别的字体文件），全部失败时回退
reportlab 内置 CID 字体 ``STSong-Light``，保证始终有中文字体可用。

本模块不读环境变量、不联网、不 ``print``，除 :func:`render_report` 收到的
``path`` 之外不写任何文件；所有动态文本都会做 XML 清洗与转义。
"""

from __future__ import annotations

import os
import re
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from .storage_guard import StorageCapacityError


@dataclass
class ReportSection:
    kind: str  # "text" | "bullets" | "table"
    heading: str = ""
    lines: list[str] = field(default_factory=list)       # kind="text"/"bullets"
    headers: list[str] = field(default_factory=list)     # kind="table"
    rows: list[list[str]] = field(default_factory=list)  # kind="table"


@dataclass
class ReportDoc:
    title: str
    subtitle: str = ""
    meta_lines: list[str] = field(default_factory=list)
    sections: list[ReportSection] = field(default_factory=list)


class ReportRenderError(RuntimeError):
    """Raised only when a format cannot be produced at all."""


SUPPORTED_FORMATS: tuple[str, ...] = ("word", "pdf", "md", "txt")

FORMAT_ALIASES: dict[str, str] = {
    "word": "word", "docx": "word", "doc": "word", "w": "word", "pdf": "pdf",
    "p": "pdf", "md": "md", "markdown": "md",
    "txt": "txt", "text": "txt", "plain": "txt",
}

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
_CP_NS = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
_EXT_NS = "http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"
_VT_NS = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"
_CT_RELS = "application/vnd.openxmlformats-package.relationships+xml"
_CT_CORE = "application/vnd.openxmlformats-package.core-properties+xml"
_CT_STYLES = ("application/vnd.openxmlformats-officedocument"
              ".wordprocessingml.styles+xml")
_CT_APP = ("application/vnd.openxmlformats-officedocument"
           ".extended-properties+xml")
# docx 主部件内容类型：规范要求逐字一致，保留为单个长字符串
_CT_MAIN = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"  # noqa: E501
_XML_DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_ASCII_FONT = "Calibri"
_EAST_ASIA_FONT = "Microsoft YaHei"
_DOCX_FONTS = (f'<w:rFonts w:ascii="{_ASCII_FONT}" w:hAnsi="{_ASCII_FONT}" '
               f'w:eastAsia="{_EAST_ASIA_FONT}" w:cs="{_ASCII_FONT}"/>')
_DOCX_TABLE_WIDTH = 9000  # twips：A4 去边距后的正文宽度，约 15.9cm
_DOCX_SECT_PR = (
    '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
    '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" '
    'w:header="851" w:footer="992" w:gutter="0"/>'
    '<w:docGrid w:linePitch="312"/></w:sectPr>'
)
_DOCX_DOC_TEMPLATE = (
    _XML_DECL + '<w:document xmlns:w="{w}" xmlns:r="{r}"><w:body>{body}'
    + _DOCX_SECT_PR + "</w:body></w:document>"
)
# 静态 XML 里的换行只出现在元素之间，对解析无影响。
_DOCX_STYLES_TEMPLATE = _XML_DECL + """<w:styles xmlns:w="{w}"><w:docDefaults>
<w:rPrDefault><w:rPr>{fonts}<w:sz w:val="21"/><w:szCs w:val="21"/>
</w:rPr></w:rPrDefault>
<w:pPrDefault><w:pPr><w:spacing w:after="120" w:line="288" w:lineRule="auto"/>
</w:pPr></w:pPrDefault></w:docDefaults>
<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/>
<w:qFormat/><w:pPr><w:spacing w:after="120" w:line="288" w:lineRule="auto"/></w:pPr>
<w:rPr>{fonts}<w:sz w:val="21"/><w:szCs w:val="21"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/>
<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/>
<w:pPr><w:spacing w:before="240" w:after="160"/><w:jc w:val="center"/></w:pPr>
<w:rPr>{fonts}<w:b/><w:bCs/><w:sz w:val="36"/><w:szCs w:val="36"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/>
<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/>
<w:spacing w:before="240" w:after="120"/><w:outlineLvl w:val="0"/></w:pPr>
<w:rPr>{fonts}<w:b/><w:bCs/><w:sz w:val="28"/><w:szCs w:val="28"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/>
<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/>
<w:spacing w:before="200" w:after="100"/><w:outlineLvl w:val="1"/></w:pPr>
<w:rPr>{fonts}<w:b/><w:bCs/><w:sz w:val="24"/><w:szCs w:val="24"/></w:rPr></w:style>
</w:styles>
"""
_DOCX_CONTENT_TYPES = (
    _XML_DECL + f'<Types xmlns="{_CT_NS}">'
    + f'<Default Extension="rels" ContentType="{_CT_RELS}"/>'
    + '<Default Extension="xml" ContentType="application/xml"/>'
    + "".join(f'<Override PartName="{p}" ContentType="{c}"/>' for p, c in (
        ("/word/document.xml", _CT_MAIN), ("/word/styles.xml", _CT_STYLES),
        ("/docProps/core.xml", _CT_CORE), ("/docProps/app.xml", _CT_APP)))
    + "</Types>\n"
)
_DOCX_ROOT_RELS = (
    _XML_DECL + f'<Relationships xmlns="{_PKG_REL_NS}">'
    + f'<Relationship Id="rId1" Type="{_R_NS}/officeDocument" '
    'Target="word/document.xml"/>'
    + f'<Relationship Id="rId2" Type="{_PKG_REL_NS}/metadata/core-properties" '
    'Target="docProps/core.xml"/>'
    + f'<Relationship Id="rId3" Type="{_R_NS}/extended-properties" '
    'Target="docProps/app.xml"/></Relationships>\n'
)
_DOCX_DOCUMENT_RELS = (
    _XML_DECL + f'<Relationships xmlns="{_PKG_REL_NS}">'
    + f'<Relationship Id="rId1" Type="{_R_NS}/styles" Target="styles.xml"/>'
    "</Relationships>\n"
)
_DOCX_APP_PROPS = (
    _XML_DECL + f'<Properties xmlns="{_EXT_NS}" xmlns:vt="{_VT_NS}">'
    + "<Application>AstrBot Report Renderer</Application>"
    "<DocSecurity>0</DocSecurity><ScaleCrop>false</ScaleCrop>"
    "<Company>AstrBot</Company></Properties>\n"
)
_DOCX_CORE_NS = (
    f'xmlns:cp="{_CP_NS}" xmlns:dc="http://purl.org/dc/elements/1.1/" '
    'xmlns:dcterms="http://purl.org/dc/terms/" '
    'xmlns:dcmitype="http://purl.org/dc/dcmitype/" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
)

_CID_FONT_NAME = "STSong-Light"
_DEFAULT_PDF_FONTS: tuple[tuple[str, int], ...] = (
    (r"C:\Windows\Fonts\msyh.ttc", 0), (r"C:\Windows\Fonts\simhei.ttf", 0),
    (r"C:\Windows\Fonts\simsun.ttc", 0), (r"C:\Windows\Fonts\msyhbd.ttc", 0),
)
_BOLD_TTF_CANDIDATES: tuple[tuple[str, int], ...] = (
    (r"C:\Windows\Fonts\msyhbd.ttc", 0),
)
_PDF_FONT_CACHE: str | None = None
_PDF_BOLD_FONT_CACHE: str | None = None
_PDF_FONT_FILE: str | None = None
_LONG_ASCII_RUN = re.compile(r"[!-~]{41,}")
_MULTI_BLANK_LINE = re.compile(r"\n{3,}")


def _xml_safe(text: object) -> str:
    """剔除 XML 1.0 非法字符（C0 控制符、孤立代理项、U+FFFE/FFFF），保留 emoji。"""
    raw = "" if text is None else (text if isinstance(text, str) else str(text))
    return "".join(ch for ch in raw if ch in "\t\n\r"
                   or 0x20 <= ord(ch) <= 0xD7FF or 0xE000 <= ord(ch) <= 0xFFFD
                   or 0x10000 <= ord(ch) <= 0x10FFFF)


def _escape(text: object) -> str:
    """XML 转义（``&`` ``<`` ``>`` ``"`` ``'``），用于 OOXML 文本与属性。"""
    return (_xml_safe(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;").replace("'", "&apos;"))


def _has_text(value: object) -> bool:
    """清洗后是否还有可见文本。"""
    return bool(_xml_safe(value).strip())


def _section_kind(section: ReportSection) -> str:
    """归一化章节类型，未知类型按普通文本处理。"""
    return str(getattr(section, "kind", "") or "").strip().lower()


def _fit_cells(cells: Sequence[object], columns: int) -> list[str]:
    """把一行单元格补齐/截断到 columns 个。"""
    fixed = [_xml_safe(cell) for cell in list(cells)[:columns]]
    return fixed + [""] * (columns - len(fixed))


def normalize_format(raw: str) -> str:
    """Return one of SUPPORTED_FORMATS; unknown input falls back to 'word'."""
    if raw is None:
        return "word"
    return FORMAT_ALIASES.get(str(raw).strip().lower().lstrip("."), "word")


def docx_writer_available() -> bool:
    """True when the builtin OOXML writer is usable (always True)."""
    return True


def _docx_paragraph(text: object, style_id: str | None = None, bold: bool = False,
                    indent_left: int = 0, hanging: int = 0) -> str:
    """构造 ``w:p``：子元素顺序固定为 ``w:pPr`` 在前、run 在后。"""
    content = _xml_safe(text)
    if not content and style_id is None:
        return "<w:p/>"
    ppr = [f'<w:pStyle w:val="{style_id}"/>'] if style_id else []
    if indent_left or hanging:
        ppr.append(f'<w:ind w:left="{int(indent_left)}" w:hanging="{int(hanging)}"/>')
    run = (f'<w:r><w:rPr>{_DOCX_FONTS}{"<w:b/><w:bCs/>" if bold else ""}</w:rPr>'
           f'<w:t xml:space="preserve">{_escape(content)}</w:t></w:r>')
    return f"<w:p><w:pPr>{''.join(ppr)}</w:pPr>{run}</w:p>"


def _docx_table(section: ReportSection) -> str:
    """构造 ``w:tbl``：tblPr(tblW/tblBorders/tblLayout) + tblGrid + tr/tc。"""
    headers = [_xml_safe(h) for h in (section.headers or [])]
    rows = [[_xml_safe(c) for c in (row or [])] for row in (section.rows or [])]
    columns = max([len(headers)] + [len(r) for r in rows]) if (headers or rows) else 0
    if columns <= 0:
        return ""
    base = max(1, _DOCX_TABLE_WIDTH // columns)
    widths = [base] * (columns - 1) + [_DOCX_TABLE_WIDTH - base * (columns - 1)]
    borders = "".join(
        f'<w:{edge} w:val="single" w:sz="4" w:space="0" w:color="808080"/>'
        for edge in ("top", "left", "bottom", "right", "insideH", "insideV"))

    def row_xml(cells: Sequence[str], bold: bool, shade: bool) -> str:
        tcs = []
        for cell, width in zip(_fit_cells(cells, columns), widths):
            shd = ('<w:shd w:val="clear" w:color="auto" w:fill="EDEDED"/>'
                   if shade else "")
            tcpr = (f'<w:tcW w:w="{width}" w:type="dxa"/>{shd}'
                    '<w:vAlign w:val="center"/>')
            para = _docx_paragraph(cell, style_id="Normal", bold=bold)
            tcs.append(f"<w:tc><w:tcPr>{tcpr}</w:tcPr>{para}</w:tc>")
        return f"<w:tr>{''.join(tcs)}</w:tr>"

    parts = ["<w:tbl><w:tblPr>", f'<w:tblW w:w="{_DOCX_TABLE_WIDTH}" w:type="dxa"/>',
             f"<w:tblBorders>{borders}</w:tblBorders>",
             '<w:tblLayout w:type="fixed"/></w:tblPr><w:tblGrid>',
             "".join(f'<w:gridCol w:w="{w}"/>' for w in widths), "</w:tblGrid>"]
    if headers:
        parts.append(row_xml(headers, bold=True, shade=True))
    parts.extend(row_xml(row, bold=False, shade=False) for row in rows)
    return "".join(parts) + "</w:tbl>"


def _docx_document_xml(doc: ReportDoc) -> str:
    """组装 ``word/document.xml`` 的完整内容。"""
    blocks: list[str] = [_docx_paragraph(doc.title, style_id="Title")]
    if _has_text(doc.subtitle):
        blocks.append(_docx_paragraph(doc.subtitle, style_id="Heading2"))
    blocks.extend(_docx_paragraph(m, style_id="Normal")
                  for m in doc.meta_lines or [] if _has_text(m))
    for section in doc.sections or []:
        if _has_text(section.heading):
            blocks.append(_docx_paragraph(section.heading, style_id="Heading1"))
        kind = _section_kind(section)
        if kind == "table":
            table = _docx_table(section)
            blocks.extend([table, "<w:p/>"] if table else [])  # 空段落防止表格合并
        elif kind == "bullets":
            blocks.extend(_docx_paragraph("• " + str(ln).strip(), style_id="Normal",
                                          indent_left=420, hanging=210)
                          for ln in section.lines or [])
        else:
            blocks.extend(_docx_paragraph(ln, style_id="Normal")
                          for ln in section.lines or [])
    return _DOCX_DOC_TEMPLATE.format(w=_W_NS, r=_R_NS, body="".join(blocks))


def _docx_core_props(doc: ReportDoc) -> str:
    """``docProps/core.xml``：标题、作者、时间戳。"""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts = f'xsi:type="dcterms:W3CDTF">{now}'
    return (_XML_DECL + f"<cp:coreProperties {_DOCX_CORE_NS}>"
            f"<dc:title>{_escape(doc.title)}</dc:title><dc:creator>AstrBot"
            "</dc:creator><cp:lastModifiedBy>AstrBot</cp:lastModifiedBy>"
            f"<dcterms:created {ts}</dcterms:created>"
            f"<dcterms:modified {ts}</dcterms:modified></cp:coreProperties>")


def _write_docx(doc: ReportDoc, target: Path) -> None:
    """把 ``doc`` 写成最小但完全合法的 OOXML ``.docx`` 包。"""
    styles = _DOCX_STYLES_TEMPLATE.format(w=_W_NS, fonts=_DOCX_FONTS)
    parts = (
        ("[Content_Types].xml", _DOCX_CONTENT_TYPES),
        ("_rels/.rels", _DOCX_ROOT_RELS),
        ("word/document.xml", _docx_document_xml(doc)),
        ("word/styles.xml", styles),
        ("word/_rels/document.xml.rels", _DOCX_DOCUMENT_RELS),
        ("docProps/core.xml", _docx_core_props(doc)),
        ("docProps/app.xml", _DOCX_APP_PROPS),
    )
    try:
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, content in parts:
                zf.writestr(name, content.encode("utf-8"))
    except (StorageCapacityError, OSError):
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转成 ReportRenderError
        raise ReportRenderError(f"生成 .docx 失败: {exc}") from exc


def set_pdf_font_file(path: Path | str | None) -> None:
    """指定 PDF 用的 TrueType 中文字体文件；``None`` 恢复默认探测顺序。"""
    global _PDF_FONT_FILE, _PDF_FONT_CACHE, _PDF_BOLD_FONT_CACHE
    _PDF_FONT_FILE = str(path) if path else None
    _PDF_FONT_CACHE = None
    _PDF_BOLD_FONT_CACHE = None


def _pdf_font_candidates() -> list[tuple[str, int]]:
    """返回 ``(字体文件, 子字体索引)`` 候选列表（自定义文件优先）。"""
    candidates = [(_PDF_FONT_FILE, 0)] if _PDF_FONT_FILE else []
    return candidates + list(_DEFAULT_PDF_FONTS)


def _font_alias(font_path: str, index: int, tag: str = "normal") -> str:
    """生成字体别名：reportlab 同名别名只认第一次注册，别名必须随文件变化。"""
    key = f"{font_path}#{index}#{tag}"
    return "AstrBotCJK-" + format(zlib.crc32(key.encode("utf-8")) & 0xFFFFFFFF, "08x")


def _register_cid_font() -> str:
    """注册 CID 中文字体 ``STSong-Light``（失败也不抛异常）。"""
    try:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        pdfmetrics.registerFont(UnicodeCIDFont(_CID_FONT_NAME))
    except Exception:  # noqa: BLE001 - 注册失败时仍返回字体名
        pass
    return _CID_FONT_NAME


def _register_ttf_font(font_path: str, index: int) -> str | None:
    """注册 TrueType 中文字体并建立字体族映射（没有粗体就用常规字重）。"""
    global _PDF_BOLD_FONT_CACHE
    try:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        normal = _font_alias(font_path, index)
        pdfmetrics.registerFont(TTFont(normal, font_path, subfontIndex=index))
    except Exception:  # noqa: BLE001 - 该候选不可用，交给调用方试下一个
        return None
    bold = normal
    for bold_path, bold_index in _BOLD_TTF_CANDIDATES:
        try:
            if not os.path.exists(bold_path):
                continue
            bold = _font_alias(bold_path, bold_index, "bold")
            pdfmetrics.registerFont(TTFont(bold, bold_path, subfontIndex=bold_index))
            break
        except Exception:  # noqa: BLE001 - 没有粗体就退回常规字重
            bold = normal
    try:
        # 必须建立字体族映射，否则段落里的 <b> 会因 tt2ps 找不到字形而报错
        pdfmetrics.registerFontFamily(normal, normal=normal, bold=bold,
                                      italic=normal, boldItalic=bold)
    except Exception:  # noqa: BLE001 - 映射失败不影响常规字重渲染
        pass
    _PDF_BOLD_FONT_CACHE = bold
    return normal


def _resolve_pdf_font() -> str:
    """解析并注册 PDF 中文字体，返回 reportlab 字体名（永不抛异常）。"""
    global _PDF_FONT_CACHE
    if _PDF_FONT_CACHE:
        return _PDF_FONT_CACHE
    try:
        from reportlab.pdfbase import pdfmetrics  # noqa: F401 - 探活 reportlab
    except Exception:  # noqa: BLE001 - reportlab 缺失时退化为字体名本身
        return _CID_FONT_NAME
    for font_path, index in _pdf_font_candidates():
        if os.path.exists(font_path):
            _PDF_FONT_CACHE = _register_ttf_font(font_path, index)
            if _PDF_FONT_CACHE:
                return _PDF_FONT_CACHE
    _PDF_FONT_CACHE = _register_cid_font()
    return _PDF_FONT_CACHE


def _resolve_pdf_bold_font(base_font: str) -> str:
    """返回与基础字体配套的粗体字体名，没有就复用基础字体。"""
    return _PDF_BOLD_FONT_CACHE if (base_font == _PDF_FONT_CACHE
                                    and _PDF_BOLD_FONT_CACHE) else base_font


def pdf_font_name() -> str:
    """Return the registered reportlab font name that supports Chinese."""
    return _resolve_pdf_font()


def _split_long_ascii_runs(text: str, chunk: int = 40) -> str:
    """在超长 ASCII 连续串（>40 字符，如 URL）里插入零宽空格便于换行。"""
    return _LONG_ASCII_RUN.sub(
        lambda m: "\u200b".join(m.group(0)[i:i + chunk]
                                for i in range(0, len(m.group(0)), chunk)), text)


def _pdf_markup(text: object) -> str:
    """把任意文本转成安全的 reportlab 段落标记（转义 + 换行 + 可断行）。"""
    safe = _split_long_ascii_runs(_xml_safe(text))
    safe = safe.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return safe.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br/>")


def _pdf_table(section: ReportSection, cell_style, head_style, available: float):
    """构造 PDF 表格：表头加粗浅灰、细网格、跨页重复表头。"""
    from reportlab.lib import colors
    from reportlab.platypus import Paragraph, Table, TableStyle
    headers = [_xml_safe(h) for h in (section.headers or [])]
    rows = [[_xml_safe(c) for c in (row or [])] for row in (section.rows or [])]
    columns = max([len(headers)] + [len(r) for r in rows]) if (headers or rows) else 0
    if columns <= 0:
        return None
    has_header = any(h.strip() for h in headers)
    data: list[list[object]] = ([[Paragraph(f"<b>{_pdf_markup(c)}</b>", head_style)
                                  for c in _fit_cells(headers, columns)]]
                                if has_header else [])
    data.extend([Paragraph(_pdf_markup(c), cell_style)
                 for c in _fit_cells(row, columns)] for row in rows)
    if not data:
        return None
    col_width = max(24.0, available / columns)
    table = Table(data, colWidths=[col_width] * columns, hAlign="LEFT",
                  repeatRows=1 if has_header else 0)
    style = [("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#9A9A9A")),
             ("VALIGN", (0, 0), (-1, -1), "TOP"),
             ("LEFTPADDING", (0, 0), (-1, -1), 4),
             ("RIGHTPADDING", (0, 0), (-1, -1), 4),
             ("TOPPADDING", (0, 0), (-1, -1), 3),
             ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]
    if has_header:
        style.append(("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EDEDED")))
        style.append(("VALIGN", (0, 0), (-1, 0), "MIDDLE"))
    table.setStyle(TableStyle(style))
    return table


def _pdf_styles(font_name: str, bold_font: str) -> dict:
    """构造正文/标题/表格等 ParagraphStyle 集合。"""
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle as PS
    grey = colors.HexColor("#555555")
    body = PS("AstrBotBody", fontName=font_name, fontSize=10.5, leading=16,
              wordWrap="CJK", spaceAfter=4)
    cell = PS("AstrBotCell", parent=body, fontSize=9, leading=13, spaceAfter=0)
    return {"body": body, "cell": cell,
            "head_cell": PS("AstrBotHeadCell", parent=cell, fontName=bold_font),
            "title": PS("AstrBotTitle", parent=body, fontName=bold_font, fontSize=18,
                        leading=26, alignment=1, spaceAfter=8),
            "subtitle": PS("AstrBotSubtitle", parent=body, fontSize=12, leading=18,
                           alignment=1, spaceAfter=6, textColor=grey),
            "heading": PS("AstrBotHeading", parent=body, fontName=bold_font,
                          fontSize=14, leading=20, spaceBefore=10, spaceAfter=6),
            "meta": PS("AstrBotMeta", parent=body, fontSize=9, leading=13,
                       spaceAfter=2, textColor=grey),
            "bullet": PS("AstrBotBullet", parent=body, leftIndent=14, bulletIndent=4,
                         spaceAfter=2)}


def _build_pdf(doc: ReportDoc, target: Path, font_name: str) -> None:
    """用 reportlab 构建 PDF（reportlab 只在这个函数内部被导入）。"""
    if font_name == _CID_FONT_NAME:
        _register_cid_font()  # 回退路径必须确保 CID 字体已注册
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    styles = _pdf_styles(font_name, _resolve_pdf_bold_font(font_name))
    margin, story = 2 * cm, []
    story.append(Paragraph(_pdf_markup(doc.title), styles["title"]))
    if _has_text(doc.subtitle):
        story.append(Paragraph(_pdf_markup(doc.subtitle), styles["subtitle"]))
    story.extend(
        Paragraph(_pdf_markup(m), styles["meta"])
        for m in doc.meta_lines or []
        if _has_text(m)
    )
    story.append(Spacer(1, 8))
    for section in doc.sections or []:
        if _has_text(section.heading):
            story.append(Paragraph(_pdf_markup(section.heading), styles["heading"]))
        kind = _section_kind(section)
        if kind == "table":
            table = _pdf_table(
                section, styles["cell"], styles["head_cell"], A4[0] - 2 * margin
            )
            story.extend([table, Spacer(1, 10)] if table is not None else [])
        elif kind == "bullets":
            story.extend(
                Paragraph("• " + _pdf_markup(ln), styles["bullet"])
                for ln in section.lines or []
                if _has_text(ln)
            )
        else:
            story.extend(
                Paragraph(_pdf_markup(ln), styles["body"])
                if _has_text(ln)
                else Spacer(1, 6)
                for ln in section.lines or []
            )
    SimpleDocTemplate(
        target if hasattr(target, "write") else str(target),
        pagesize=A4,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=margin,
        author="AstrBot",
        subject=_xml_safe(doc.subtitle),
        title=_xml_safe(doc.title) or "AstrBot Report",
    ).build(story)


def _write_pdf(doc: ReportDoc, target: Path) -> None:
    """写 PDF；首次失败时用 CID 字体重试一次，仍失败则抛 ReportRenderError。"""
    font_name = _resolve_pdf_font()
    try:
        _build_pdf(doc, target, font_name)
    except (StorageCapacityError, OSError):
        raise
    except Exception as first:  # noqa: BLE001 - 需要按需求回退重试
        if font_name == _CID_FONT_NAME:
            raise ReportRenderError(f"生成 PDF 失败: {first}") from first
        try:
            if hasattr(target, "seek"):
                target.seek(0)
                target.truncate(0)
            _build_pdf(doc, target, _CID_FONT_NAME)
        except (StorageCapacityError, OSError):
            raise
        except Exception as second:  # noqa: BLE001 - 回退也失败，报原始异常
            raise ReportRenderError(
                f"生成 PDF 失败: {first}；回退 CID 字体后仍失败: {second}"
            ) from first


def _markdown_table(section: ReportSection) -> str:
    """渲染 Markdown 表格；每行按列数补齐/截断（单元格转义 ``|`` 与换行）。"""
    def cell(value: object) -> str:
        safe = _xml_safe(value).replace("\r\n", "\n").replace("\r", "\n")
        return safe.replace("|", "\\|").replace("\n", "<br>").strip()
    headers = [cell(h) for h in (section.headers or [])]
    rows = [[cell(c) for c in (row or [])] for row in (section.rows or [])]
    columns = max([len(headers)] + [len(r) for r in rows]) if (headers or rows) else 0
    if columns <= 0:
        return ""
    head = _fit_cells(headers, columns) if headers else [""] * columns
    lines = ["| " + " | ".join(head) + " |",
             "| " + " | ".join(["---"] * columns) + " |",
             *("| " + " | ".join(_fit_cells(row, columns)) + " |" for row in rows)]
    return "\n".join(lines)


def markdown_text(doc: ReportDoc) -> str:
    """Pure markdown serialization (used for 'md' and as LLM/file fallback)."""
    out: list[str] = [f"# {_xml_safe(doc.title).strip()}"]
    if _has_text(doc.subtitle):
        out.extend(["", f"*{_xml_safe(doc.subtitle).strip()}*"])
    out.extend(f"- {_xml_safe(m).strip()}"
               for m in doc.meta_lines or [] if _has_text(m))
    for section in doc.sections or []:
        out.append("")
        if _has_text(section.heading):
            out.extend([f"## {_xml_safe(section.heading).strip()}", ""])
        kind = _section_kind(section)
        if kind == "table":
            table = _markdown_table(section)
            out.extend([table, ""] if table else [])
        elif kind == "bullets":
            out.extend(f"- {_xml_safe(ln).strip()}"
                       for ln in section.lines or [] if _has_text(ln))
        else:
            for line in section.lines or []:
                out.extend([_xml_safe(line).strip(), ""])
    return _MULTI_BLANK_LINE.sub("\n\n", "\n".join(out)).strip() + "\n"


def plain_text(doc: ReportDoc) -> str:
    """Pure plain-text serialization."""
    title = _xml_safe(doc.title).strip()
    out: list[str] = [title, "=" * max(8, len(title))]
    if _has_text(doc.subtitle):
        out.extend(["", _xml_safe(doc.subtitle).strip()])
    out.extend(_xml_safe(m).strip() for m in doc.meta_lines or [] if _has_text(m))
    for section in doc.sections or []:
        out.append("")
        if _has_text(section.heading):
            heading = _xml_safe(section.heading).strip()
            out.extend([heading, "-" * max(6, len(heading))])
        kind = _section_kind(section)
        if kind == "table":
            table = _markdown_table(section)
            out.extend([table] if table else [])
        elif kind == "bullets":
            out.extend("  • " + _xml_safe(ln).strip()
                       for ln in section.lines or [] if _has_text(ln))
        else:
            out.extend(_xml_safe(ln).strip() for ln in section.lines or [])
    return _MULTI_BLANK_LINE.sub("\n\n", "\n".join(out)).strip() + "\n"


def render_report(
    doc: ReportDoc, path: Path | str, fmt: str = "word", *, stream=None
) -> Path:
    """Render `doc` to `path`. Returns the written Path. Creates parent dirs."""
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ReportRenderError(f"创建目录 {target.parent} 失败: {exc}") from exc
    kind = normalize_format(fmt)
    destination = stream if stream is not None else target
    if kind == "word":
        _write_docx(doc, destination)
    elif kind == "pdf":
        _write_pdf(doc, destination)
    else:
        try:
            text = markdown_text(doc) if kind == "md" else plain_text(doc)
            if stream is not None:
                stream.write(text.encode("utf-8"))
            else:
                target.write_text(text, encoding="utf-8")
        except OSError as exc:
            if stream is not None:
                raise
            raise ReportRenderError(f"写入 {target} 失败: {exc}") from exc
    return target
