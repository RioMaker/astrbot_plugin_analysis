"""报告渲染层测试：docx / pdf / md / txt 四种格式。"""

from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from astrbot_plugin_analysis.report_render import (
    FORMAT_ALIASES,
    ReportDoc,
    ReportSection,
    markdown_text,
    normalize_format,
    plain_text,
    render_report,
)

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

NASTY_TEXT = "群友说：<script>&amp; 出错了 🎉 https://example.com/" + "a" * 80


def sample_doc() -> ReportDoc:
    return ReportDoc(
        title="Bot 调用汇总报告",
        subtitle="2026-08-01 ~ 2026-08-18 · 全部群聊",
        meta_lines=["生成时间：2026-08-18 21:30:00", "数据来源：本地记录库"],
        sections=[
            ReportSection(
                kind="text",
                heading="一、总体概况",
                lines=["消息 128 条", "调用 64 次", NASTY_TEXT],
            ),
            ReportSection(
                kind="bullets",
                heading="二、优化建议",
                lines=["调整唤醒词", "增加超时提示"],
            ),
            ReportSection(
                kind="table",
                heading="三、群聊明细",
                headers=["群号", "消息数", "调用次数", "调用率", "备注"],
                rows=[
                    ["123456789", "820", "64", "7.8%", NASTY_TEXT],
                    ["987654321", "410", "44", "10.7%", "正常"],
                    ["555555555", "260", "20", "7.7%", "偏少"],
                ],
            ),
        ],
    )


def test_normalize_format_aliases() -> None:
    assert normalize_format("docx") == "word"
    assert normalize_format("PDF") == "pdf"
    assert normalize_format("markdown") == "md"
    assert normalize_format("未知格式") == "word"
    assert set(FORMAT_ALIASES.values()) <= {"word", "pdf", "md", "txt"}


@pytest.mark.parametrize(
    ("fmt", "suffix"),
    [("word", ".docx"), ("md", ".md"), ("txt", ".txt")],
)
def test_render_supported_formats(tmp_path: Path, fmt: str, suffix: str) -> None:
    target = render_report(sample_doc(), tmp_path / f"report_{fmt}{suffix}", fmt)
    assert target.exists() and target.stat().st_size > 0


def test_docx_is_valid_ooxml(tmp_path: Path) -> None:
    target = render_report(sample_doc(), tmp_path / "report.docx", "word")
    with zipfile.ZipFile(target) as archive:
        names = set(archive.namelist())
        assert "[Content_Types].xml" in names
        assert "_rels/.rels" in names
        assert "word/document.xml" in names
        assert "word/styles.xml" in names
        content_types = archive.read("[Content_Types].xml").decode("utf-8")
        assert "wordprocessingml.document.main+xml" in content_types
        document = archive.read("word/document.xml")

    root = ET.fromstring(document)
    texts = [node.text or "" for node in root.iter(f"{W_NS}t")]
    joined = "".join(texts)
    assert "Bot 调用汇总报告" in joined
    assert "群聊明细" in joined
    assert "🎉" in joined
    assert "<script>" in joined  # 必须被正确转义后保留原文
    assert root.tag == f"{W_NS}document"
    tables = list(root.iter(f"{W_NS}tbl"))
    assert len(tables) == 1
    rows = list(tables[0].iter(f"{W_NS}tr"))
    assert len(rows) == 4  # 表头 + 3 行


def test_docx_escapes_illegal_control_chars(tmp_path: Path) -> None:
    doc = ReportDoc(
        title="控制字符",
        sections=[ReportSection(kind="text", heading="测试", lines=["a\x00b\x07c"])],
    )
    target = render_report(doc, tmp_path / "ctrl.docx", "word")
    with zipfile.ZipFile(target) as archive:
        document = archive.read("word/document.xml")
    ET.fromstring(document)  # 能解析即说明没有非法字符


def test_pdf_renders_with_chinese(tmp_path: Path) -> None:
    pytest.importorskip("reportlab")
    target = render_report(sample_doc(), tmp_path / "report.pdf", "pdf")
    payload = target.read_bytes()
    assert payload.startswith(b"%PDF")
    assert len(payload) > 2000


def test_markdown_and_text_serialisation() -> None:
    markdown = markdown_text(sample_doc())
    assert "# Bot 调用汇总报告" in markdown
    assert "## 一、总体概况" in markdown
    assert "| 群号 |" in markdown
    plain = plain_text(sample_doc())
    assert "Bot 调用汇总报告" in plain
    assert "• 调整唤醒词" in plain or "- 调整唤醒词" in plain


def test_render_creates_parent_dirs(tmp_path: Path) -> None:
    target = render_report(sample_doc(), tmp_path / "deep" / "nested" / "r.md", "md")
    assert target.exists()


def test_render_empty_doc(tmp_path: Path) -> None:
    doc = ReportDoc(title="空报告")
    target = render_report(doc, tmp_path / "empty.docx", "word")
    assert target.stat().st_size > 0
    assert "空报告" in markdown_text(doc)


def test_unknown_format_falls_back_to_word(tmp_path: Path) -> None:
    target = render_report(sample_doc(), tmp_path / "r.docx", "docx")
    assert target.exists()
