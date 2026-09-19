"""通用工具：配置读取、文本清洗、时间格式化与敏感信息脱敏。

本模块不依赖 AstrBot，便于单元测试直接导入。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

# 非法 XML 1.0 控制字符（处理报告与入库文本时统一剔除）
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\ufeff]")
_WHITESPACE = re.compile(r"[ \t\u3000]+")
_BLANK_LINES = re.compile(r"\n{3,}")

_SENSITIVE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(sk|pk|ak)-[A-Za-z0-9_\-]{8,}"), "sk-***"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|token|access[_-]?token|secret|passwd|password)"
            r"\b\s*[:=]\s*\S+"
        ),
        r"\1=***",
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{10,}"), "Bearer ***"),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "1**********"),
    # 只在“QQ/群/加”等量词附近屏蔽长数字，避免误伤时间与统计数据
    (re.compile(r"(?i)(qq|群号?|加群)\D{0,4}\d{5,12}"), r"\1：[QQ号已隐藏]"),
)

_DATETIME_FORMAT = "%Y%m%d%H%M%S"


def redact_sensitive(text: str) -> str:
    """对可能泄露隐私或密钥的片段做脱敏，用于发送给 LLM 与写入报告。"""
    if not text:
        return ""
    result = text
    for pattern, replacement in _SENSITIVE_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def sanitize_text(
    text: str,
    *,
    max_chars: int = 0,
    collapse_blank_lines: bool = True,
) -> str:
    """清理文本：去控制字符、统一空白、可选截断。"""
    if not text:
        return ""
    cleaned = str(text).replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CONTROL_CHARS.sub("", cleaned)
    cleaned = _ZERO_WIDTH.sub("", cleaned)
    cleaned = _WHITESPACE.sub(" ", cleaned)
    cleaned = "\n".join(line.strip() for line in cleaned.split("\n"))
    if collapse_blank_lines:
        cleaned = _BLANK_LINES.sub("\n\n", cleaned)
    cleaned = cleaned.strip()
    if max_chars and max_chars > 0 and len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned


def as_bool(value: Any, default: bool = False) -> bool:
    """把配置里的各种写法统一成布尔值。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on", "开启", "是"}:
        return True
    if text in {"0", "false", "no", "n", "off", "关闭", "否", ""}:
        return False
    return default


def as_int(
    value: Any,
    default: int = 0,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """安全转 int，越界时收敛到边界。"""
    try:
        result = int(float(str(value).strip()))
    except (TypeError, ValueError):
        result = default
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def as_float(value: Any, default: float = 0.0, *, minimum: float | None = None) -> float:
    """安全转 float。"""
    try:
        result = float(str(value).strip())
    except (TypeError, ValueError):
        result = default
    if minimum is not None:
        result = max(minimum, result)
    return result


def as_str(value: Any, default: str = "") -> str:
    """安全转字符串，None 走默认值。"""
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def as_str_list(value: Any) -> list[str]:
    """把配置项统一成去空白、去重的字符串列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        raw_items = re.split(r"[,，\n;；]+", value)
    elif isinstance(value, (list, tuple, set)):
        raw_items = [str(item) for item in value]
    else:
        raw_items = [str(value)]
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        text = item.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def get_config(config: Any, *path: str, default: Any = None) -> Any:
    """按路径读取插件配置，兼容 dict 与 AstrBotConfig。"""
    current = config
    for key in path:
        if current is None:
            return default
        if isinstance(current, dict):
            if key not in current:
                return default
            current = current[key]
            continue
        getter = getattr(current, "get", None)
        if callable(getter):
            try:
                value = getter(key, None)
            except TypeError:
                value = None
            if value is None:
                return default
            current = value
            continue
        return default
    return default if current is None else current


def format_day(value: datetime) -> str:
    """格式化为 YYYY-MM-DD。"""
    return value.strftime("%Y-%m-%d")


def format_stamp(value: datetime) -> str:
    """格式化为 YYYYMMDDHHMMSS，用于文件名。"""
    return value.strftime(_DATETIME_FORMAT)


def format_datetime_cn(value: datetime) -> str:
    """格式化为 2026-08-18 21:30。"""
    return value.strftime("%Y-%m-%d %H:%M")


def human_size(num_bytes: int) -> str:
    """把字节数转成易读字符串。"""
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def clip_for_prompt(text: str, limit: int) -> str:
    """按字符数裁剪素材，保留头部信息。"""
    if limit <= 0 or len(text) <= limit:
        return text
    head = text[: max(0, int(limit * 0.75))]
    tail = text[-max(0, limit - len(head) - 40) :]
    return f"{head}\n\n…（中间内容因长度限制省略）…\n\n{tail}"
