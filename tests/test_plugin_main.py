"""插件主流程测试：记录钩子、指令分发、报告产出。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from helpers import (
    FakeEvent,
    collect,
    file_components,
    make_plugin,
    run,
    texts,
)

from astrbot_plugin_analysis.usage_store import CallRecord, MessageRecord

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 8, 18, 21, 30, tzinfo=TZ)


def seed(plugin, *, days: int = 2) -> None:
    """往插件数据库里塞几天数据。"""
    records = []
    calls = []
    for offset in range(days):
        stamp = int((NOW - timedelta(days=offset)).timestamp())
        records.append(
            MessageRecord(
                message_id=f"m-{offset}-1",
                ts=stamp,
                content="bot 这个功能又报错了，能不能看看",
                group_id="111",
                group_name="测试一群",
                platform_id="aiocqhttp-1",
                platform_name="aiocqhttp",
                sender_id="20001",
                sender_name="小明",
                called_bot=True,
                bot_aliases=["bot"],
            )
        )
        records.append(
            MessageRecord(
                message_id=f"m-{offset}-2",
                ts=stamp + 5,
                content="随手聊两句",
                group_id="222",
                group_name="测试二群",
                platform_id="aiocqhttp-1",
                platform_name="aiocqhttp",
                sender_id="30001",
                sender_name="路人",
            )
        )
        calls.append(
            CallRecord(
                message_id=f"m-{offset}-1",
                ts=stamp,
                kind="llm",
                group_id="111",
                platform_id="aiocqhttp-1",
                ok=True,
                duration_ms=1200,
            )
        )
    plugin.store.insert_messages(records)
    plugin.store.insert_calls(calls)


def make_llm(text: str = "## 总体结论\n调用稳定。\n\n## 优化建议\n- 调整唤醒词"):
    calls: list[dict] = []

    async def llm_generate(**kwargs):
        calls.append(kwargs)

        class Response:
            completion_text = text
            model = "fake"
            usage = {"total_tokens": 100}

        return Response()

    llm_generate.calls = calls  # type: ignore[attr-defined]
    return llm_generate


# ----------------------------------------------------------------------
# 记录钩子
# ----------------------------------------------------------------------
def test_group_message_is_recorded(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    event = FakeEvent(text="bot 你好", group_name="测试群")
    run(plugin.on_group_message(event))
    run(plugin.recorder.flush())
    rows = plugin.store.fetch_messages(start=0, end=10**12)
    assert len(rows) == 1
    assert rows[0]["called_bot"] == 1
    assert rows[0]["group_name"] == "测试群"
    assert rows[0]["sender_name"] == "小明"
    plugin._test_cleanup()


def test_duplicate_delivery_recorded_once(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    event = FakeEvent(message_id="same", text="hello")
    run(plugin.on_group_message(event))
    run(plugin.on_group_message(event))
    run(plugin.recorder.flush())
    assert plugin.store.count_messages(start=0, end=10**12) == 1
    plugin._test_cleanup()


def test_private_message_is_not_recorded(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    event = FakeEvent(group_id="", text="私聊内容")
    run(plugin.on_group_message(event))
    run(plugin.recorder.flush())
    assert plugin.store.count_messages(start=0, end=10**12) == 0
    plugin._test_cleanup()


def test_ignored_prefix_is_skipped(tmp_path) -> None:
    plugin = make_plugin(tmp_path, config={"record": {"ignore_prefixes": ["#"]}})
    run(plugin.on_group_message(FakeEvent(text="#内部备注")))
    run(plugin.recorder.flush())
    assert plugin.store.count_messages(start=0, end=10**12) == 0
    plugin._test_cleanup()


def test_whitelist_and_blacklist(tmp_path) -> None:
    whitelisted = make_plugin(
        tmp_path, config={"record": {"group_whitelist": ["111"]}}
    )
    run(whitelisted.on_group_message(FakeEvent(group_id="999", text="hi")))
    run(whitelisted.recorder.flush())
    assert whitelisted.store.count_messages(start=0, end=10**12) == 0
    whitelisted._test_cleanup()

    blocked = make_plugin(tmp_path, config={"record": {"group_blacklist": ["111"]}})
    run(blocked.on_group_message(FakeEvent(group_id="111", text="hi")))
    run(blocked.recorder.flush())
    assert blocked.store.count_messages(start=0, end=10**12) == 0
    blocked._test_cleanup()


def test_recording_disabled(tmp_path) -> None:
    plugin = make_plugin(tmp_path, config={"record": {"enabled": False}})
    run(plugin.on_group_message(FakeEvent(text="hi")))
    run(plugin.recorder.flush())
    assert plugin.store.count_messages(start=0, end=10**12) == 0
    plugin._test_cleanup()


def test_detect_alias_records_without_bot_call(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    run(plugin.on_group_message(FakeEvent(text="可可子 在吗")))
    run(plugin.recorder.flush())
    rows = plugin.store.fetch_messages(start=0, end=10**12)
    assert rows[0]["called_bot"] == 1
    assert rows[0]["bot_aliases"] == "可可子"
    plugin._test_cleanup()


def test_persona_name_becomes_alias(tmp_path) -> None:
    plugin = make_plugin(tmp_path, persona_name="可可子")
    assert "可可子" in plugin._bot_aliases()
    plugin._test_cleanup()


def test_mark_called_writes_call_event(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    event = FakeEvent(message_id="x1", text="bot 帮我看看")
    run(plugin.on_group_message(event))
    run(plugin.recorder.flush())
    run(plugin.on_llm_request(event, None))
    overview = plugin.store.overview(start=0, end=10**12)
    assert overview["called_total"] == 1
    assert overview["call_events"] == 1
    plugin._test_cleanup()


def test_bot_reply_is_recorded(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    event = FakeEvent(message_id="r1", text="bot 在吗")
    event.set_result_text("在的，有什么可以帮你")
    run(plugin.after_message_sent(event))
    run(plugin.recorder.flush())
    rows = plugin.store.fetch_messages(start=0, end=10**12)
    assert len(rows) == 1
    assert rows[0]["role"] == "bot"
    assert "在的" in rows[0]["content"]
    plugin._test_cleanup()


def test_bot_reply_recording_can_be_disabled(tmp_path) -> None:
    plugin = make_plugin(tmp_path, config={"record": {"record_bot_replies": False}})
    event = FakeEvent(message_id="r1", text="bot 在吗")
    event.set_result_text("在的")
    run(plugin.after_message_sent(event))
    run(plugin.recorder.flush())
    assert plugin.store.count_messages(start=0, end=10**12) == 0
    plugin._test_cleanup()


# ----------------------------------------------------------------------
# 指令分发
# ----------------------------------------------------------------------
def test_non_admin_is_denied(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    event = FakeEvent(is_admin=False, text="/analysis status")
    results = run(collect(plugin._dispatch(event, "status", "")))
    assert "管理员" in texts(results)[0]
    plugin._test_cleanup()


def test_extra_admin_is_allowed(tmp_path) -> None:
    plugin = make_plugin(tmp_path, config={"access": {"extra_admins": ["20001"]}})
    event = FakeEvent(is_admin=False)
    assert plugin._is_authorized(event, kind="report") is True
    plugin._test_cleanup()


def test_admin_only_can_be_disabled(tmp_path) -> None:
    plugin = make_plugin(tmp_path, config={"access": {"admin_only": False}})
    assert plugin._is_authorized(FakeEvent(is_admin=False), kind="report") is True
    plugin._test_cleanup()


def test_bare_command_shows_help(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    results = run(collect(plugin._dispatch(FakeEvent(), "", "")))
    assert "/analysis report" in texts(results)[0]
    plugin._test_cleanup()


def test_help_subcommand(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    results = run(collect(plugin._dispatch(FakeEvent(), "help", "")))
    assert "调用汇总" in texts(results)[0]
    plugin._test_cleanup()


def test_unknown_subcommand_returns_help(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    results = run(collect(plugin._dispatch(FakeEvent(), "whatever", "")))
    assert "未知子指令" in texts(results)[0]
    plugin._test_cleanup()


def test_dispatch_falls_back_to_message_text(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    event = FakeEvent(text="/analysis status")
    results = run(collect(plugin._dispatch(event, "", "")))
    assert "记录状态" in texts(results)[0]
    plugin._test_cleanup()


def test_groups_and_status_text(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    seed(plugin)
    groups_text = plugin._groups_text()
    assert "111" in groups_text and "测试一群" in groups_text
    status_text = plugin._status_text()
    assert "记录状态" in status_text
    assert "覆盖群聊：2 个" in status_text
    plugin._test_cleanup()


def test_groups_text_without_data(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    assert "还没有任何记录" in plugin._groups_text()
    plugin._test_cleanup()


# ----------------------------------------------------------------------
# 报告与复盘
# ----------------------------------------------------------------------
def test_report_generates_word_file(tmp_path) -> None:
    llm = make_llm()
    plugin = make_plugin(tmp_path, llm=llm)
    seed(plugin)
    event = FakeEvent(text="/analysis report 最近3天")
    results = run(collect(plugin._dispatch(event, "report", "最近3天")))
    files = file_components(results)
    assert files, texts(results)
    assert files[0].name.endswith(".docx")
    assert event._stopped is True
    assert len(llm.calls) == 1
    assert "统计" in llm.calls[0]["prompt"] or "调用率" in llm.calls[0]["prompt"]
    assert llm.calls[0]["system_prompt"]
    plugin._test_cleanup()


def test_report_pdf_format(tmp_path) -> None:
    pytest.importorskip("reportlab")
    plugin = make_plugin(tmp_path, llm=make_llm())
    seed(plugin)
    results = run(collect(plugin._dispatch(FakeEvent(), "report", "最近3天 format=pdf")))
    files = file_components(results)
    assert files and files[0].name.endswith(".pdf")
    plugin._test_cleanup()


def test_report_markdown_and_txt(tmp_path) -> None:
    plugin = make_plugin(tmp_path, llm=make_llm())
    seed(plugin)
    md_files = file_components(
        run(collect(plugin._dispatch(FakeEvent(), "report", "最近3天 md")))
    )
    assert md_files and md_files[0].name.endswith(".md")
    txt_files = file_components(
        run(collect(plugin._dispatch(FakeEvent(), "report", "最近3天 txt")))
    )
    assert txt_files and txt_files[0].name.endswith(".txt")
    plugin._test_cleanup()


def test_report_llm_failure_still_produces_file(tmp_path) -> None:
    async def failing_llm(**_kwargs):
        raise RuntimeError("provider down")

    plugin = make_plugin(tmp_path, llm=failing_llm)
    seed(plugin)
    results = run(collect(plugin._dispatch(FakeEvent(), "report", "最近3天")))
    files = file_components(results)
    assert files, texts(results)
    payload = "".join(texts(results))
    plugin._test_cleanup()
    assert files[0].file
    assert payload or files[0].name


def test_report_without_data_is_reported(tmp_path) -> None:
    plugin = make_plugin(tmp_path, llm=make_llm())
    results = run(collect(plugin._dispatch(FakeEvent(), "report", "最近3天")))
    assert "没有记录" in "".join(texts(results))
    assert not file_components(results)
    plugin._test_cleanup()


def test_report_group_filter_and_unknown_group(tmp_path) -> None:
    plugin = make_plugin(tmp_path, llm=make_llm())
    seed(plugin)
    results = run(
        collect(plugin._dispatch(FakeEvent(), "report", "最近3天 111 word"))
    )
    assert file_components(results)
    unknown = run(
        collect(plugin._dispatch(FakeEvent(), "report", "最近3天 999999"))
    )
    assert "没有记录" in "".join(texts(unknown)) or "没有数据" in "".join(texts(unknown))
    plugin._test_cleanup()


def test_digest_uses_focus_and_transcript(tmp_path) -> None:
    llm = make_llm("## 复盘结论\n发现报错。\n\n## 优先级优化清单\n- P0 修超时")
    plugin = make_plugin(tmp_path, llm=llm)
    seed(plugin)
    results = run(
        collect(plugin._dispatch(FakeEvent(), "digest", "最近3天 bug,报错 focus=语音失败"))
    )
    files = file_components(results)
    assert files and files[0].name.endswith(".docx")
    prompt = llm.calls[0]["prompt"]
    assert "群聊原文剧本" in prompt
    assert "语音失败" in prompt
    assert "bug" in prompt
    plugin._test_cleanup()


def test_digest_default_focus(tmp_path) -> None:
    llm = make_llm()
    plugin = make_plugin(tmp_path, llm=llm)
    seed(plugin)
    run(collect(plugin._dispatch(FakeEvent(), "digest", "最近3天")))
    assert "bug" in llm.calls[0]["prompt"]
    plugin._test_cleanup()


def test_export_writes_jsonl(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    seed(plugin)
    results = run(collect(plugin._dispatch(FakeEvent(), "export", "最近3天")))
    files = file_components(results)
    assert files and files[0].name.endswith(".jsonl")
    content = open(files[0].file, encoding="utf-8").read().splitlines()
    assert content[0].startswith('{"type": "meta"')
    assert len(content) >= 5
    plugin._test_cleanup()


def test_send_mode_admin_pm(tmp_path) -> None:
    plugin = make_plugin(
        tmp_path, llm=make_llm(), config={"report": {"send_mode": "admin_pm"}}
    )
    seed(plugin)
    event = FakeEvent()
    run(collect(plugin._dispatch(event, "report", "最近3天")))
    assert plugin.context.sent
    umo, _chain = plugin.context.sent[0]
    assert umo == "aiocqhttp:FriendMessage:10001"
    plugin._test_cleanup()


def test_extra_recipients_are_used(tmp_path) -> None:
    plugin = make_plugin(
        tmp_path,
        llm=make_llm(),
        config={"report": {"extra_recipients": ["aiocqhttp:GroupMessage:555"]}},
    )
    seed(plugin)
    run(collect(plugin._dispatch(FakeEvent(), "report", "最近3天")))
    assert [umo for umo, _chain in plugin.context.sent] == ["aiocqhttp:GroupMessage:555"]
    plugin._test_cleanup()


def test_report_prune_keeps_limit(tmp_path) -> None:
    plugin = make_plugin(tmp_path, llm=make_llm(), config={"report": {"keep_reports": 1}})
    seed(plugin)
    for _ in range(3):
        run(collect(plugin._dispatch(FakeEvent(), "report", "最近3天")))
    remaining = [item for item in plugin.reports_dir.glob("*") if item.is_file()]
    assert len(remaining) == 1
    plugin._test_cleanup()


# ----------------------------------------------------------------------
# record 开关
# ----------------------------------------------------------------------
def test_record_switch_requires_permission(tmp_path) -> None:
    plugin = make_plugin(
        tmp_path, config={"access": {"admin_only": True, "extra_admins": []}}
    )
    event = FakeEvent(is_admin=False)
    assert "管理员" in plugin._record_switch(event, "off")
    plugin._test_cleanup()


def test_record_switch_group_config_allowed(tmp_path) -> None:
    plugin = make_plugin(
        tmp_path, config={"access": {"allow_group_config": True, "admin_only": True}}
    )
    event = FakeEvent(is_admin=False, group_id="111")
    assert "暂停记录" in plugin._record_switch(event, "off")
    run(plugin.on_group_message(FakeEvent(group_id="111", text="bot hi")))
    run(plugin.recorder.flush())
    assert plugin.store.count_messages(start=0, end=10**12) == 0
    assert "恢复记录" in plugin._record_switch(event, "on")
    plugin._test_cleanup()


def test_record_switch_reset(tmp_path) -> None:
    plugin = make_plugin(tmp_path, config={"access": {"allow_group_config": True}})
    event = FakeEvent(group_id="111")
    plugin._record_switch(event, "off")
    assert "默认策略" in plugin._record_switch(event, "reset")
    assert "用法" in plugin._record_switch(event, "???")
    plugin._test_cleanup()


def test_record_switch_needs_group(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    assert "请在群里" in plugin._record_switch(FakeEvent(group_id=""), "off")
    plugin._test_cleanup()


# ----------------------------------------------------------------------
# 生命周期
# ----------------------------------------------------------------------
def test_initialize_and_terminate(tmp_path) -> None:
    plugin = make_plugin(tmp_path)

    async def scenario() -> None:
        await plugin.initialize()
        await plugin.on_group_message(FakeEvent(text="bot 在吗"))
        await plugin.terminate()

    run(scenario())
    assert plugin.store.count_messages(start=0, end=10**12) == 1
    plugin._test_cleanup()
