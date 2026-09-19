"""指令解析层测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from astrbot_plugin_analysis import analysis_commands as ac

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 8, 18, 21, 30, tzinfo=TZ)  # 周二


def test_resolve_tzinfo_falls_back_to_utc8() -> None:
    assert ac.resolve_tzinfo("Asia/Shanghai").utcoffset(NOW) == timedelta(hours=8)
    assert ac.resolve_tzinfo("不存在的时区").utcoffset(NOW) == timedelta(hours=8)


@pytest.mark.parametrize(
    ("token", "expected_start", "expected_end"),
    [
        ("今天", (2026, 8, 18), (2026, 8, 19)),
        ("昨天", (2026, 8, 17), (2026, 8, 18)),
        ("前天", (2026, 8, 16), (2026, 8, 17)),
        ("本周", (2026, 8, 17), (2026, 8, 24)),
        ("上周", (2026, 8, 10), (2026, 8, 17)),
        ("本月", (2026, 8, 1), (2026, 9, 1)),
        ("上月", (2026, 7, 1), (2026, 8, 1)),
        ("最近3天", (2026, 8, 16), (2026, 8, 19)),
        ("近7天", (2026, 8, 12), (2026, 8, 19)),
        ("2026-08-01~2026-08-18", (2026, 8, 1), (2026, 8, 19)),
        ("2026-08-18", (2026, 8, 18), (2026, 8, 19)),
    ],
)
def test_parse_range_keywords(token: str, expected_start: tuple, expected_end: tuple) -> None:
    start, end, label, warnings = ac.parse_range(token, TZ, now=NOW)
    assert (start.year, start.month, start.day) == expected_start
    assert start.hour == 0 and start.minute == 0
    assert (end.year, end.month, end.day) == expected_end
    assert end.hour == 0 and end.minute == 0
    assert label
    assert warnings == []


def test_parse_range_reversed_dates_are_swapped() -> None:
    start, end, _label, warnings = ac.parse_range("2026-08-18~2026-08-01", TZ, now=NOW)
    assert start.day == 1 and end.day == 19
    assert any("写反" in item for item in warnings)


def test_parse_range_unknown_token_uses_default() -> None:
    start, end, label, warnings = ac.parse_range("上个世纪", TZ, now=NOW)
    assert (end - start).days == 7
    assert warnings and "没看懂" in warnings[0]
    assert label


def test_parse_range_caps_too_long_span() -> None:
    start, end, _label, warnings = ac.parse_range("2020-01-01~2026-08-18", TZ, now=NOW)
    assert (end - start).days <= ac._MAX_RANGE_DAYS
    assert any("截断" in item for item in warnings)


def test_parse_range_hours() -> None:
    start, end, label, _warnings = ac.parse_range("最近6小时", TZ, now=NOW)
    assert end - start == timedelta(hours=6)
    assert "6小时" in label


def test_parse_day_variants() -> None:
    assert ac.parse_day("2026-8-1").day == 1
    assert ac.parse_day("2026/08/18").month == 8
    assert ac.parse_day("2026年8月18日").day == 18
    assert ac.parse_day("不是日期") is None
    assert ac.parse_day("2026-02-30") is None


def test_parse_spec_positional() -> None:
    result = ac.parse_spec(
        "report", args=["近7天 123456789 pdf"], tz=TZ, now=NOW, current_group_id=""
    )
    assert result.error == ""
    spec = result.spec
    assert spec is not None
    assert spec.group_ids == ["123456789"]
    assert spec.fmt == "pdf"


def test_parse_spec_key_value_form() -> None:
    result = ac.parse_spec(
        "digest",
        args=["range=2026-08-01~2026-08-18 group=123456789,987654321 format=md focus=bug,报错 top=5"],
        tz=TZ,
        now=NOW,
    )
    spec = result.spec
    assert spec is not None
    assert spec.group_ids == ["123456789", "987654321"]
    assert spec.fmt == "md"
    assert spec.focus == ["bug", "报错"]
    assert spec.top == 5
    assert spec.start.day == 1


def test_parse_spec_default_format_is_word() -> None:
    result = ac.parse_spec("report", args=[""], tz=TZ, now=NOW, default_format="pdf")
    assert result.spec is not None
    assert result.spec.fmt == "pdf"
    result2 = ac.parse_spec("report", args=[""], tz=TZ, now=NOW, default_format="")
    assert result2.spec is not None
    assert result2.spec.fmt == "word"


def test_parse_spec_current_group_and_all() -> None:
    current = ac.parse_spec("report", args=["当前"], tz=TZ, now=NOW, current_group_id="555")
    assert current.spec is not None
    assert current.spec.group_ids == ["555"]
    everything = ac.parse_spec("report", args=["全部"], tz=TZ, now=NOW, current_group_id="555")
    assert everything.spec is not None
    assert everything.spec.group_ids == []
    assert everything.spec.group_label == "全部群聊"


def test_parse_spec_free_words_become_focus() -> None:
    result = ac.parse_spec("digest", args=["今天 bug 语音失败 群友吐槽"], tz=TZ, now=NOW)
    assert result.spec is not None
    assert "bug" in result.spec.focus
    assert "语音失败" in result.spec.focus
    assert "群友吐槽" in result.spec.focus


def test_parse_spec_unknown_range_warns_and_defaults() -> None:
    result = ac.parse_spec(
        "report",
        args=["range=随便写的范围"],
        tz=TZ,
        now=NOW,
        default_range="最近3天",
    )
    assert result.spec is not None
    assert (result.spec.end - result.spec.start).days == 3
    assert result.spec.day_span == 3
    assert any("没看懂" in item for item in result.spec.warnings)


def test_parse_spec_free_word_becomes_focus() -> None:
    result = ac.parse_spec("report", args=["随便写的范围"], tz=TZ, now=NOW)
    assert result.spec is not None
    assert result.spec.focus == ["随便写的范围"]
    assert result.spec.day_span == 7


def test_parse_spec_bad_group_warns() -> None:
    result = ac.parse_spec("report", args=["今天 group=abc"], tz=TZ, now=NOW)
    assert result.spec is not None
    assert result.spec.group_ids == []
    assert any("群号" in item for item in result.spec.warnings)


def test_split_tokens_handles_cjk_comma() -> None:
    assert ac.split_tokens("今天， 123456789　pdf") == ["今天", "123456789", "pdf"]


def test_query_spec_describe_and_day_span() -> None:
    result = ac.parse_spec("report", args=["最近3天 pdf"], tz=TZ, now=NOW)
    spec = result.spec
    assert spec is not None
    assert spec.day_span == 3
    text = spec.describe()
    assert "报告格式：pdf" in text


def test_render_help_mentions_commands() -> None:
    text = ac.render_help()
    assert "/analysis report" in text
    assert "/analysis digest" in text
