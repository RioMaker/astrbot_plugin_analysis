"""记录器：把收到的群消息整理成入库记录，并做去重与批量落盘。

消息采用有界队列：钩子负责入队，SQLite 写入由后台任务批量完成；
失败批次保留重试，容量不足时跳过新增记录并计数。
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any

from .analysis_utils import as_str_list, sanitize_text
from .storage_guard import StorageCapacityError
from .usage_store import (
    ROLE_BOT,
    ROLE_USER,
    CallRecord,
    MessageRecord,
    UsageStore,
    detect_keywords,
)


def event_platform_id(event: Any) -> str:
    """取平台实例 ID。"""
    getter = getattr(event, "get_platform_id", None)
    if callable(getter):
        try:
            return str(getter() or "").strip()
        except Exception:  # noqa: BLE001
            return ""
    return ""


def event_platform_name(event: Any) -> str:
    """取平台适配器名称。"""
    getter = getattr(event, "get_platform_name", None)
    if callable(getter):
        try:
            return str(getter() or "").strip()
        except Exception:  # noqa: BLE001
            return ""
    return ""


def event_group_id(event: Any) -> str:
    """取群号，私聊返回空串。"""
    getter = getattr(event, "get_group_id", None)
    if callable(getter):
        try:
            return str(getter() or "").strip()
        except Exception:  # noqa: BLE001
            return ""
    return ""


def event_message_id(event: Any) -> str:
    """取平台消息 ID。"""
    message_obj = getattr(event, "message_obj", None)
    raw = getattr(message_obj, "message_id", "") if message_obj is not None else ""
    if not raw:
        raw = getattr(event, "message_id", "")
    return str(raw or "").strip()


def event_timestamp(event: Any) -> int:
    """取消息时间戳，缺失时用当前时间。"""
    message_obj = getattr(event, "message_obj", None)
    raw = getattr(message_obj, "timestamp", None) if message_obj is not None else None
    try:
        value = int(raw)
        if value > 0:
            return value if value < 10_000_000_000 else value // 1000
    except (TypeError, ValueError):
        pass
    return int(time.time())


def event_sender_id(event: Any) -> str:
    """取发送者 ID。"""
    getter = getattr(event, "get_sender_id", None)
    if callable(getter):
        try:
            return str(getter() or "").strip()
        except Exception:  # noqa: BLE001
            return ""
    return ""


def event_sender_name(event: Any) -> str:
    """取发送者昵称。"""
    getter = getattr(event, "get_sender_name", None)
    if callable(getter):
        try:
            return str(getter() or "").strip()
        except Exception:  # noqa: BLE001
            return ""
    return ""


def event_self_id(event: Any) -> str:
    """取 bot 自身的账号 ID。"""
    message_obj = getattr(event, "message_obj", None)
    return str(getattr(message_obj, "self_id", "") or "").strip()


def event_message_str(event: Any) -> str:
    """取纯文本消息内容。"""
    text = getattr(event, "message_str", "")
    if not text:
        message_obj = getattr(event, "message_obj", None)
        text = getattr(message_obj, "message_str", "") if message_obj is not None else ""
    return str(text or "")


def extract_content(event: Any, *, max_chars: int = 600) -> tuple[str, str]:
    """遍历消息链，返回 (内容文本, 内容类型)。

    文本消息直接使用；富媒体用可读标记占位，便于统计各功能的真实使用情况。
    """
    text = event_message_str(event)
    message_obj = getattr(event, "message_obj", None)
    chain = getattr(message_obj, "message", None) if message_obj is not None else None

    markers: list[str] = []
    flags: set[str] = set()
    if isinstance(chain, (list, tuple)):
        for component in chain:
            kind = _component_kind(component)
            if kind is None:
                continue
            if kind == "plain":
                continue
            if kind == "face":
                flags.add("face")
                continue
            if kind == "at":
                flags.add("at")
                markers.append(_at_marker(component))
                continue
            flags.add(kind)
            markers.append(_media_marker(component, kind))

    cleaned = sanitize_text(text, max_chars=max_chars)
    if markers:
        marker_text = " ".join(item for item in markers if item)
        cleaned = f"{cleaned} {marker_text}".strip() if cleaned else marker_text
        cleaned = sanitize_text(cleaned, max_chars=max_chars)

    return cleaned, classify_content_type(flags, bool(cleaned))


def classify_content_type(flags: set[str], has_text: bool) -> str:
    """按优先级归类消息类型。"""
    if not flags:
        return "text" if has_text else "unknown"
    if "file" in flags:
        return "file"
    if "image" in flags and "record" in flags:
        return "mixed"
    if "image" in flags:
        return "image"
    if "record" in flags:
        return "voice"
    if "video" in flags:
        return "video"
    if "share" in flags or "json" in flags or "xml" in flags:
        return "share"
    if "reply" in flags:
        return "reply"
    if "at" in flags:
        return "at"
    if "face" in flags:
        return "face"
    return "text" if has_text else "unknown"


def _component_kind(component: Any) -> str | None:
    """把消息段归一成内部类型名。"""
    name = type(component).__name__.lower()
    if name in {"plain", "text"}:
        return "plain"
    if name in {"image", "picture"}:
        return "image"
    if name in {"record", "voice", "audio"}:
        return "record"
    if name in {"video", "file", "share", "json", "xml", "reply", "at", "face", "poke"}:
        return name
    if name in {"nodes", "node", "forward"}:
        return "share"
    return None


def _at_marker(component: Any) -> str:
    name = str(getattr(component, "name", "") or "").strip()
    qq = str(getattr(component, "qq", "") or "").strip()
    if name:
        return f"@{name}"
    if qq:
        return f"@{qq}"
    return "@某人"


def _media_marker(component: Any, kind: str) -> str:
    if kind == "image":
        return "[图片]"
    if kind == "record":
        return "[语音]"
    if kind == "video":
        return "[视频]"
    if kind == "file":
        name = str(getattr(component, "name", "") or "").strip()
        return f"[文件:{name}]" if name else "[文件]"
    if kind == "share":
        return "[分享]"
    if kind == "json":
        return "[卡片]"
    if kind == "xml":
        return "[XML卡片]"
    if kind == "reply":
        return "[引用]"
    if kind == "face":
        return "[表情]"
    return f"[{kind}]"


def detect_alias_hits(content: str, aliases: list[str]) -> list[str]:
    """判断消息里是否点名了 bot，返回命中的称呼。"""
    if not content or not aliases:
        return []
    lowered = content.lower()
    return [alias for alias in aliases if alias.lower() in lowered]


def should_ignore_content(content: str, ignore_prefixes: list[str]) -> bool:
    """按配置的忽略前缀过滤消息。"""
    text = (content or "").lstrip()
    if not text:
        return True
    return any(text.startswith(prefix) for prefix in ignore_prefixes if prefix)


class MessageRecorder:
    """批量写入器：入队即返回，后台任务负责落盘。"""

    def __init__(
        self,
        store: UsageStore,
        *,
        flush_interval: float = 2.0,
        batch_size: int = 200,
        max_pending: int = 2000,
        logger: Any = None,
        debug: bool = False,
    ) -> None:
        self.store = store
        self.flush_interval = max(0.2, float(flush_interval))
        self.batch_size = max(10, int(batch_size))
        self.max_pending = max(self.batch_size, int(max_pending))
        self.logger = logger
        self.debug = debug
        self._queue: deque[MessageRecord] = deque()
        self._dedupe: deque[str] = deque(maxlen=4000)
        self._dedupe_set: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._flush_task: asyncio.Task[int] | None = None
        self._flush_lock = asyncio.Lock()
        self._closing = False
        self.written = 0
        self.skipped = 0
        self.failures = 0
        self.dropped = 0

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> None:
        """启动后台写入任务（在事件循环内调用）。"""
        if self._task is None or self._task.done():
            self._closing = False
            self._task = asyncio.create_task(self._worker())

    async def shutdown(self, *, flush: bool = True) -> None:
        """停止后台任务并落盘剩余记录。"""
        self._closing = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        if self._flush_task is not None:
            await self._flush_task
            self._flush_task = None
        if flush:
            while self._queue:
                before = len(self._queue)
                await self.flush()
                if len(self._queue) >= before:
                    self._log(
                        "warning",
                        "关闭时还有 %d 条未落盘记录（写入失败或容量保护），未继续重试",
                        len(self._queue),
                    )
                    break

    async def _worker(self) -> None:
        try:
            while not self._closing:
                await asyncio.sleep(self.flush_interval)
                self._schedule_flush()
        except asyncio.CancelledError:  # pragma: no cover - 正常关闭路径
            raise

    # ------------------------------------------------------------------
    # 入队
    # ------------------------------------------------------------------
    def seen(self, key: str) -> bool:
        """判断消息是否已处理过（内存级去重，防止钩子重复触发）。"""
        if key in self._dedupe_set:
            return True
        if len(self._dedupe) == self._dedupe.maxlen:
            oldest = self._dedupe[0]
            self._dedupe_set.discard(oldest)
        self._dedupe.append(key)
        self._dedupe_set.add(key)
        return False

    def enqueue_message(self, record: MessageRecord) -> None:
        """把一条消息放入写入队列。"""
        guard = self.store.storage_guard
        if (
            self._closing
            or len(self._queue) >= self.max_pending
            or (guard is not None and not guard.accepting)
        ):
            self.dropped += 1
            return
        self._queue.append(record)
        if len(self._queue) >= self.batch_size:
            self._schedule_flush()

    def enqueue_call(self, record: CallRecord) -> None:
        """写入 bot 调用事件（量小，直接落盘）。"""
        try:
            self.store.insert_calls([record])
        except StorageCapacityError:
            self.dropped += 1
        except Exception as exc:  # noqa: BLE001
            self.failures += 1
            self._log("warning", "写入调用事件失败：%r", exc)

    def _schedule_flush(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if not self._closing and (self._flush_task is None or self._flush_task.done()):
            self._flush_task = loop.create_task(self.flush())

    async def flush(self) -> int:
        """把队列里的记录批量写入数据库。"""
        async with self._flush_lock:
            return await self._flush_batch()

    async def _flush_batch(self) -> int:
        if not self._queue:
            return 0
        batch: list[MessageRecord] = []
        while self._queue and len(batch) < self.batch_size:
            batch.append(self._queue.popleft())
        try:
            inserted = await asyncio.to_thread(self.store.insert_messages, batch)
        except Exception as exc:  # noqa: BLE001
            # 原队列前端保留失败批次；优先保住已接收消息，丢弃超出内存上限的最新消息。
            self._queue.extendleft(reversed(batch))
            while len(self._queue) > self.max_pending:
                self._queue.pop()
                self.dropped += 1
            if isinstance(exc, StorageCapacityError):
                return 0
            self.failures += 1
            self._log(
                "error", "批量写入失败，保留 %d 条记录等待重试：%r", len(batch), exc
            )
            return 0
        self.written += inserted
        self.skipped += len(batch) - inserted
        self._log("debug", "写入 %d 条消息（新增 %d）", len(batch), inserted)
        return inserted

    def pending(self) -> int:
        """队列中待写入条数。"""
        return len(self._queue)

    def _log(self, level: str, message: str, *args: Any) -> None:
        if self.logger is None:
            return
        if level == "debug" and not self.debug:
            return
        handler = getattr(self.logger, level, None)
        if callable(handler):
            handler(f"[analysis] {message}", *args)


def event_group_name(event: Any) -> str:
    """取群名称，事件没提供时返回空串。"""
    getter = getattr(event, "get_group_name", None)
    if callable(getter):
        try:
            return str(getter() or "").strip()
        except Exception:  # noqa: BLE001
            return ""
    return ""


def build_message_record(
    *,
    event: Any,
    content: str,
    content_type: str,
    role: str = ROLE_USER,
    group_name: str = "",
    aliases: list[str] | None = None,
    called_bot: bool = False,
    max_chars: int = 600,
) -> MessageRecord:
    """把事件与消息链组装成 MessageRecord；group_name 缺省时从事件读取。"""
    cleaned = sanitize_text(content, max_chars=max_chars)
    alias_list = as_str_list(aliases)
    hits = detect_alias_hits(cleaned, alias_list) if role == ROLE_USER else []
    return MessageRecord(
        message_id=event_message_id(event),
        ts=event_timestamp(event),
        content=cleaned,
        role=role,
        group_id=event_group_id(event),
        group_name=sanitize_text(group_name or event_group_name(event), max_chars=120),
        platform_id=event_platform_id(event),
        platform_name=event_platform_name(event),
        sender_id=event_sender_id(event),
        sender_name=sanitize_text(event_sender_name(event), max_chars=120),
        content_type=content_type,
        called_bot=called_bot or bool(hits),
        bot_aliases=hits,
        keywords=detect_keywords(cleaned) if role == ROLE_USER else [],
    )


def is_bot_message(event: Any) -> bool:
    """判断消息是否来自 bot 自己。"""
    sender = event_sender_id(event)
    self_id = event_self_id(event)
    return bool(self_id) and sender == self_id
