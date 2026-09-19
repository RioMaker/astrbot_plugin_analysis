"""指令解析：把 /analysis 后面的自然语言参数解析成结构化的查询条件。

支持两种写法，可混用：
- 位置式：``/analysis report 近7天 123456789 pdf``
- 键值式：``/analysis report range=近7天 group=全部 format=pdf focus=bug,报错 top=10``
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo

DEFAULT_FORMAT = "word"
SUPPORTED_FORMATS = ("word", "pdf", "md", "txt")

_FORMAT_KEYWORDS: dict[str, str] = {
    "word": "word",
    "docx": "word",
    "doc": "word",
    "文档": "word",
    "pdf": "pdf",
    "md": "md",
    "markdown": "md",
    "txt": "txt",
    "text": "txt",
    "纯文本": "txt",
}

_ALL_GROUP_WORDS = frozenset({"全部", "所有", "全群", "all", "*", "全部群", "全部群聊"})
_CURRENT_GROUP_WORDS = frozenset({"当前", "本群", "这里", "this", "当前群"})

_RANGE_KEYWORDS = frozenset(
    {
        "今天",
        "今日",
        "today",
        "昨天",
        "昨日",
        "yesterday",
        "前天",
        "本周",
        "这周",
        "周",
        "week",
        "上周",
        "上星期",
        "本月",
        "这个月",
        "month",
        "上月",
        "上个月",
        "近7天",
        "最近7天",
        "近七天",
        "7天",
        "最近三天",
        "近3天",
        "最近30天",
        "近30天",
        "全部时间",
        "所有时间",
        "全部",
        "全部历史",
    }
)

_RELATIVE_RANGE = re.compile(r"^(?:最近|近|last|past)\s*(\d{1,4})\s*(天|日|小时|钟头|周|个?月|d|h)$", re.I)
_DATE_TOKEN = re.compile(r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?$")
_TILDE_SPLIT = re.compile(r"\s*(?:~|～|到|至|--|—)\s*")
_GROUP_ID = re.compile(r"^\d{5,12}$")

_MAX_RANGE_DAYS = 366


class SpecError(ValueError):
    """参数无法解析时抛出，携带给用户看的中文说明。"""


@dataclass
class QuerySpec:
    """一次报告/复盘请求的完整条件。"""

    kind: str = "report"
    label: str = ""
    start: datetime = field(default_factory=datetime.now)
    end: datetime = field(default_factory=datetime.now)
    group_ids: list[str] = field(default_factory=list)
    group_label: str = "全部群聊"
    fmt: str = DEFAULT_FORMAT
    focus: list[str] = field(default_factory=list)
    top: int = 0
    notify: bool = True
    warnings: list[str] = field(default_factory=list)

    @property
    def day_span(self) -> int:
        """覆盖的天数（不足一天按一天算）。"""
        seconds = max(0.0, (self.end - self.start).total_seconds())
        return max(1, round(seconds / 86400) or 1)

    def describe(self) -> str:
        """给用户看的一行条件摘要。"""
        return (
            f"时间范围：{self.label}\n"
            f"统计范围：{self.group_label}\n"
            f"报告格式：{self.fmt}"
            + (f"\n关注点：{'、'.join(self.focus)}" if self.focus else "")
            + (f"\n明细条数：Top {self.top}" if self.top else "")
        )


@dataclass
class ParseResult:
    """解析结果：spec 与 error 只会有一个非空。"""

    spec: QuerySpec | None = None
    error: str = ""


def resolve_tzinfo(name: str) -> tzinfo:
    """把配置里的时区名解析成 tzinfo，失败回退 UTC+8。"""
    cleaned = (name or "").strip()
    if cleaned:
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(cleaned)
        except Exception:  # noqa: BLE001 - 时区数据缺失时静默回退
            pass
    return timezone(timedelta(hours=8))


def local_today(tz: tzinfo, now: datetime | None = None) -> date:
    """取指定时区下的今天。"""
    moment = now.astimezone(tz) if now is not None else datetime.now(tz)
    return moment.date()


def parse_day(value: str) -> date | None:
    """解析 2026-08-18 / 2026/8/18 / 2026年8月18日。"""
    matched = _DATE_TOKEN.match(value.strip())
    if not matched:
        return None
    year, month, day = (int(item) for item in matched.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_range(
    token: str,
    tz: tzinfo,
    *,
    now: datetime | None = None,
    default_label: str = "最近7天",
) -> tuple[datetime, datetime, str, list[str]]:
    """解析时间范围 token，返回 (start, end, 人类可读标签, 警告列表)。"""
    warnings: list[str] = []
    token = (token or "").strip()
    reference = (now or datetime.now(tz)).astimezone(tz)
    today = reference.date()

    if not token:
        token = default_label

    parts = [item for item in _TILDE_SPLIT.split(token) if item.strip()]
    if len(parts) == 2:
        first, second = parse_day(parts[0]), parse_day(parts[1])
        if first and second:
            if first > second:
                first, second = second, first
                warnings.append("起止日期写反了，已自动交换")
            if (second - first).days + 1 > _MAX_RANGE_DAYS:
                second = first + timedelta(days=_MAX_RANGE_DAYS - 1)
                warnings.append(f"区间过长，已截断为 {_MAX_RANGE_DAYS} 天")
            start = datetime.combine(first, time.min, tzinfo=tz)
            end = datetime.combine(second + timedelta(days=1), time.min, tzinfo=tz)
            return start, end, _range_label(start, end, tz), warnings

    single = parse_day(token)
    if single:
        start = datetime.combine(single, time.min, tzinfo=tz)
        end = start + timedelta(days=1)
        return start, end, _range_label(start, end, tz), warnings

    lowered = token.lower()
    if lowered in {"今天", "今日", "today"}:
        start = datetime.combine(today, time.min, tzinfo=tz)
        return start, start + timedelta(days=1), "今天", warnings
    if lowered in {"昨天", "昨日", "yesterday"}:
        start = datetime.combine(today - timedelta(days=1), time.min, tzinfo=tz)
        return start, start + timedelta(days=1), "昨天", warnings
    if lowered == "前天":
        start = datetime.combine(today - timedelta(days=2), time.min, tzinfo=tz)
        return start, start + timedelta(days=1), "前天", warnings
    if lowered in {"本周", "这周", "周", "week"}:
        start_day = today - timedelta(days=today.weekday())
        start = datetime.combine(start_day, time.min, tzinfo=tz)
        return start, start + timedelta(days=7), "本周（周一起）", warnings
    if lowered in {"上周", "上星期"}:
        start_day = today - timedelta(days=today.weekday() + 7)
        start = datetime.combine(start_day, time.min, tzinfo=tz)
        return start, start + timedelta(days=7), "上周（周一起）", warnings
    if lowered in {"本月", "这个月", "month"}:
        start = datetime.combine(today.replace(day=1), time.min, tzinfo=tz)
        return start, _add_month(start), "本月", warnings
    if lowered in {"上月", "上个月"}:
        first_this_month = today.replace(day=1)
        start = _add_month(datetime.combine(first_this_month, time.min, tzinfo=tz), -1)
        return start, _add_month(start), "上月", warnings
    if lowered in {"全部时间", "所有时间", "全部", "全部历史"}:
        start = datetime(2000, 1, 1, tzinfo=tz)
        end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=tz)
        return start, end, "全部已有数据", warnings

    matched = _RELATIVE_RANGE.match(token.replace(" ", ""))
    if matched:
        amount = int(matched.group(1))
        unit = matched.group(2).lower()
        amount = max(1, min(amount, 3650))
        if unit in {"小时", "钟头", "h"}:
            start = reference - timedelta(hours=amount)
            return start, reference, f"最近{amount}小时", warnings
        if unit in {"周"}:
            days = amount * 7
        elif unit in {"月", "个月"}:
            days = amount * 30
        else:
            days = amount
        if days > _MAX_RANGE_DAYS:
            warnings.append(f"区间过长，已截断为 {_MAX_RANGE_DAYS} 天")
            days = _MAX_RANGE_DAYS
        start = datetime.combine(today - timedelta(days=days - 1), time.min, tzinfo=tz)
        end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=tz)
        return start, end, _range_label(start, end, tz), warnings

    fallback_days = _range_days_from_label(default_label)
    start = datetime.combine(today - timedelta(days=fallback_days - 1), time.min, tzinfo=tz)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=tz)
    warnings.append(f"没看懂时间「{token}」，已按默认区间「{default_label}」处理")
    return start, end, _range_label(start, end, tz), warnings


def _range_days_from_label(label: str) -> int:
    matched = _RELATIVE_RANGE.match(str(label).replace(" ", ""))
    if matched:
        amount = int(matched.group(1))
        unit = matched.group(2).lower()
        if unit in {"周"}:
            return amount * 7
        if unit in {"月", "个月"}:
            return amount * 30
        return amount
    return 7


def _range_label(start: datetime, end: datetime, tz: tzinfo) -> str:
    last_day = (end - timedelta(microseconds=1)).astimezone(tz).date()
    first_day = start.astimezone(tz).date()
    if first_day.year == 2000:
        return "全部已有数据"
    if first_day == last_day:
        return first_day.strftime("%Y-%m-%d")
    if first_day.year == last_day.year:
        return f"{first_day.strftime('%Y-%m-%d')} ~ {last_day.strftime('%m-%d')}"
    return f"{first_day.strftime('%Y-%m-%d')} ~ {last_day.strftime('%Y-%m-%d')}"


def _add_month(moment: datetime, delta: int = 1) -> datetime:
    """按月偏移，自动处理月末。"""
    month_index = moment.month - 1 + delta
    year = moment.year + month_index // 12
    month = month_index % 12 + 1
    day = min(moment.day, _days_in_month(year, month))
    return moment.replace(year=year, month=month, day=day)


def _days_in_month(year: int, month: int) -> int:
    if month == 12:
        return 31
    return (date(year, month + 1, 1) - date(year, month, 1)).days


def split_tokens(raw: str) -> list[str]:
    """把原始参数串切成 token，支持中英文逗号与空格。"""
    text = (raw or "").replace("，", ",").strip()
    if not text:
        return []
    return [item for item in re.split(r"[\s,]+", text) if item]


def parse_spec(
    kind: str,
    *,
    args: list[str] | None = None,
    raw: str = "",
    tz: tzinfo | None = None,
    current_group_id: str = "",
    default_format: str = DEFAULT_FORMAT,
    default_range: str = "最近7天",
    top_limit: int = 0,
    now: datetime | None = None,
) -> ParseResult:
    """解析 report / digest 的参数。"""
    tz = tz or resolve_tzinfo("Asia/Shanghai")
    tokens: list[str] = []
    for item in args or []:
        tokens.extend(split_tokens(str(item)))
    tokens.extend(split_tokens(raw))

    focus: list[str] = []
    fmt = ""
    range_token = ""
    group_token = ""
    top = top_limit
    notify = True

    leftovers: list[str] = []
    for token in tokens:
        if not token:
            continue
        if "=" in token:
            key, _, value = token.partition("=")
            key = key.strip().lower()
            value = value.strip()
            if key in {"range", "time", "时间", "区间", "范围"} and not range_token:
                range_token = value or default_range
                continue
            if key in {"group", "groups", "群", "群号", "群聊"} and not group_token:
                group_token = value
                continue
            if key in {"format", "fmt", "格式", "类型"} and not fmt:
                fmt = value.lower()
                continue
            if key in {"focus", "关注", "关注点", "重点"}:
                focus.extend(split_tokens(value))
                continue
            if key in {"top", "limit", "条数"}:
                top = _safe_int(value, top)
                continue
            if key in {"notify", "提示"}:
                notify = value.lower() not in {"0", "false", "off", "否", "不要"}
                continue
            leftovers.append(value or token)
            continue
        if not range_token and _looks_like_range(token):
            range_token = token
            continue
        # 逗号会让 "group=123,456" 被切成两个 token，先把裸群号并回群参数
        if _GROUP_ID.match(token) and group_token and re.fullmatch(r"[\d,，]+", token):
            group_token = f"{group_token},{token}"
            continue
        if _GROUP_ID.match(token) or token.lower() in _ALL_GROUP_WORDS | _CURRENT_GROUP_WORDS:
            if not group_token:
                group_token = token
                continue
            leftovers.append(token)
            continue
        if not fmt and token.lower() in _FORMAT_KEYWORDS:
            fmt = token.lower()
            continue
        leftovers.append(token)

    fmt = _FORMAT_KEYWORDS.get(fmt.lower(), "") if fmt else ""
    if not fmt:
        fmt = default_format if default_format in SUPPORTED_FORMATS else DEFAULT_FORMAT

    if leftovers:
        focus.extend(leftovers)

    start, end, label, warnings = parse_range(
        range_token,
        tz,
        now=now,
        default_label=default_range,
    )
    group_ids, group_label, group_warnings = resolve_groups(
        group_token or "全部", current_group_id=current_group_id
    )
    warnings.extend(group_warnings)

    if start >= end:
        return ParseResult(error="时间区间无效，结束时间早于开始时间。")

    cleaned_focus = _dedupe([item for item in focus if item.strip()])
    return ParseResult(
        spec=QuerySpec(
            kind=kind,
            label=label,
            start=start,
            end=end,
            group_ids=group_ids,
            group_label=group_label,
            fmt=fmt,
            focus=cleaned_focus,
            top=max(0, top),
            notify=notify,
            warnings=warnings,
        )
    )


def resolve_groups(
    token: str,
    *,
    current_group_id: str = "",
) -> tuple[list[str], str, list[str]]:
    """把群参数解析成群号列表与展示文案。"""
    warnings: list[str] = []
    raw = (token or "").strip()
    if not raw or raw.lower() in _ALL_GROUP_WORDS:
        return [], "全部群聊", warnings
    if raw.lower() in _CURRENT_GROUP_WORDS:
        if current_group_id:
            return [current_group_id], f"当前群 {current_group_id}", warnings
        warnings.append("当前会话不是群聊，已改为统计全部群聊")
        return [], "全部群聊", warnings
    # 群号可能写成 "123,456" / "123、456" 形式，先拆再判断
    items = _dedupe([item for item in re.split(r"[,，/、|]+", raw) if item.strip()])
    ids = [item for item in items if _GROUP_ID.match(item)]
    others = [item for item in items if not _GROUP_ID.match(item)]
    if not ids:
        warnings.append(f"没识别出群号「{raw}」，已改为统计全部群聊")
        return [], "全部群聊", warnings
    if others:
        warnings.append(f"这些参数不是群号，已忽略：{'、'.join(others)}")
    label = "群 " + "、".join(ids) if len(ids) <= 3 else f"{len(ids)} 个群"
    return ids, label, warnings


def _looks_like_range(token: str) -> bool:
    lowered = token.lower()
    if lowered in _RANGE_KEYWORDS:
        return True
    if _RELATIVE_RANGE.match(token.replace(" ", "")):
        return True
    if parse_day(token):
        return True
    parts = [item for item in _TILDE_SPLIT.split(token) if item.strip()]
    return len(parts) == 2 and all(parse_day(item) for item in parts)


def _safe_int(value: str, default: int) -> int:
    try:
        return max(0, min(int(str(value).strip()), 200))
    except (TypeError, ValueError):
        return default


def _dedupe(items: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = item.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


HELP_TEXT = """📊 调用汇总分析 · 使用说明

