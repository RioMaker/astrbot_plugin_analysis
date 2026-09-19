"""统计聚合层：把 SQLite 里的原始数据算成报告所需的指标、表格与提示素材。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone, tzinfo
from typing import Any

from .usage_store import ROLE_BOT, ROLE_USER, UsageStore

CATEGORY_LABELS: dict[str, str] = {
    "bug": "报错 / Bug",
    "error_code": "错误码 / 超时",
    "feedback": "体验反馈 / 疑问",
    "praise": "正向反馈",
}

CONTENT_TYPE_LABELS: dict[str, str] = {
    "text": "纯文本",
    "image": "图片",
    "voice": "语音",
    "file": "文件",
    "video": "视频",
    "share": "分享 / 卡片",
    "at": "艾特",
    "face": "表情",
    "reply": "引用回复",
    "mixed": "混合内容",
    "unknown": "其他",
}


@dataclass
class UsageStats:
    """一次汇总的全部统计结果。"""

    label: str
    group_label: str
    start: datetime
    end: datetime
    overview: dict[str, Any] = field(default_factory=dict)
    groups: list[dict[str, Any]] = field(default_factory=list)
    users: list[dict[str, Any]] = field(default_factory=list)
    daily: list[dict[str, Any]] = field(default_factory=list)
    hourly: list[dict[str, Any]] = field(default_factory=list)
    keywords: dict[str, Any] = field(default_factory=dict)
    content_types: list[dict[str, Any]] = field(default_factory=list)
    aliases: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    empty: bool = False

    @property
    def totals(self) -> dict[str, Any]:
        return self.overview

    @property
    def call_rate(self) -> float:
        total = int(self.overview.get("total") or 0)
        called = int(self.overview.get("called_total") or 0)
        return round(called / total, 4) if total else 0.0

    @property
    def window_days(self) -> int:
        return max(1, (self.end - self.start).days)

    @property
    def per_active_day(self) -> float:
        called = int(self.overview.get("called_total") or 0)
        return round(called / self.window_days, 2)

    def peak_hour(self) -> int | None:
        if not self.hourly:
            return None
        return max(self.hourly, key=lambda item: int(item.get("message_count") or 0)).get("hour")

    def busiest_day(self) -> dict[str, Any] | None:
        if not self.daily:
            return None
        return max(self.daily, key=lambda item: int(item.get("message_count") or 0))

    def quiet_days(self) -> list[str]:
        """整段区间内没有任何消息的自然日（只统计完整覆盖的自然日）。"""
        if not self.daily or self.window_days > 120:
            return []
        actives = {str(item.get("day")) for item in self.daily}
        result: list[str] = []
        last = (self.end - timedelta(seconds=1)).date()
        # 只统计完整落在区间内的自然日，避免把区间边界那天误判为空闲
        first_day = self.start.date()
        if self.start.time() != time.min:
            first_day += timedelta(days=1)
        cursor = first_day
        while cursor <= last:
            text = cursor.strftime("%Y-%m-%d")
            if text not in actives:
                result.append(text)
            cursor += timedelta(days=1)
        return result

    def active_days(self) -> int:
        if self.daily:
            return sum(1 for item in self.daily if int(item.get("message_count") or 0) > 0)
        return 1 if int(self.overview.get("total") or 0) > 0 else 0


def tz_sql_offset(tz: tzinfo, moment: datetime | None = None) -> str:
    """把 tzinfo 转成 SQLite 能用的 '+8 hours' / '-5 hours' 形式。"""
    reference = (moment or datetime.now(tz)).astimezone(tz)
    offset = reference.utcoffset() or timedelta(0)
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    total_minutes = abs(total_minutes)
    hours, minutes = divmod(total_minutes, 60)
    if minutes:
        return f"{sign}{hours} hours {sign}{minutes} minutes"
    return f"{sign}{hours} hours"


def collect_stats(
    store: UsageStore,
    *,
    start: datetime,
    end: datetime,
    group_ids: list[str] | None = None,
    label: str = "",
    group_label: str = "全部群聊",
    tz: tzinfo | None = None,
    top: int = 10,
) -> UsageStats:
    """跑完全部聚合查询，返回报告需要的统计对象。"""
    tz = tz or timezone(timedelta(hours=8))
    start_ts = int(start.timestamp())
    end_ts = int(end.timestamp())
    offset = tz_sql_offset(tz, start)

    scope = {"start": start_ts, "end": end_ts, "group_ids": group_ids}
    overview = store.overview(**scope)
    stats = UsageStats(
        label=label,
        group_label=group_label,
        start=start,
        end=end,
        overview=overview,
        groups=store.group_stats(**scope, limit=max(30, top)),
        users=store.user_stats(**scope, limit=max(5, min(top, 30))),
        daily=store.daily_distribution(**scope, tz_offset=offset),
        hourly=store.hourly_distribution(**scope, tz_offset=offset),
        keywords=store.keyword_stats(**scope, limit=max(20, top * 4)),
        content_types=store.content_type_stats(**scope),
        aliases=store.alias_stats(**scope, limit=20),
        errors=store.error_samples(**scope, limit=max(10, top * 3)),
    )
    stats.empty = int(overview.get("total") or 0) <= 0
    stats.notes = _build_notes(stats)
    return stats


def _build_notes(stats: UsageStats) -> list[str]:
    """生成自动提示：值得人工关注的异常。"""
    notes: list[str] = []
    overview = stats.overview
    total = int(overview.get("total") or 0)
    called = int(overview.get("called_total") or 0)
    failed = int(overview.get("failed_calls") or 0)

    if total and stats.call_rate < 0.02 and called > 0:
        notes.append("调用率很低：绝大多数消息并未触发 bot，若预期更高请检查唤醒词与触发规则。")
    if failed:
        notes.append(f"存在 {failed} 次调用失败记录，建议优先排查错误日志。")
    avg_ms = int(overview.get("avg_call_ms") or 0)
    if avg_ms >= 15000:
        notes.append(f"平均响应耗时约 {avg_ms / 1000:.1f} 秒，偏慢，群友体感可能变差。")
    quiet = stats.quiet_days()
    if quiet:
        shown = "、".join(quiet[:5])
        suffix = " 等" if len(quiet) > 5 else ""
        notes.append(f"有 {len(quiet)} 天完全没有消息（{shown}{suffix}），可能是机器人掉线或群不活跃。")
    categories = {
        str(item.get("category")): int(item.get("hits") or 0)
        for item in stats.keywords.get("categories", [])
    }
    if categories.get("bug", 0) or categories.get("error_code", 0):
        notes.append(
            f"问题类关键词命中 {categories.get('bug', 0) + categories.get('error_code', 0)} 次，"
            "建议结合 /analysis digest 做逐条复盘。"
        )
    silent_groups = [
        item
        for item in stats.groups
        if int(item.get("message_count") or 0) >= 20 and int(item.get("call_count") or 0) == 0
    ]
    if silent_groups:
        names = "、".join(_group_display(item) for item in silent_groups[:5])
        notes.append(f"这些群有人说话但从未调用过 bot：{names}，可考虑加唤醒引导。")
    if stats.active_days() and stats.window_days > 3:
        ratio = stats.active_days() / stats.window_days
        if ratio < 0.5:
            notes.append("活跃天数占比不足一半，使用并不稳定。")
    return notes


def _group_display(item: dict[str, Any]) -> str:
    name = str(item.get("group_name") or "").strip()
    group_id = str(item.get("group_id") or "").strip()
    return f"{name}({group_id})" if name else group_id


def format_hour(hour: Any) -> str:
    """把小时数格式化成 09:00 形式。"""
    try:
        value = int(hour)
    except (TypeError, ValueError):
        return "-"
    return f"{value:02d}:00"


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _table_rows_groups(stats: UsageStats, limit: int) -> list[list[str]]:
    rows: list[list[str]] = []
    for item in stats.groups[:limit]:
        rows.append(
            [
                _group_display(item),
                str(_as_int(item.get("message_count"))),
                str(_as_int(item.get("call_count"))),
                f"{float(item.get('call_ratio') or 0) * 100:.1f}%",
                str(_as_int(item.get("user_count"))),
                _ts_text(item.get("last_ts"), stats.start.tzinfo),
            ]
        )
    return rows


def _ts_text(value: Any, tz: tzinfo | None, *, compact: bool = False) -> str:
    """时间戳转本地时间文本；compact=True 时只显示时分。"""
    try:
        moment = datetime.fromtimestamp(int(value), tz or timezone.utc)
    except (TypeError, ValueError, OSError):
        return "-"
    return moment.strftime("%H:%M") if compact else moment.strftime("%m-%d %H:%M")


def build_report_sections(stats: UsageStats, *, top: int = 10) -> list[dict[str, Any]]:
    """把统计结果拼成结构化报告章节（不含 LLM 文字）。"""
    overview = stats.overview
    sections: list[dict[str, Any]] = []

    if stats.empty:
        sections.append(
            {
                "kind": "text",
                "heading": "没有数据",
                "lines": [
                    "所选时间范围与群聊范围内没有任何记录。",
                    "请先用 /analysis groups 确认已有数据的群与时间，"
                    "或检查记录开关（/analysis status）。",
                ],
            }
        )
        return sections

    lines = [
        f"统计区间：{stats.start.strftime('%Y-%m-%d %H:%M')} ~ "
        f"{stats.end.strftime('%Y-%m-%d %H:%M')}（共 {stats.window_days} 天）",
        f"统计范围：{stats.group_label}",
        f"群消息总量：{_as_int(overview.get('total'))} 条"
        f"（其中 bot 自身回复 {_as_int(overview.get('bot_total'))} 条）",
        f"bot 被调用：{_as_int(overview.get('called_total'))} 次，调用率 {stats.call_rate * 100:.1f}%",
        f"调用事件记录：{_as_int(overview.get('call_events'))} 次"
        f"（失败 {_as_int(overview.get('failed_calls'))} 次）",
        f"覆盖群聊：{_as_int(overview.get('group_count'))} 个；"
        f"发言人数：{_as_int(overview.get('user_count'))} 人；"
        f"发起调用人数：{_as_int(overview.get('caller_count'))} 人",
        f"日均调用：{stats.per_active_day} 次/天；活跃天数：{stats.active_days()} 天",
    ]
    peak_hour = stats.peak_hour()
    if peak_hour is not None:
        lines.append(f"活跃高峰时段：{format_hour(peak_hour)}")
    busiest = stats.busiest_day()
    if busiest:
        lines.append(
            f"最活跃一天：{busiest.get('day')}（{_as_int(busiest.get('message_count'))} 条消息 / "
            f"{_as_int(busiest.get('call_count'))} 次调用）"
        )
    sections.append({"kind": "text", "heading": "一、总体概况", "lines": lines})

    sections.append(
        {
            "kind": "table",
            "heading": "二、群聊调用明细",
            "headers": ["群聊", "消息数", "调用次数", "调用率", "发言人数", "最后活跃"],
            "rows": _table_rows_groups(stats, max(5, top)),
        }
    )

    if stats.daily:
        rows = [
            [
                str(item.get("day")),
                str(_as_int(item.get("message_count"))),
                str(_as_int(item.get("call_count"))),
                str(_as_int(item.get("group_count"))),
            ]
            for item in stats.daily[: max(30, stats.window_days)]
        ]
        sections.append(
            {
                "kind": "table",
                "heading": "三、每日趋势",
                "headers": ["日期", "消息数", "调用次数", "活跃群数"],
                "rows": rows,
            }
        )

    if stats.hourly:
        peak = max(stats.hourly, key=lambda item: _as_int(item.get("message_count")))
        lines = [
            "按小时分布（本地时区）："
            + "；".join(
                f"{format_hour(item.get('hour'))} {_as_int(item.get('message_count'))}条/"
                f"{_as_int(item.get('call_count'))}次"
                for item in stats.hourly
            ),
            f"最热时段：{format_hour(peak.get('hour'))}",
        ]
        sections.append({"kind": "text", "heading": "四、时段分布", "lines": lines})

    if stats.content_types:
        sections.append(
            {
                "kind": "table",
                "heading": "五、消息类型分布",
                "headers": ["类型", "消息数", "其中触发调用"],
                "rows": [
                    [
                        CONTENT_TYPE_LABELS.get(
                            str(item.get("content_type")),
                            str(item.get("content_type")),
                        ),
                        str(_as_int(item.get("message_count"))),
                        str(_as_int(item.get("call_count"))),
                    ]
                    for item in stats.content_types
                ],
            }
        )

    if stats.aliases:
        sections.append(
            {
                "kind": "text",
                "heading": "六、点名方式",
                "lines": [
                    "群友触发 bot 时使用的称呼："
                    + "；".join(
                        f"{item.get('alias')} {_as_int(item.get('hits'))} 次"
                        for item in stats.aliases
                    )
                ],
            }
        )

    categories = stats.keywords.get("categories", [])
    keywords = stats.keywords.get("keywords", [])
    if categories or keywords:
        lines = [
            "分类命中："
            + "；".join(
                f"{CATEGORY_LABELS.get(str(item.get('category')), str(item.get('category')))} "
                f"{_as_int(item.get('hits'))} 次 / {_as_int(item.get('messages'))} 条消息"
                for item in categories
            )
        ]
        if keywords:
            lines.append(
                "高频关键词："
                + "；".join(
                    f"{item.get('keyword')}({_as_int(item.get('hits'))})"
                    for item in keywords[:20]
                )
            )
        sections.append({"kind": "text", "heading": "七、关键词命中", "lines": lines})

    if stats.errors:
        rows = [
            [
                _ts_text(item.get("ts"), stats.start.tzinfo),
                str(item.get("group_id") or "-"),
                str(item.get("sender_name") or "-"),
                _oneline(str(item.get("content") or ""), 90),
            ]
            for item in stats.errors[: max(10, top * 2)]
        ]
        sections.append(
            {
                "kind": "table",
                "heading": "八、疑似报错样本",
                "headers": ["时间", "群号", "发送者", "内容"],
                "rows": rows,
            }
        )

    if stats.notes:
        sections.append({"kind": "bullets", "heading": "九、自动提示", "lines": stats.notes})

    return sections


def _oneline(text: str, limit: int) -> str:
    cleaned = " ".join(str(text).split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 1)] + "…"


def build_digest_material(
    store: UsageStore,
    *,
    start: datetime,
    end: datetime,
    group_ids: list[str] | None = None,
    label: str = "",
    group_label: str = "全部群聊",
    char_budget: int = 12000,
    focus: list[str] | None = None,
    errors_only: bool = False,
    tz: tzinfo | None = None,
) -> dict[str, Any]:
    """准备复盘素材：分组原文 + 关注点命中的证据。"""
    local_tz = tz or start.tzinfo or timezone(timedelta(hours=8))
    start_ts = int(start.timestamp())
    end_ts = int(end.timestamp())
    scope = {"start": start_ts, "end": end_ts, "group_ids": group_ids}

    messages = store.fetch_recent_messages(
        **scope,
        char_budget=char_budget,
        only_calls=errors_only,
        around_calls=3,
    )
    transcript = format_transcript(messages, char_budget, tz=local_tz)

    evidence: list[str] = []
    focus_hits: dict[str, list[str]] = {}
    for word in focus or []:
        hits = [
            item
            for item in messages
            if word.lower() in str(item.get("content") or "").lower()
        ]
        focus_hits[word] = [
            f"{_ts_text(item.get('ts'), local_tz)} {item.get('sender_name') or '群友'}: "
            f"{_oneline(str(item.get('content') or ''), 120)}"
            for item in hits[:12]
        ]
    for word, items in focus_hits.items():
        if items:
            evidence.append(f"【命中「{word}」的原文节选】\n" + "\n".join(items))

    return {
        "label": label,
        "group_label": group_label,
        "start": start,
        "end": end,
        "message_count": len(messages),
        "transcript": transcript,
        "focus": list(focus or []),
        "evidence": evidence,
        "truncated": len(transcript) >= char_budget,
    }


def format_transcript(
    messages: list[dict[str, Any]],
    char_budget: int,
    *,
    tz: tzinfo | None = None,
) -> str:
    """把消息列表渲染成便于 LLM 阅读的剧本格式，并遵守字符预算。"""
    local_tz = tz or timezone.utc
    lines: list[str] = []
    used = 0
    current_group = ""
    for item in messages:
        group_id = str(item.get("group_id") or "")
        if group_id != current_group:
            current_group = group_id
            name = str(item.get("group_name") or "").strip()
            header = f"\n===== 群 {group_id}{f'（{name}）' if name else ''} ====="
            lines.append(header)
            used += len(header)
        stamp = _ts_text(item.get("ts"), local_tz)
        if item.get("role") == ROLE_BOT:
            speaker = "BOT"
        else:
            speaker = str(item.get("sender_name") or item.get("sender_id") or "群友")
            if item.get("called_bot"):
                speaker += "[点名]"
        content = _oneline(str(item.get("content") or ""), 400)
        line = f"[{stamp}] {speaker}: {content}"
        if used + len(line) > char_budget:
            lines.append("…（素材达到长度上限，后续内容已省略）…")
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines).strip()


def bot_message_summary(messages: list[dict[str, Any]]) -> int:
    """统计素材里 bot 回复的条数。"""
    return sum(1 for item in messages if item.get("role") == ROLE_BOT)


def user_message_summary(messages: list[dict[str, Any]]) -> int:
    """统计素材里用户消息的条数。"""
    return sum(1 for item in messages if item.get("role") == ROLE_USER)
