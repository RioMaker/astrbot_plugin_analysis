"""存储层与聚合层测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from astrbot_plugin_analysis.aggregate import (
    build_digest_material,
    build_report_sections,
    collect_stats,
    format_transcript,
    tz_sql_offset,
)
from astrbot_plugin_analysis.usage_store import (
    ROLE_BOT,
    CallRecord,
    MessageRecord,
    UsageStore,
    detect_keywords,
    looks_like_error,
)

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 8, 18, 21, 30, tzinfo=TZ)


def ts(day: int, hour: int = 12, minute: int = 0) -> int:
    return int(datetime(2026, 8, day, hour, minute, tzinfo=TZ).timestamp())


@pytest.fixture()
def store(tmp_path) -> UsageStore:
    return UsageStore(tmp_path / "analysis.sqlite3")


def seed(store: UsageStore) -> None:
    """造三天、两个群的数据。"""
    records = [
        MessageRecord(
            message_id="a1",
            ts=ts(16, 10),
            content="bot 帮我看看这个",
            group_id="111",
            group_name="一群",
            platform_id="p1",
            platform_name="aiocqchot",
            sender_id="20001",
            sender_name="小明",
            called_bot=True,
            bot_aliases=["bot"],
            keywords=detect_keywords("bot 帮我看看这个"),
        ),
        MessageRecord(
            message_id="a2",
            ts=ts(16, 10, 1),
            content="[图片] 又报错了 timeout",
            group_id="111",
            group_name="一群",
            platform_id="p1",
            sender_id="20002",
            sender_name="小红",
            content_type="image",
            keywords=detect_keywords("[图片] 又报错了 timeout"),
        ),
        MessageRecord(
            message_id="a3",
            ts=ts(17, 20),
            content="可可子你真好用，谢谢",
            group_id="111",
            group_name="一群",
            platform_id="p1",
            sender_id="20003",
            sender_name="小刚",
            called_bot=True,
            bot_aliases=["可可子"],
            keywords=detect_keywords("可可子你真好用，谢谢"),
        ),
        MessageRecord(
            message_id="a4",
            ts=ts(17, 20, 1),
            content="答案是这个",
            role=ROLE_BOT,
            group_id="111",
            group_name="一群",
            platform_id="p1",
            sender_id="19999",
            sender_name="bot",
        ),
        MessageRecord(
            message_id="b1",
            ts=ts(18, 9),
            content="普通聊天内容",
            group_id="222",
            group_name="二群",
            platform_id="p1",
            sender_id="30001",
            sender_name="路人",
        ),
    ]
    assert store.insert_messages(records) == len(records)
    store.mark_called("p1", "a2", ["bot"])
    store.insert_calls(
        [
            CallRecord(message_id="a1", ts=ts(16, 10), kind="llm", group_id="111", ok=True),
            CallRecord(
                message_id="a2",
                ts=ts(16, 10, 1),
                kind="llm",
                group_id="111",
                ok=False,
                duration_ms=20000,
                detail="timeout",
            ),
        ]
    )


# ----------------------------------------------------------------------
# 关键词与工具函数
# ----------------------------------------------------------------------
def test_detect_keywords_groups() -> None:
    hits = dict(detect_keywords("bot 又报错了，能不能修一下"))
    assert hits.get("报错") == "bug"
    assert hits.get("能不能") == "feedback"
    categories = {category for _word, category in detect_keywords("bot 帮我看看这个")}
    assert "feedback" in categories


def test_detect_keywords_empty() -> None:
    assert detect_keywords("") == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [("又报错了", True), ("Traceback happened", True), ("今天天气不错", False), ("", False)],
)
def test_looks_like_error(text: str, expected: bool) -> None:
    assert looks_like_error(text) is expected


def test_tz_sql_offset_formats() -> None:
    assert tz_sql_offset(TZ) == "+8 hours"
    assert tz_sql_offset(timezone.utc) == "+0 hours"
    half = timezone(timedelta(hours=5, minutes=30))
    assert tz_sql_offset(half) == "+5 hours +30 minutes"
    assert tz_sql_offset(timezone(timedelta(hours=-4))) == "-4 hours"


# ----------------------------------------------------------------------
# 写入与读取
# ----------------------------------------------------------------------
def test_insert_messages_is_idempotent(store: UsageStore) -> None:
    seed(store)
    duplicate = MessageRecord(
        message_id="a1",
        ts=ts(16, 10),
        content="重复",
        group_id="111",
        platform_id="p1",
    )
    assert store.insert_messages([duplicate]) == 0
    assert store.count_messages(start=ts(1), end=ts(31)) == 5


def test_mark_called_updates_flag_and_group_counter(store: UsageStore) -> None:
    seed(store)
    assert store.mark_called("p1", "b1", []) == 1
    assert store.mark_called("p1", "b1", []) == 0  # 已标记过不再重复计数
    labels = {item["group_id"]: item for item in store.group_options()}
    assert labels["222"]["call_count"] == 1


def test_group_options_and_labels(store: UsageStore) -> None:
    seed(store)
    rows = store.group_options()
    assert {row["group_id"] for row in rows} == {"111", "222"}
    assert rows[0]["message_count"] >= rows[-1]["message_count"]
    labels = store.group_labels(["111"])
    assert labels["111"] == "一群"


def test_overview_counts(store: UsageStore) -> None:
    seed(store)
    overview = store.overview(start=ts(1), end=ts(31))
    assert overview["total"] == 5
    assert overview["bot_total"] == 1
    assert overview["called_total"] == 3
    assert overview["group_count"] == 2
    assert overview["user_count"] == 4
    assert overview["call_events"] == 2
    assert overview["failed_calls"] == 1
    assert overview["avg_call_ms"] == 20000


def test_group_stats_ratio_and_scope(store: UsageStore) -> None:
    seed(store)
    stats = store.group_stats(start=ts(1), end=ts(31))
    first = stats[0]
    assert first["group_id"] == "111"
    assert first["message_count"] == 4
    assert first["call_count"] == 3
    assert 0 < first["call_ratio"] <= 1
    only_two = store.group_stats(start=ts(1), end=ts(31), group_ids=["222"])
    assert [item["group_id"] for item in only_two] == ["222"]


def test_daily_and_hourly_distribution(store: UsageStore) -> None:
    seed(store)
    daily = store.daily_distribution(start=ts(1), end=ts(31), tz_offset="+8 hours")
    assert [item["day"] for item in daily] == ["2026-08-16", "2026-08-17", "2026-08-18"]
    hourly = store.hourly_distribution(start=ts(1), end=ts(31), tz_offset="+8 hours")
    hours = {int(item["hour"]) for item in hourly}
    assert {9, 10, 20} <= hours


def test_keyword_stats_and_error_samples(store: UsageStore) -> None:
    seed(store)
    keywords = store.keyword_stats(start=ts(1), end=ts(31))
    categories = {item["category"] for item in keywords["categories"]}
    assert "bug" in categories
    assert "feedback" in categories
    assert keywords["samples"]
    errors = store.error_samples(start=ts(1), end=ts(31))
    assert errors and "报错" in str(errors[0]["content"])


def test_content_type_and_alias_stats(store: UsageStore) -> None:
    seed(store)
    types = {item["content_type"] for item in store.content_type_stats(start=ts(1), end=ts(31))}
    assert {"text", "image"} <= types
    aliases = {item["alias"] for item in store.alias_stats(start=ts(1), end=ts(31))}
    assert {"bot", "可可子"} <= aliases


def test_fetch_messages_sorted(store: UsageStore) -> None:
    seed(store)
    rows = store.fetch_messages(start=ts(1), end=ts(31))
    assert [row["ts"] for row in rows] == sorted(row["ts"] for row in rows)
    calls_only = store.fetch_messages(start=ts(1), end=ts(31), only_calls=True)
    assert all(row["called_bot"] for row in calls_only)


def test_fetch_recent_messages_respects_budget(store: UsageStore) -> None:
    seed(store)
    rows = store.fetch_recent_messages(start=ts(1), end=ts(31), char_budget=60)
    assert rows
    assert [row["ts"] for row in rows] == sorted(row["ts"] for row in rows)
    assert store.fetch_recent_messages(start=ts(1), end=ts(31), char_budget=0) == []


def test_purge_before_removes_old_rows(store: UsageStore) -> None:
    seed(store)
    removed = store.purge_before(ts(17))
    assert removed["messages"] == 2
    assert store.count_messages(start=ts(1), end=ts(31)) == 3


def test_db_size_positive(store: UsageStore) -> None:
    seed(store)
    assert store.db_size() > 0


def test_log_llm_and_optimize(store: UsageStore) -> None:
    store.log_llm(
        task="report",
        provider_id="p",
        model="m",
        prompt_chars=10,
        reply_chars=20,
        ok=True,
        error="",
        duration_ms=5,
        ts=ts(18),
    )
    store.optimize()  # 不应抛异常


# ----------------------------------------------------------------------
# 聚合层
# ----------------------------------------------------------------------
def test_collect_stats_full_pipeline(store: UsageStore) -> None:
    seed(store)
    stats = collect_stats(store, start=NOW - timedelta(days=3), end=NOW, tz=TZ, top=5)
    assert stats.empty is False
    assert int(stats.overview["total"]) == 5
    assert stats.call_rate == pytest.approx(0.6)
    assert stats.peak_hour() is not None
    assert stats.busiest_day() is not None
    assert stats.window_days == 3
    assert stats.per_active_day > 0
    assert stats.quiet_days() == []
    assert stats.active_days() == 3


def test_collect_stats_empty_range(store: UsageStore) -> None:
    stats = collect_stats(
        store,
        start=datetime(2020, 1, 1, tzinfo=TZ),
        end=datetime(2020, 1, 2, tzinfo=TZ),
        tz=TZ,
    )
    assert stats.empty is True
    sections = build_report_sections(stats)
    assert sections and sections[0]["heading"] == "没有数据"


def test_collect_stats_notes_detect_silent_group(store: UsageStore) -> None:
    seed(store)
    assert not any("从未调用过" in note for note in collect_stats(
        store, start=NOW - timedelta(days=3), end=NOW, tz=TZ
    ).notes)


def test_build_report_sections_contains_tables(store: UsageStore) -> None:
    seed(store)
    stats = collect_stats(store, start=NOW - timedelta(days=3), end=NOW, tz=TZ, top=5)
    sections = build_report_sections(stats, top=5)
    headings = [section["heading"] for section in sections]
    assert any("总体概况" in item for item in headings)
    assert any("群聊调用明细" in item for item in headings)
    table = next(section for section in sections if section["kind"] == "table")
    assert table["headers"]
    assert all(len(row) == len(table["headers"]) for row in table["rows"])


def test_quiet_days_reported(store: UsageStore) -> None:
    store.insert_messages(
        [MessageRecord(message_id="q1", ts=ts(16), content="hi", group_id="111", platform_id="p1")]
    )
    stats = collect_stats(
        store,
        start=datetime(2026, 8, 16, tzinfo=TZ),
        end=datetime(2026, 8, 19, tzinfo=TZ),
        tz=TZ,
    )
    assert stats.quiet_days() == ["2026-08-17", "2026-08-18"]
    assert any("完全没有消息" in note for note in stats.notes)


def test_build_digest_material_pairs_context(store: UsageStore) -> None:
    seed(store)
    material = build_digest_material(
        store,
        start=NOW - timedelta(days=3),
        end=NOW,
        char_budget=2000,
        focus=["报错"],
        tz=TZ,
    )
    assert material["message_count"] > 0
    assert "===== 群 111" in material["transcript"]
    assert "BOT:" in material["transcript"]
    assert material["evidence"] and "报错" in material["evidence"][0]


def test_format_transcript_honours_budget(store: UsageStore) -> None:
    rows = [
        {
            "ts": ts(18, 10, index),
            "role": "user",
            "group_id": "111",
            "group_name": "一群",
            "sender_name": f"用户{index}",
            "content": "内容" * 20,
            "called_bot": index % 2 == 0,
        }
        for index in range(20)
    ]
    text = format_transcript(rows, 300, tz=TZ)
    assert len(text) < 600
    assert "长度上限" in text or len(text) <= 320