【一、调用汇总报告】统计用量并让 LLM 写报告
  /analysis report [时间范围] [群范围] [格式] [focus=关注点]
  例：/analysis report 近7天
  例：/analysis report 2026-08-01~2026-08-18 123456789 pdf

【二、群聊内容复盘】精读原文，按关注点找问题
  /analysis digest [时间范围] [群范围] [关注点] [格式]
  例：/analysis digest 最近3天 bug,报错,群友吐槽
  例：/analysis digest 本周 group=全部 focus=语音转文字失败 format=pdf

【三、其他】
  /analysis groups            列出已记录的群与消息量
  /analysis status            查看记录状态与占用
  /analysis export ...        只导出原始数据，不过 LLM
  /analysis record on|off     临时暂停/恢复本群记录
  /analysis help              本说明

────────────────────
时间范围：今天 / 昨天 / 前天 / 本周 / 上周 / 本月 / 上月 /
          最近N天 / 最近N小时 / 2026-08-18 / 2026-08-01~2026-08-18 / 全部
群范围　：留空=全部群聊；也可写 群号（多个用逗号）、当前、全部
格式　　：word（默认）/ pdf / md / txt
关注点　：写任意关键词，例如 bug、报错、群友吐槽、语音失败
其他　　：focus=关注点、top=明细条数、notify=0 关闭“正在生成”提示

备注：本插件只统计「本 bot」的调用；报告默认发到当前会话，可用配置改为私聊管理员。"""


def render_help() -> str:
    """返回帮助文本。"""
    return HELP_TEXT
