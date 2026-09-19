"""记录器与 LLM 汇总层测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from helpers import FakeEvent, drain, make_plugin, run

from astrbot.api.message_components import At, File, Image, Plain, Record
from astrbot_plugin_analysis import llm_summary as ls
from astrbot_plugin_analysis import recorder as rec
from astrbot_plugin_analysis.usage_store import UsageStore

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 8, 18, 21, 30, tzinfo=TZ)


# ----------------------------------------------------------------------
# 内容抽取
# ----------------------------------------------------------------------
def test_extract_content_text_only() -> None:
    event = FakeEvent(text="你好呀")
    content, kind = rec.extract_content(event)
    assert content == "你好呀"
    assert kind == "text"


def test_extract_content_with_rich_components() -> None:
    event = FakeEvent(
        text="看看这个",
        chain=[Plain("看看这个"), Image(file="a.png"), At(qq="123", name="小明")],
    )
    content, kind = rec.extract_content(event)
    assert "[图片]" in content
    assert "@小明" in content
    assert kind == "image"


def test_extract_content_voice_and_file() -> None:
    voice = FakeEvent(chain=[Record(file="a.wav")], text="")
    assert rec.extract_content(voice)[1] == "voice"
    file_event = FakeEvent(chain=[File(file="a.zip", name="资料.zip")], text="")
    content, kind = rec.extract_content(file_event)
    assert kind == "file"
    assert "资料.zip" in content


def test_extract_content_strips_control_chars_and_truncates() -> None:
    event = FakeEvent(text="a\x00b\x07c" + "字" * 400)
    content, _kind = rec.extract_content(event, max_chars=50)
    assert "\x00" not in content
    assert len(content) <= 50
    assert content.endswith("…")


def test_classify_content_type_priority() -> None:
    assert rec.classify_content_type({"file"}, True) == "file"
    assert rec.classify_content_type({"image", "record"}, True) == "mixed"
    assert rec.classify_content_type({"at"}, True) == "at"
    assert rec.classify_content_type(set(), False) == "unknown"


def test_detect_alias_hits_is_case_insensitive() -> None:
    assert rec.detect_alias_hits("BOT 在吗", ["bot", "可可子"]) == ["bot"]
    assert rec.detect_alias_hits("在吗", ["bot"]) == []


def test_should_ignore_content() -> None:
    assert rec.should_ignore_content("#命令", ["#", "//"]) is True
    assert rec.should_ignore_content("正常聊天", ["#"]) is False
    assert rec.should_ignore_content("", ["#"]) is True


def test_is_bot_message() -> None:
    assert rec.is_bot_message(FakeEvent(sender_id="19999", self_id="19999")) is True
    assert rec.is_bot_message(FakeEvent(sender_id="20001", self_id="19999")) is False


def test_event_accessors_handle_missing_methods() -> None:
    class Bare:
        pass

    bare = Bare()
    assert rec.event_group_id(bare) == ""
    assert rec.event_platform_id(bare) == ""
    assert rec.event_sender_id(bare) == ""
    assert rec.event_message_id(bare) == ""
    assert rec.event_message_str(bare) == ""
    assert isinstance(rec.event_timestamp(bare), int)


# ----------------------------------------------------------------------
# 批量写入器
# ----------------------------------------------------------------------
def test_recorder_batches_and_dedupes(tmp_path) -> None:
    store = UsageStore(tmp_path / "s.sqlite3")
    recorder = rec.MessageRecorder(store, flush_interval=0.01)

    async def scenario() -> tuple[int, bool]:
        recorder.start()
        first = rec.MessageRecord(message_id="x1", ts=1, content="hi", group_id="1")
        recorder.enqueue_message(first)
        recorder.enqueue_message(
            rec.MessageRecord(message_id="x2", ts=2, content="hi2", group_id="1")
        )
        inserted = await recorder.flush()
        again = rec.MessageRecorder(store, flush_interval=0.01)
        again.enqueue_message(
            rec.MessageRecord(message_id="x1", ts=1, content="hi", group_id="1")
        )
        duplicate_inserted = await again.flush()
        await recorder.shutdown()
        return inserted, duplicate_inserted

    inserted, duplicate_inserted = run(scenario())
    assert inserted == 2
    assert duplicate_inserted == 0


def test_recorder_seen_cache_evicts(tmp_path) -> None:
    store = UsageStore(tmp_path / "s.sqlite3")
    recorder = rec.MessageRecorder(store, flush_interval=1)
    assert recorder.seen("k1") is False
    assert recorder.seen("k1") is True


def test_recorder_enqueue_call_swallows_errors(tmp_path) -> None:
    store = UsageStore(tmp_path / "s.sqlite3")
    recorder = rec.MessageRecorder(store, flush_interval=1)
    recorder.enqueue_call(rec.CallRecord(message_id="m", ts=1, group_id="1", platform_id="p"))
    assert store.overview(start=0, end=10**12)["call_events"] == 1


def test_build_message_record_detects_alias_and_keywords() -> None:
    event = FakeEvent(text="bot 又报错了", group_name="测试群")
    record = rec.build_message_record(
        event=event,
        content=event.message_str,
        content_type="text",
        aliases=["bot"],
    )
    assert record.called_bot is True
    assert record.bot_aliases == ["bot"]
    assert any(word == "报错" for word, _category in record.keywords)
    assert record.group_name == "测试群"


# ----------------------------------------------------------------------
# Markdown 解析
# ----------------------------------------------------------------------
def test_parse_markdown_sections() -> None:
    text = """先说一句总览。

## 总体结论
- **调用率** 偏低
- 群 111 最活跃

## 优化建议
1. 修改唤醒词
2. 增加超时提示
"""
    sections = ls.parse_markdown_sections(text)
    assert sections[0]["heading"] == ""
    assert sections[0]["paras"] == ["先说一句总览。"]
    assert sections[1]["heading"] == "总体结论"
    assert sections[1]["bullets"] == ["调用率 偏低", "群 111 最活跃"]
    assert sections[2]["bullets"] == ["修改唤醒词", "增加超时提示"]


def test_parse_markdown_ignores_code_fence_content() -> None:
    text = "## 结论\n```\n# 不是标题\n- 不是要点\n```\n真实结论"
    sections = ls.parse_markdown_sections(text)
    assert sections[0]["heading"] == "结论"
    assert sections[0]["paras"] == ["真实结论"]


def test_strip_inline_markdown() -> None:
    assert ls.strip_inline_markdown("**加粗**和`代码`") == "加粗和代码"


def test_build_prompts_include_key_parts() -> None:
    report = ls.build_report_prompt(
        stats_overview="- 总量 10",
        group_table="111 | 一群",
        extra_tables="小时分布",
        focus=["bug"],
    )
    assert "【总体数据】" in report
    assert "主人额外希望关注的点" in report
    digest = ls.build_digest_prompt(
        label="最近3天",
        group_label="全部群聊",
        focus=["bug"],
        evidence=["【命中「bug」的原文节选】"],
        transcript="[08-18 10:00] 小明: bot 挂了",
        stats_overview="- 调用 3 次",
        truncated=True,
    )
    assert "群聊原文剧本" in digest
    assert "关键词命中摘录" in digest
    assert "被截断" in digest


# ----------------------------------------------------------------------
# LlmSummarizer
# ----------------------------------------------------------------------
class FakeResponse:
    def __init__(self, text: str, model: str = "fake-model") -> None:
        self.completion_text = text
        self.model = model
        self.usage = {"total_tokens": 42}


class FakeContext:
    def __init__(self, responses, provider_id: str = "prov-1") -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.provider_id = provider_id

    async def get_current_chat_provider_id(self, umo: str = "") -> str:  # noqa: ARG002
        return self.provider_id

    async def llm_generate(self, **kwargs):
        self.calls.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_summarizer_success() -> None:
    context = FakeContext([FakeResponse("## 结论\n一切正常")])
    summarizer = ls.LlmSummarizer(timeout=5, max_retries=0)

    async def scenario():
        return await summarizer.summarize(
            context, system_prompt="sys", prompt="hi", umo="umo", task="report"
        )

    result = run(scenario())
    assert result.ok is True
    assert "一切正常" in result.text
    assert result.provider_id == "prov-1"
    assert result.usage["total_tokens"] == 42
    assert context.calls[0]["system_prompt"] == "sys"
    assert context.calls[0]["chat_provider_id"] == "prov-1"


def test_summarizer_retries_then_succeeds() -> None:
    context = FakeContext([RuntimeError("boom"), FakeResponse("ok")])
    summarizer = ls.LlmSummarizer(timeout=5, max_retries=1)
    result = run(summarizer.summarize(context, system_prompt="s", prompt="p", task="digest"))
    assert result.ok is True
    assert result.attempts == 2
    assert len(context.calls) == 2


def test_summarizer_failure_returns_error() -> None:
    context = FakeContext([RuntimeError("boom")])
    summarizer = ls.LlmSummarizer(timeout=5, max_retries=0)
    result = run(summarizer.summarize(context, system_prompt="s", prompt="p"))
    assert result.ok is False
    assert "RuntimeError" in result.error
    assert result.fallback_reason()


def test_summarizer_without_generate() -> None:
    class Empty:
        pass

    summarizer = ls.LlmSummarizer(timeout=5)
    result = run(summarizer.summarize(Empty(), system_prompt="s", prompt="p"))
    assert result.ok is False
    assert "llm_generate" in result.error


def test_summarizer_without_provider() -> None:
    context = FakeContext([FakeResponse("x")], provider_id="")
    summarizer = ls.LlmSummarizer(timeout=5)
    result = run(summarizer.summarize(context, system_prompt="s", prompt="p"))
    assert result.ok is False
    assert "模型" in result.error


def test_summarizer_empty_response_counts_as_failure() -> None:
    context = FakeContext([FakeResponse("   ")])
    summarizer = ls.LlmSummarizer(timeout=5, max_retries=0)
    result = run(summarizer.summarize(context, system_prompt="s", prompt="p"))
    assert result.ok is False
    assert "空内容" in result.error


def test_plugin_recorder_drain_roundtrip(tmp_path) -> None:
    plugin = make_plugin(tmp_path)
    event = FakeEvent(text="bot 在吗", group_name="测试群")
    run(plugin._record_event(event))
    drain(plugin)
    rows = plugin.store.fetch_messages(start=0, end=10**12)
    assert len(rows) == 1
    assert rows[0]["called_bot"] == 1
    plugin._test_cleanup()


def test_llm_sections_rendering() -> None:
    sections = ls.parse_markdown_sections("## A\n- x\n\n正文")
    assert sections
    assert ls.REPORT_SYSTEM_PROMPT
    assert ls.DIGEST_SYSTEM_PROMPT
