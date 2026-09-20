"""astrbot_plugin_analysis：群聊 bot 使用情况汇总分析。

指令入口 ``/analysis``（别名 ``/汇总``）：
- ``report``  统计调用情况并让 LLM 写成报告文件；
- ``digest``  按关注点精读群聊原文，产出优化建议；
- ``groups`` / ``status`` / ``export`` / ``record`` / ``help``。

设计说明：消息记录在 ``@filter.event_message_type(ALL)`` 钩子里完成，
只做入队不做写库；真正触发 bot 的消息由 ``@filter.on_llm_request`` 钩子补标，
因此“调用统计”反映的是 bot 真实被唤醒的次数。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import PermissionType
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core import AstrBotConfig

try:  # 贪婪字符串参数（>=4.16 可用）：让后面的时间/群号/格式原样传入
    from astrbot.core.star.filter.command import GreedyStr
except Exception:  # noqa: BLE001 - 旧版本降级为普通字符串参数
    GreedyStr = str  # type: ignore[assignment,misc]

if __package__:
    from .aggregate import (
        build_digest_material,
        build_report_sections,
        collect_stats,
        format_hour,
    )
    from .analysis_commands import (
        QuerySpec,
        parse_spec,
        render_help,
        resolve_tzinfo,
    )
    from .analysis_utils import (
        as_bool,
        as_float,
        as_int,
        as_str,
        as_str_list,
        clip_for_prompt,
        format_stamp,
        get_config,
        human_size,
        redact_sensitive,
        sanitize_text,
    )
    from .llm_summary import (
        DIGEST_SYSTEM_PROMPT,
        REPORT_SYSTEM_PROMPT,
        LlmSummarizer,
        build_digest_prompt,
        build_report_prompt,
        parse_markdown_sections,
    )
    from .recorder import (
        MessageRecorder,
        build_message_record,
        detect_alias_hits,
        event_group_id,
        event_message_id,
        event_platform_id,
        event_platform_name,
        event_sender_id,
        extract_content,
        is_bot_message,
        should_ignore_content,
    )
    from .report_render import (
        ReportDoc,
        ReportRenderError,
        ReportSection,
        render_report,
    )
    from .usage_store import ROLE_BOT, CallRecord, UsageStore
    from .storage_guard import MIB, StorageCapacityError, StorageGuard
else:  # pragma: no cover - 以扁平目录加载时的兼容路径
    from aggregate import (
        build_digest_material,
        build_report_sections,
        collect_stats,
        format_hour,
    )
    from analysis_commands import (
        QuerySpec,
        parse_spec,
        render_help,
        resolve_tzinfo,
    )
    from analysis_utils import (
        as_bool,
        as_float,
        as_int,
        as_str,
        as_str_list,
        clip_for_prompt,
        format_stamp,
        get_config,
        human_size,
        redact_sensitive,
        sanitize_text,
    )
    from llm_summary import (
        DIGEST_SYSTEM_PROMPT,
        REPORT_SYSTEM_PROMPT,
        LlmSummarizer,
        build_digest_prompt,
        build_report_prompt,
        parse_markdown_sections,
    )
    from recorder import (
        MessageRecorder,
        build_message_record,
        detect_alias_hits,
        event_group_id,
        event_message_id,
        event_platform_id,
        event_platform_name,
        event_sender_id,
        extract_content,
        is_bot_message,
        should_ignore_content,
    )
    from report_render import (
        ReportDoc,
        ReportRenderError,
        ReportSection,
        render_report,
    )
    from usage_store import ROLE_BOT, CallRecord, UsageStore
    from storage_guard import MIB, StorageCapacityError, StorageGuard

PLUGIN_NAME = "astrbot_plugin_analysis"
PLUGIN_AUTHOR = "Rio"
PLUGIN_DESC = "汇总各群 bot 调用情况并按关注点复盘群聊内容，输出 Word/PDF 报告"
PLUGIN_VERSION = "1.1.0"
PLUGIN_REPO = "https://github.com/RioMaker/astrbot_plugin_analysis"

COMMAND = "analysis"
ALIASES = {"汇总", "调用汇总"}

MAX_REPORT_LINES = 24
DEFAULT_FOCUS = ["bug", "报错", "异常", "群友反馈"]

# _conf_schema.json 里的默认值，供框架尚未写入配置时兜底
CONFIG_DEFAULTS: dict[str, Any] = {
    "record.enabled": True,
    "record.record_bot_replies": True,
    "record.group_whitelist": [],
    "record.group_blacklist": [],
    "record.retention_days": 90,
    "record.max_content_chars": 600,
    "record.ignore_prefixes": ["#", "//"],
    "record.bot_aliases": ["bot", "Bot", "BOT", "可可子", "kkz", "机器人"],
    "report.default_format": "word",
    "report.send_mode": "current",
    "report.extra_recipients": [],
    "report.keep_reports": 20,
    "report.max_llm_chars": 12000,
    "llm.provider_id": "",
    "llm.timeout_seconds": 120,
    "llm.max_retries": 2,
    "llm.redact_sensitive": True,
    "access.admin_only": True,
    "access.extra_admins": [],
    "access.notify_waiting": True,
    "access.allow_group_config": False,
    "advanced.timezone": "Asia/Shanghai",
    "advanced.batch_flush_seconds": 2.0,
    "advanced.debug_log": False,
    "storage.max_total_mb": 1024,
    "storage.min_free_mb": 2048,
    "storage.warning_percent": 80,
    "storage.check_interval_seconds": 60,
    "storage.max_file_mb": 16,
    "storage.max_pending_records": 2000,
}


@register(
    PLUGIN_NAME,
    PLUGIN_AUTHOR,
    PLUGIN_DESC,
    PLUGIN_VERSION,
    PLUGIN_REPO,
)
class AnalysisPlugin(Star):
    """群聊 bot 使用情况汇总分析插件。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context, config)
        self.config: dict[str, Any] = dict(config or {})
        self.plugin_dir = Path(__file__).resolve().parent
        self.data_dir = self._resolve_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir = self.data_dir / "reports"
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self.exports_dir = self.data_dir / "exports"
        self.exports_dir.mkdir(parents=True, exist_ok=True)

        self.store = UsageStore(self.data_dir / "analysis.sqlite3")
        self.storage_guard = StorageGuard(
            self.data_dir,
            max_bytes=as_int(self._cfg("storage", "max_total_mb"), 1024, minimum=1)
            * MIB,
            min_free_bytes=as_int(self._cfg("storage", "min_free_mb"), 2048, minimum=1)
            * MIB,
            warning_percent=as_int(
                self._cfg("storage", "warning_percent"), 80, minimum=1, maximum=99
            ),
            logger=logger,
        )
        self.storage_guard.refresh()
        self.store.storage_guard = self.storage_guard
        self._storage_task: asyncio.Task | None = None
        self._output_lock = asyncio.Lock()
        self.recorder = MessageRecorder(
            self.store,
            flush_interval=as_float(
                self._cfg("advanced", "batch_flush_seconds", default=2.0),
                2.0,
                minimum=0.2,
            ),
            logger=logger,
            debug=self._flag("advanced", "debug_log", default=False),
            max_pending=as_int(
                self._cfg("storage", "max_pending_records"),
                2000,
                minimum=200,
                maximum=20000,
            ),
        )
        self.summarizer = LlmSummarizer(
            provider_id=self._str("llm", "provider_id", default=""),
            timeout=as_float(
                self._cfg("llm", "timeout_seconds", default=120), 120, minimum=5
            ),
            max_retries=as_int(
                self._cfg("llm", "max_retries", default=2), 2, minimum=0, maximum=5
            ),
            logger=logger,
            debug=self._flag("advanced", "debug_log", default=False),
        )
        self._runtime_group_overrides: dict[str, bool] = {}
        self._last_purge_day = ""
        self._started = False
        self._started_at = time.time()

    # ==================================================================
    # 初始化辅助
    # ==================================================================
    def _resolve_data_dir(self) -> Path:
        """定位插件数据目录，兼容不同 AstrBot 版本的取路径接口。"""
        try:
            return Path(str(StarTools.get_data_dir(PLUGIN_NAME)))
        except Exception:  # noqa: BLE001 - 旧版本没有该接口
            pass
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

            return Path(str(get_astrbot_plugin_data_path())) / PLUGIN_NAME
        except Exception:  # noqa: BLE001
            return self.plugin_dir / "data"

    def _cfg(self, *path: str, default: Any = None) -> Any:
        fallback = CONFIG_DEFAULTS.get(".".join(path), default)
        return get_config(self.config, *path, default=fallback)

    def _flag(self, *path: str, default: bool = False) -> bool:
        return as_bool(self._cfg(*path, default=default), default)

    def _str(self, *path: str, default: str = "") -> str:
        return as_str(self._cfg(*path, default=default), default)

    def _num(self, *path: str, default: int = 0) -> int:
        return as_int(self._cfg(*path, default=default), default)

    def _list(self, *path: str) -> list[str]:
        return as_str_list(self._cfg(*path, default=[]))

    def _tz(self) -> tzinfo:
        """时区优先读插件配置，其次跟随 AstrBot 全局配置。"""
        name = self._str("advanced", "timezone", default="") or self._global_tz_name()
        return resolve_tzinfo(name or "Asia/Shanghai")

    def _global_tz_name(self) -> str:
        getter = getattr(self.context, "get_config", None)
        if not callable(getter):
            return ""
        try:
            conf = getter()
        except Exception:  # noqa: BLE001
            return ""
        for key in ("timezone", "tz"):
            value = get_config(conf, key, default="") if conf is not None else ""
            if value:
                return str(value)
        return ""

    def _bot_aliases(self) -> list[str]:
        """bot 的称呼：配置项 + 当前人格名。"""
        aliases = self._list("record", "bot_aliases") or ["bot", "可可子", "kkz", "机器人"]
        manager = getattr(self.context, "persona_manager", None)
        getter = getattr(manager, "get_default_persona_v3", None)
        if callable(getter):
            try:
                persona = getter()
                name = getattr(persona, "name", "") or (
                    persona.get("name") if isinstance(persona, dict) else ""
                )
                if name:
                    aliases.append(str(name))
            except Exception:  # noqa: BLE001
                pass
        return list(dict.fromkeys(item for item in aliases if item))

    async def initialize(self) -> None:
        """插件加载完成后启动后台写入任务。"""
        self.recorder.start()
        if self._storage_task is None or self._storage_task.done():
            self._storage_task = asyncio.create_task(self._watch_storage())
        self._started = True
        logger.info("[analysis] 已启动，数据目录：%s", self.data_dir)

    async def _watch_storage(self) -> None:
        interval = as_int(
            self._cfg("storage", "check_interval_seconds"), 60, minimum=5, maximum=3600
        )
        while True:
            await asyncio.sleep(interval)
            await asyncio.to_thread(self.storage_guard.refresh, retry=True)

    def _artifact_limit(self) -> int:
        return (
            as_int(self._cfg("storage", "max_file_mb"), 16, minimum=1, maximum=1024)
            * MIB
        )

    @staticmethod
    def _storage_denied(exc: StorageCapacityError) -> str:
        return f"存储保护已阻止本次新增写入：{exc}。\n已有记录保留，请释放空间或调整存储配置；/analysis status 可重新检测。"

    # ==================================================================
    # 记录钩子
    # ==================================================================
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_group_message(self, event: AstrMessageEvent):
        """记录所有群消息（不回复、不中断事件传播）。

        使用 ALL 而非 GROUP_MESSAGE：官方文档只保证 ALL / PRIVATE_MESSAGE 存在，
        群聊判定由 ``event.get_group_id()`` 在 ``_record_event`` 内完成。
        """
        if not self._flag("record", "enabled", default=True):
            return
        try:
            await self._record_event(event)
        except Exception as exc:  # noqa: BLE001 - 记录失败不能影响正常聊天
            logger.warning("[analysis] 记录群消息失败：%r", exc)
        return

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: Any = None):
        """bot 真正被调用时补标记，并记录一次调用事件。"""
        if not self.storage_guard.accepting:
            self.recorder.dropped += 1
            return
        try:
            await self._mark_called(event)
        except StorageCapacityError:
            self.recorder.dropped += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("[analysis] 标记调用失败：%r", exc)
        return

    @filter.after_message_sent()
    async def after_message_sent(self, event: AstrMessageEvent):
        """记录 bot 自己在群里发出的回复，用于复盘时配对上下文。"""
        if not self._flag("record", "record_bot_replies", default=True):
            return
        try:
            await self._record_bot_reply(event)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[analysis] 记录 bot 回复失败：%r", exc)
        return

    async def _record_event(self, event: AstrMessageEvent) -> None:
        """把一条群消息整理入队。"""
        group_id = event_group_id(event)
        if not group_id:
            return
        if not self._group_enabled(group_id):
            return
        content, content_type = extract_content(
            event, max_chars=self._num("record", "max_content_chars") or 600
        )
        if should_ignore_content(content, self._list("record", "ignore_prefixes")):
            return
        platform_id = event_platform_id(event)
        message_id = event_message_id(event)
        if not message_id:
            return
        if self.recorder.seen(f"{platform_id}:{message_id}"):
            return
        role = ROLE_BOT if is_bot_message(event) else "user"
        record = build_message_record(
            event=event,
            content=content,
            content_type=content_type,
            role=role,
            aliases=self._bot_aliases(),
            max_chars=self._num("record", "max_content_chars") or 600,
        )
        self.recorder.enqueue_message(record)

    async def _mark_called(self, event: AstrMessageEvent) -> None:
        """给消息打上“触发了 bot”的标记，并写一条调用事件。"""
        group_id = event_group_id(event)
        message_id = event_message_id(event)
        platform_id = event_platform_id(event)
        if not group_id or not message_id:
            return
        aliases = detect_alias_hits(
            str(getattr(event, "message_str", "") or ""), self._bot_aliases()
        )
        call = CallRecord(
            message_id=message_id,
            ts=int(time.time()),
            kind="llm",
            group_id=group_id,
            platform_id=platform_id,
            sender_id=event_sender_id(event),
            ok=True,
        )
        await asyncio.to_thread(
            self.store.mark_called, platform_id, message_id, aliases
        )
        await asyncio.to_thread(self.recorder.enqueue_call, call)

    async def _record_bot_reply(self, event: AstrMessageEvent) -> None:
        """记录 bot 发出的回复内容。"""
        if not self._flag("record", "enabled", default=True):
            return
        group_id = event_group_id(event)
        if not group_id or not self._group_enabled(group_id):
            return
        text = self._result_text(event)
        if not text:
            return
        content, content_type = extract_content(
            event, max_chars=self._num("record", "max_content_chars") or 600
        )
        merged = sanitize_text(
            f"{content}\n{text}".strip(), max_chars=self._num("record", "max_content_chars") or 600
        )
        message_id = event_message_id(event)
        if not message_id:
            return
        key = f"{event_platform_id(event)}:{message_id}:bot"
        if self.recorder.seen(key):
            return
        record = build_message_record(
            event=event,
            content=merged,
            content_type=content_type,
            role=ROLE_BOT,
            aliases=[],
            max_chars=self._num("record", "max_content_chars") or 600,
        )
        record.message_id = f"{message_id}:bot"
        record.called_bot = False
        self.recorder.enqueue_message(record)

    def _result_text(self, event: AstrMessageEvent) -> str:
        """从事件结果里取出 bot 的回复文本。"""
        getter = getattr(event, "get_result", None)
        if not callable(getter):
            return ""
        try:
            result = getter()
        except Exception:  # noqa: BLE001
            return ""
        chain = getattr(result, "chain", None) if result is not None else None
        if not chain:
            return ""
        parts: list[str] = []
        for component in chain:
            kind = type(component).__name__.lower()
            if kind in {"plain", "text"}:
                parts.append(str(getattr(component, "text", "") or ""))
            elif kind in {"image", "picture"}:
                parts.append("[图片]")
            elif kind in {"record", "voice", "audio"}:
                parts.append("[语音]")
            elif kind == "file":
                parts.append("[文件]")
        return sanitize_text(" ".join(part for part in parts if part), max_chars=600)

    def _group_enabled(self, group_id: str) -> bool:
        """白/黑名单 + 运行期临时开关的综合判定。"""
        override = self._runtime_group_overrides.get(str(group_id))
        if override is not None:
            return override
        whitelist = self._list("record", "group_whitelist")
        blacklist = self._list("record", "group_blacklist")
        if whitelist and str(group_id) not in whitelist:
            return False
        return str(group_id) not in blacklist

    # ==================================================================
    # 权限
    # ==================================================================
    def _is_authorized(self, event: AstrMessageEvent, *, kind: str) -> bool:
        sender = event_sender_id(event)
        if sender and sender in self._list("access", "extra_admins"):
            return True
        checker = getattr(event, "is_admin", None)
        admin = False
        if callable(checker):
            try:
                admin = bool(checker())
            except Exception:  # noqa: BLE001
                admin = False
        if admin:
            return True
        if kind == "record" and self._flag("access", "allow_group_config", default=False):
            return True
        if not self._flag("access", "admin_only", default=True):
            return True
        return False

    def _deny(self, event: AstrMessageEvent, kind: str = "report") -> str:
        if kind == "record":
            return "只有管理员可以临时开关记录。可在插件配置中开启「允许在群里用指令临时开关记录」。"
        return "该指令仅限管理员使用。如需授权他人，请在插件配置的「额外授权用户 ID」中填写。"

    # ==================================================================
    # 指令
    # ==================================================================
    @filter.permission_type(PermissionType.ADMIN)
    @filter.command(COMMAND, alias=ALIASES)
    async def analysis(
        self,
        event: AstrMessageEvent,
        action: str = "",
        argument: GreedyStr = "",  # type: ignore[valid-type]
    ):
        """汇总 bot 调用情况 / 复盘群聊内容（管理员）。"""
        async for item in self._dispatch(event, action, str(argument or "")):
            yield item

    async def _dispatch(self, event: AstrMessageEvent, action: str, argument: str):
        """按子指令分流。"""
        event.stop_event()
        keyword = (action or "").strip().lower()
        raw = (argument or "").strip()
        if not keyword:
            # 兜底：某些框架版本不切分参数，直接给整条消息
            message = str(getattr(event, "message_str", "") or "").strip()
            tokens = message.split()
            if tokens and tokens[0].lower() in {COMMAND, *ALIASES}:
                tokens = tokens[1:]
            if tokens:
                keyword = tokens[0].strip().lower()
                raw = " ".join(tokens[1:]).strip()
        if not keyword:
            yield event.plain_result(self._overview_text())
            return

        if keyword in {"help", "帮助", "?", "-h"}:
            yield event.plain_result(render_help())
            return
        if keyword in {"report", "报告", "汇总", "统计"}:
            async for item in self._do_report(event, raw):
                yield item
            return
        if keyword in {"digest", "复盘", "分析", "review"}:
            async for item in self._do_digest(event, raw):
                yield item
            return
        if keyword in {"groups", "群", "群列表"}:
            if not self._is_authorized(event, kind="report"):
                yield event.plain_result(self._deny(event))
                return
            yield event.plain_result(self._groups_text())
            return
        if keyword in {"status", "状态"}:
            if not self._is_authorized(event, kind="report"):
                yield event.plain_result(self._deny(event))
                return
            await asyncio.to_thread(self.storage_guard.refresh, retry=True)
            yield event.plain_result(await asyncio.to_thread(self._status_text))
            return
        if keyword in {"export", "导出"}:
            async for item in self._do_export(event, raw):
                yield item
            return
        if keyword in {"record", "记录"}:
            yield event.plain_result(self._record_switch(event, raw))
            return
        yield event.plain_result(f"未知子指令「{action}」。\n\n{render_help()}")

    # ------------------------------------------------------------------
    # report / digest
    # ------------------------------------------------------------------
    async def _do_report(self, event: AstrMessageEvent, raw: str):
        if not self._is_authorized(event, kind="report"):
            yield event.plain_result(self._deny(event))
            return
        parsed = parse_spec(
            "report",
            args=[raw],
            tz=self._tz(),
            current_group_id=event_group_id(event),
            default_format=self._str("report", "default_format", default="word"),
            default_range="最近7天",
            now=self._event_now(event),
        )
        if parsed.error or parsed.spec is None:
            yield event.plain_result(f"参数有误：{parsed.error}")
            return
        spec = parsed.spec
        async for item in self._run_report(event, spec):
            yield item

    async def _do_digest(self, event: AstrMessageEvent, raw: str):
        if not self._is_authorized(event, kind="report"):
            yield event.plain_result(self._deny(event))
            return
        parsed = parse_spec(
            "digest",
            args=[raw],
            tz=self._tz(),
            current_group_id=event_group_id(event),
            default_format=self._str("report", "default_format", default="word"),
            default_range="最近3天",
            now=self._event_now(event),
        )
        if parsed.error or parsed.spec is None:
            yield event.plain_result(f"参数有误：{parsed.error}")
            return
        spec = parsed.spec
        if not spec.focus:
            spec.focus = list(DEFAULT_FOCUS)
        async for item in self._run_digest(event, spec):
            yield item

    def _event_now(self, event: AstrMessageEvent) -> datetime:
        """以消息时间为基准解析相对时间，保证与消息时区一致。"""
        tz = self._tz()
        try:
            return datetime.fromtimestamp(self._event_ts(event), tz)
        except (TypeError, ValueError, OSError):
            return datetime.now(tz)

    @staticmethod
    def _event_ts(event: AstrMessageEvent) -> int:
        message_obj = getattr(event, "message_obj", None)
        raw = getattr(message_obj, "timestamp", None) if message_obj is not None else None
        if raw:
            return int(raw)
        return int(time.time())

    async def _run_report(self, event: AstrMessageEvent, spec: QuerySpec):
        """生成调用汇总报告。"""
        if spec.notify and self._flag("access", "notify_waiting", default=True):
            yield event.plain_result(self._waiting_text(spec, "调用汇总报告"))
        async for item in self._produce(event, spec, kind="report"):
            yield item

    async def _run_digest(self, event: AstrMessageEvent, spec: QuerySpec):
        """生成群聊复盘报告。"""
        if spec.notify and self._flag("access", "notify_waiting", default=True):
            yield event.plain_result(self._waiting_text(spec, "群聊复盘报告"))
        async for item in self._produce(event, spec, kind="digest"):
            yield item

    def _waiting_text(self, spec: QuerySpec, title: str) -> str:
        lines = [f"⏳ 正在生成{title}…", spec.describe()]
        if spec.warnings:
            lines.append("提示：" + "；".join(spec.warnings))
        return "\n".join(lines)

    async def _produce(self, event: AstrMessageEvent, spec: QuerySpec, *, kind: str):
        if self._output_lock.locked():
            yield event.plain_result("已有报告或导出正在生成，请完成后再试。")
            return
        async with self._output_lock:
            try:
                await asyncio.to_thread(
                    self.storage_guard.require, self._artifact_limit() + MIB
                )
            except StorageCapacityError as exc:
                yield event.plain_result(self._storage_denied(exc))
                return
            async for result in self._produce_report(event, spec, kind=kind):
                yield result

    async def _produce_report(
        self, event: AstrMessageEvent, spec: QuerySpec, *, kind: str
    ):
        """统一的生产流程：取数 → 调模型 → 渲染 → 发送。"""
        tz = self._tz()
        group_ids = list(spec.group_ids)
        warnings = list(spec.warnings)
        if group_ids:
            known = await asyncio.to_thread(self.store.group_labels, group_ids)
            missing = [item for item in group_ids if item not in known]
            if missing:
                warnings.append("这些群在记录库里没有数据：" + "、".join(missing))

        try:
            stats = await asyncio.to_thread(
                collect_stats,
                self.store,
                start=spec.start,
                end=spec.end,
                group_ids=group_ids or None,
                label=spec.label,
                group_label=spec.group_label,
                tz=tz,
                top=max(10, spec.top or 10),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[analysis] 统计失败")
            yield event.plain_result(
                f"统计失败：{type(exc).__name__}。已写入插件日志。"
            )
            return

        if stats.empty:
            yield event.plain_result(
                "所选时间范围与群聊范围内没有记录，无法生成报告。\n"
                "可用 /analysis groups 查看已被记录的群，用 /analysis status 检查记录开关。"
            )
            return

        sections: list[ReportSection] = []
        if kind == "report":
            stat_sections = build_report_sections(stats, top=spec.top or 10)
        else:
            stat_sections = self._digest_stat_sections(stats)
        sections.extend(self._to_report_sections(stat_sections))

        material_summary = ""
        llm_result = None
        if kind == "report":
            prompt = build_report_prompt(
                stats_overview=self._stats_digest_text(stats),
                group_table=self._stats_group_table(stats),
                extra_tables=self._stats_extra_text(stats),
                focus=spec.focus,
            )
            llm_result = await self._call_llm(
                event, task="report", prompt=prompt, system_prompt=REPORT_SYSTEM_PROMPT
            )
        else:
            material = await asyncio.to_thread(
                build_digest_material,
                self.store,
                start=spec.start,
                end=spec.end,
                group_ids=group_ids or None,
                label=spec.label,
                group_label=spec.group_label,
                char_budget=self._num("report", "max_llm_chars") or 12000,
                focus=spec.focus,
                tz=tz,
            )
            material_summary = f"复盘素材：{material['message_count']} 条消息" + (
                "（已达长度上限，仅覆盖最近部分）" if material["truncated"] else ""
            )
            transcript = self._prepare_material(material["transcript"])
            prompt = build_digest_prompt(
                label=material["label"],
                group_label=material["group_label"],
                focus=material["focus"],
                evidence=[
                    self._prepare_material(item) for item in material["evidence"]
                ],
                transcript=transcript,
                stats_overview=self._stats_digest_text(stats),
                truncated=material["truncated"],
            )
            llm_result = await self._call_llm(
                event, task="digest", prompt=prompt, system_prompt=DIGEST_SYSTEM_PROMPT
            )

        if llm_result and not llm_result.ok:
            warnings.append(
                f"LLM 汇总未成功：{llm_result.fallback_reason()}（报告只含统计部分）"
            )
        if llm_result and llm_result.ok and llm_result.text:
            for section in self._llm_sections(llm_result.text, kind=kind):
                sections.append(section)

        notes = [*warnings]
        if material_summary:
            notes.insert(0, material_summary)
        if llm_result and llm_result.ok and llm_result.usage:
            usage = llm_result.usage
            notes.append(
                "模型消耗："
                + "、".join(f"{key} {value}" for key, value in usage.items() if value)
            )
        if notes:
            sections.append(
                ReportSection(kind="bullets", heading="生成说明", lines=notes)
            )

        title = "Bot 调用汇总报告" if kind == "report" else "群聊内容复盘报告"
        doc = ReportDoc(
            title=title,
            subtitle=f"{spec.label} · {spec.group_label}",
            meta_lines=[
                f"生成时间：{datetime.now(tz).strftime('%Y-%m-%d %H:%M:%S')}（{tz}）",
                f"统计区间：{spec.start.strftime('%Y-%m-%d %H:%M')} ~ "
                f"{spec.end.strftime('%Y-%m-%d %H:%M')}",
                f"统计范围：{spec.group_label}",
                f"关注点：{'、'.join(spec.focus) if spec.focus else '默认（bug / 报错 / 群友反馈）'}",
                f"数据来源：{PLUGIN_NAME} 本地记录库",
            ],
            sections=sections,
        )

        try:
            path = self._report_path(kind, spec)
            await asyncio.to_thread(
                self.storage_guard.write_artifact,
                path,
                lambda stream: render_report(doc, path, spec.fmt, stream=stream),
                max_bytes=self._artifact_limit(),
            )
        except StorageCapacityError as exc:
            yield event.plain_result(self._storage_denied(exc))
            return
        except ReportRenderError as exc:
            yield event.plain_result(f"报告生成失败：{exc}")
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("[analysis] 渲染报告失败")
            yield event.plain_result(
                f"报告生成失败：{type(exc).__name__}。已写入插件日志。"
            )
            return

        await asyncio.to_thread(self._prune_reports)
        summary = self._result_summary(stats, spec, path)
        async for item in self._send_report(event, path, summary, spec):
            yield item

    def _prepare_material(self, text: str) -> str:
        """按配置决定是否脱敏，并裁剪到提示词预算内。"""
        prepared = str(text or "")
        if self._flag("llm", "redact_sensitive", default=True):
            prepared = redact_sensitive(prepared)
        return clip_for_prompt(prepared, self._num("report", "max_llm_chars") or 12000)

    async def _call_llm(
        self,
        event: AstrMessageEvent,
        *,
        task: str,
        prompt: str,
        system_prompt: str,
    ):
        """调用模型并记录日志（失败不抛异常）。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        result = await self.summarizer.summarize(
            self.context,
            system_prompt=system_prompt,
            prompt=prompt,
            umo=umo,
            task=task,
        )
        with contextlib.suppress(Exception):
            await asyncio.to_thread(
                self.store.log_llm,
                task=task,
                provider_id=result.provider_id,
                model=result.model,
                prompt_chars=len(prompt),
                reply_chars=len(result.text),
                ok=result.ok,
                error=result.error,
                duration_ms=result.duration_ms,
                ts=int(time.time()),
            )
        if not result.ok:
            logger.warning("[analysis] %s 汇总失败：%s", task, result.error)
        return result

    # ------------------------------------------------------------------
    # groups / status / export / record
    # ------------------------------------------------------------------
    def _groups_text(self) -> str:
        tz = self._tz()
        rows = self.store.group_options()
        if not rows:
            return "还没有任何记录。确认 bot 已在群里收到消息，并检查 /analysis status。"
        header = "群号 | 群名 | 消息 | 调用 | bot回复 | 最后活跃"
        lines = [header, "-" * 46]
        for item in rows[:MAX_REPORT_LINES]:
            last = "-"
            try:
                last = datetime.fromtimestamp(int(item.get("last_ts") or 0), tz).strftime(
                    "%m-%d %H:%M"
                )
            except (TypeError, ValueError, OSError):
                pass
            name = str(item.get("group_name") or "-")[:12]
            bot_replies = int(item.get("bot_message_count") or 0)
            lines.append(
                f"{item.get('group_id')} | {name} | {int(item.get('message_count') or 0)} | "
                f"{int(item.get('call_count') or 0)} | {bot_replies} | {last}"
            )
        if len(rows) > MAX_REPORT_LINES:
            lines.append(f"…仅显示前 {MAX_REPORT_LINES} 个群，共 {len(rows)} 个。")
        lines.append("")
        lines.append("生成报告：/analysis report 最近7天 <群号> word")
        return "\n".join(lines)

    def _status_text(self) -> str:
        tz = self._tz()
        now = datetime.now(tz)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        today = self.store.overview(
            start=int(day_start.timestamp()),
            end=int((day_start + timedelta(days=1)).timestamp()),
        )
        rows = self.store.group_options()
        lines = [
            "📈 记录状态",
            f"记录开关：{'开启' if self._flag('record', 'enabled', default=True) else '已关闭'}",
            f"记录 bot 回复：{'是' if self._flag('record', 'record_bot_replies', default=True) else '否'}",
            f"数据保留配置：{self._num('record', 'retention_days') or 0} 天（自动清理尚未启用）",
            f"时区：{tz}",
            f"数据库：{human_size(self.store.db_size())}",
            f"覆盖群聊：{len(rows)} 个",
            f"今日消息：{int(today.get('total') or 0)} 条 / 调用 {int(today.get('called_total') or 0)} 次",
            f"待写入队列：{self.recorder.pending()} 条",
            f"累计写入：{self.recorder.written} 条"
            f"（重复跳过 {self.recorder.skipped}，失败 {self.recorder.failures}）",
            f"汇总模型：{self.summarizer.provider_id or '跟随当前会话模型'}",
            f"运行时长：{int((time.time() - self._started_at) // 60)} 分钟",
            f"容量保护或队列上限跳过记录：{self.recorder.dropped} 条（本次运行累计）",
            self.storage_guard.describe(),
        ]
        limit = self._num("report", "keep_reports") or 0
        if limit:
            lines.append(f"报告保留：最近 {limit} 份（目录 {self.reports_dir}）")
        return "\n".join(lines)

    async def _do_export(self, event: AstrMessageEvent, raw: str):
        """导出原始 JSONL 数据，不过 LLM。"""
        if not self._is_authorized(event, kind="report"):
            yield event.plain_result(self._deny(event))
            return
        if self._output_lock.locked():
            yield event.plain_result("已有报告或导出正在生成，请完成后再试。")
            return
        async with self._output_lock:
            async for result in self._export(event, raw):
                yield result

    async def _export(self, event: AstrMessageEvent, raw: str):
        parsed = parse_spec(
            "export",
            args=[raw],
            tz=self._tz(),
            current_group_id=event_group_id(event),
            default_format="txt",
            default_range="最近7天",
            now=self._event_now(event),
        )
        if parsed.error or parsed.spec is None:
            yield event.plain_result(f"参数有误：{parsed.error}")
            return
        spec = parsed.spec
        count = await asyncio.to_thread(
            self.store.count_messages,
            start=int(spec.start.timestamp()),
            end=int(spec.end.timestamp()),
            group_ids=spec.group_ids or None,
        )
        if not count:
            yield event.plain_result("所选范围内没有数据可导出。")
            return
        start_text = spec.start.strftime("%Y%m%d")
        end_text = spec.end.strftime("%Y%m%d")
        stamp = format_stamp(datetime.now(self._tz()))
        path = (
            self.exports_dir
            / f"messages_{start_text}_{end_text}_{stamp}_{uuid.uuid4().hex[:12]}.jsonl"
        )

        def write_export(stream):
            rows = self.store.iter_messages(
                start=int(spec.start.timestamp()),
                end=int(spec.end.timestamp()),
                group_ids=spec.group_ids or None,
            )
            with contextlib.closing(rows):
                return self._write_jsonl(stream, rows, spec)

        try:
            count = await asyncio.to_thread(
                self.storage_guard.write_artifact,
                path,
                write_export,
                max_bytes=self._artifact_limit(),
            )
        except StorageCapacityError as exc:
            yield event.plain_result(self._storage_denied(exc))
            return
        except Exception:
            logger.exception("[analysis] 导出失败")
            yield event.plain_result("导出失败，未保留不完整文件，详情见插件日志。")
            return
        yield event.chain_result(
            [
                Comp.Plain(
                    f"已导出 {count} 条原始记录（{spec.label} · {spec.group_label}）："
                ),
                Comp.File(file=str(path), name=path.name),
            ]
        )

    @staticmethod
    def _write_jsonl(handle, rows, spec: QuerySpec) -> int:
        import json

        handle.write(
            (
                json.dumps(
                    {
                        "type": "meta",
                        "label": spec.label,
                        "group_label": spec.group_label,
                        "start": spec.start.isoformat(),
                        "end": spec.end.isoformat(),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")
        )
        count = 0
        for row in rows:
            handle.write(
                (json.dumps(row, ensure_ascii=False, default=str) + "\n").encode(
                    "utf-8"
                )
            )
            count += 1
        return count

    def _record_switch(self, event: AstrMessageEvent, raw: str) -> str:
        """临时开关记录。"""
        if not self._is_authorized(event, kind="record"):
            return self._deny(event, kind="record")
        group_id = event_group_id(event)
        if not group_id:
            return "请在群里执行该指令（记录以群为单位）。"
        action = (raw or "").strip().lower()
        if action in {"on", "开", "开启", "1", "true"}:
            self._runtime_group_overrides[group_id] = True
            return f"已恢复记录本群（{group_id}）。"
        if action in {"off", "关", "关闭", "0", "false"}:
            self._runtime_group_overrides[group_id] = False
            return f"已暂停记录本群（{group_id}），重启后恢复。（不影响已有数据）"
        if action in {"reset", "默认", "auto"}:
            self._runtime_group_overrides.pop(group_id, None)
            enabled = self._group_enabled(group_id)
            return f"已恢复默认策略，本群当前记录状态：{'开启' if enabled else '关闭'}。"
        return "用法：/analysis record on|off|reset"

    # ------------------------------------------------------------------
    # 文本与报告拼装
    # ------------------------------------------------------------------
    def _stats_digest_text(self, stats: Any) -> str:
        overview = stats.overview
        lines = [
            f"- 统计区间：{stats.start.strftime('%Y-%m-%d %H:%M')} ~ "
            f"{stats.end.strftime('%Y-%m-%d %H:%M')}（{stats.window_days} 天）",
            f"- 群消息总量：{int(overview.get('total') or 0)} 条"
            f"（bot 自身 {int(overview.get('bot_total') or 0)} 条）",
            f"- bot 被调用：{int(overview.get('called_total') or 0)} 次，"
            f"调用率 {stats.call_rate * 100:.1f}%",
            f"- 调用事件：{int(overview.get('call_events') or 0)} 次"
            f"（失败 {int(overview.get('failed_calls') or 0)} 次，"
            f"平均耗时 {int(overview.get('avg_call_ms') or 0)} ms）",
            f"- 覆盖群聊：{int(overview.get('group_count') or 0)} 个，"
            f"发言 {int(overview.get('user_count') or 0)} 人，"
            f"发起调用 {int(overview.get('caller_count') or 0)} 人",
            f"- 日均调用：{stats.per_active_day} 次/天，活跃天数 {stats.active_days()} 天",
        ]
        hour = stats.peak_hour()
        if hour is not None:
            lines.append(f"- 活跃高峰：{format_hour(hour)}")
        busiest = stats.busiest_day()
        if busiest:
            lines.append(
                f"- 最活跃一天：{busiest.get('day')}"
                f"（{int(busiest.get('message_count') or 0)} 条 / "
                f"{int(busiest.get('call_count') or 0)} 次调用）"
            )
        return "\n".join(lines)

    def _stats_group_table(self, stats: Any) -> str:
        lines = ["群号 | 群名 | 消息 | 调用 | 调用率 | 发言人数 | 最后活跃"]
        for item in stats.groups[:30]:
            name = str(item.get("group_name") or "-")[:20]
            lines.append(
                f"{item.get('group_id')} | {name} | {int(item.get('message_count') or 0)} | "
                f"{int(item.get('call_count') or 0)} | "
                f"{float(item.get('call_ratio') or 0) * 100:.1f}% | "
                f"{int(item.get('user_count') or 0)} | "
                f"{self._ts_local(item.get('last_ts'))}"
            )
        return "\n".join(lines)

    def _stats_extra_text(self, stats: Any) -> str:
        parts: list[str] = []
        if stats.daily:
            parts.append(
                "每日趋势：\n"
                + "\n".join(
                    f"{item.get('day')}: {int(item.get('message_count') or 0)} 条 / "
                    f"{int(item.get('call_count') or 0)} 次调用"
                    for item in stats.daily[:60]
                )
            )
        if stats.hourly:
            parts.append(
                "小时分布：\n"
                + "，".join(
                    f"{format_hour(item.get('hour'))} {int(item.get('message_count') or 0)}条/"
                    f"{int(item.get('call_count') or 0)}次"
                    for item in stats.hourly
                )
            )
        if stats.content_types:
            parts.append(
                "消息类型：\n"
                + "，".join(
                    f"{item.get('content_type')} {int(item.get('message_count') or 0)}条"
                    for item in stats.content_types
                )
            )
        if stats.aliases:
            parts.append(
                "点名称呼：\n"
                + "，".join(
                    f"{item.get('alias')} {int(item.get('hits') or 0)}次" for item in stats.aliases
                )
            )
        categories = stats.keywords.get("categories") or []
        if categories:
            parts.append(
                "关键词分类命中：\n"
                + "，".join(
                    f"{item.get('category')} {int(item.get('hits') or 0)}次"
                    f"/{int(item.get('messages') or 0)}条消息"
                    for item in categories
                )
            )
        keywords = stats.keywords.get("keywords") or []
        if keywords:
            parts.append(
                "高频关键词：\n"
                + "，".join(
                    f"{item.get('keyword')}({int(item.get('hits') or 0)})" for item in keywords[:20]
                )
            )
        if stats.errors:
            parts.append(
                "疑似报错原文（最近若干条）：\n"
                + "\n".join(
                    f"[{self._ts_local(item.get('ts'))}] {item.get('sender_name') or '群友'}: "
                    f"{sanitize_text(str(item.get('content') or ''), max_chars=160)}"
                    for item in stats.errors[:15]
                )
            )
        if stats.notes:
            parts.append("自动巡检提示：\n" + "\n".join(f"- {note}" for note in stats.notes))
        return "\n\n".join(parts)

    def _ts_local(self, value: Any) -> str:
        try:
            return datetime.fromtimestamp(int(value), self._tz()).strftime("%m-%d %H:%M")
        except (TypeError, ValueError, OSError):
            return "-"

    def _digest_stat_sections(self, stats: Any) -> list[dict[str, Any]]:
        """复盘报告里的统计部分只保留精简内容。"""
        sections = build_report_sections(stats, top=10)
        keep: list[dict[str, Any]] = []
        for section in sections:
            heading = str(section.get("heading") or "")
            if heading.startswith(("一、", "二、", "八、", "九、")):
                keep.append(section)
        return keep

    @staticmethod
    def _to_report_sections(sections: list[dict[str, Any]]) -> list[ReportSection]:
        result: list[ReportSection] = []
        for section in sections:
            kind = str(section.get("kind") or "text")
            if kind == "table":
                result.append(
                    ReportSection(
                        kind="table",
                        heading=str(section.get("heading") or ""),
                        headers=[str(item) for item in section.get("headers") or []],
                        rows=[
                            [str(cell) for cell in row] for row in section.get("rows") or []
                        ],
                    )
                )
            else:
                result.append(
                    ReportSection(
                        kind="bullets" if kind == "bullets" else "text",
                        heading=str(section.get("heading") or ""),
                        lines=[str(item) for item in section.get("lines") or []],
                    )
                )
        return result

    @staticmethod
    def _llm_sections(text: str, *, kind: str) -> list[ReportSection]:
        """把 LLM 的 Markdown 输出转成报告章节。"""
        prefix = "LLM 汇总分析" if kind == "report" else "LLM 复盘分析"
        result: list[ReportSection] = []
        for index, section in enumerate(parse_markdown_sections(text)):
            heading = str(section.get("heading") or "").strip()
            title = f"{prefix}｜{heading}" if heading else f"{prefix}（{index + 1}）"
            if section.get("paras"):
                result.append(
                    ReportSection(kind="text", heading=title, lines=list(section["paras"]))
                )
            if section.get("bullets"):
                result.append(
                    ReportSection(
                        kind="bullets",
                        heading=title if not section.get("paras") else f"{title}（要点）",
                        lines=list(section["bullets"]),
                    )
                )
        return result

    def _report_path(self, kind: str, spec: QuerySpec) -> Path:
        suffix = {"word": "docx", "pdf": "pdf", "md": "md", "txt": "txt"}.get(
            spec.fmt, "docx"
        )
        stamp = format_stamp(datetime.now(self._tz()))
        scope = "all" if not spec.group_ids else "-".join(spec.group_ids[:3])
        return (
            self.reports_dir
            / f"{kind}_{scope}_{stamp}_{uuid.uuid4().hex[:12]}.{suffix}"
        )

    def _prune_reports(self) -> None:
        """只保留最近 N 份报告文件。"""
        limit = self._num("report", "keep_reports") or 0
        if limit <= 0:
            return
        files = sorted(
            (item for item in self.reports_dir.glob("*") if item.is_file()),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        for stale in files[limit:]:
            with contextlib.suppress(OSError):
                stale.unlink()

    def _result_summary(self, stats: Any, spec: QuerySpec, path: Path) -> str:
        overview = stats.overview
        calls = int(overview.get("called_total") or 0)
        lines = [
            "✅ 报告已生成",
            f"文件：{path.name}（{human_size(path.stat().st_size)}）",
            f"区间：{spec.label} · {spec.group_label}",
            f"消息 {int(overview.get('total') or 0)} 条 / 调用 {calls} 次"
            f"（调用率 {stats.call_rate * 100:.1f}%）"
            f"/ 覆盖 {int(overview.get('group_count') or 0)} 个群",
        ]
        if spec.warnings:
            lines.append("提示：" + "；".join(spec.warnings[:4]))
        return "\n".join(lines)

    async def _send_report(
        self,
        event: AstrMessageEvent,
        path: Path,
        summary: str,
        spec: QuerySpec,
    ):
        """按配置把报告发到目标会话；平台不支持文件时退化为文本摘要。"""
        chains: list[list[Any]] = [
            [Comp.Plain(summary), Comp.File(file=str(path), name=path.name)]
        ]
        targets = self._extra_targets()
        send_mode = self._str("report", "send_mode", default="current")
        if send_mode == "admin_pm":
            admin_umo = self._admin_umo(event)
            if admin_umo:
                targets.insert(0, admin_umo)
            else:
                chains.insert(
                    0,
                    [Comp.Plain("（未能确定管理员私聊会话，报告改为发送到当前会话）")],
                )

        primary = chains[0]
        try:
            yield event.chain_result(primary)
        except Exception as exc:  # noqa: BLE001 - 平台不支持文件时退化为文本
            logger.warning("[analysis] 发送报告文件失败，改用文本摘要：%r", exc)
            text = await asyncio.to_thread(self._fallback_preview, path)
            yield event.plain_result(
                f"{summary}\n\n{text}" if text else f"{summary}\n报告已保存到：{path}"
            )

        for umo in targets:
            try:
                await self.context.send_message(umo, chains[0])
            except Exception as exc:  # noqa: BLE001
                logger.warning("[analysis] 转发报告到 %s 失败：%r", umo, exc)

    def _extra_targets(self) -> list[str]:
        """解析额外接收方：支持 UMO 或纯群号。"""
        result: list[str] = []
        for item in self._list("report", "extra_recipients"):
            text = item.strip()
            if not text:
                continue
            result.append(text)
        return result

    def _admin_umo(self, event: AstrMessageEvent) -> str:
        """构造管理员私聊的 unified_msg_origin。"""
        admin_ids = self._admin_ids()
        if not admin_ids:
            return ""
        platform_name = event_platform_name(event)
        if not platform_name:
            return ""
        return f"{platform_name}:FriendMessage:{admin_ids[0]}"

    def _admin_ids(self) -> list[str]:
        getter = getattr(self.context, "get_config", None)
        if not callable(getter):
            return []
        try:
            conf = getter()
        except Exception:  # noqa: BLE001
            return []
        ids = as_str_list(get_config(conf, "admins_id", default=[])) if conf is not None else []
        return ids

    def _fallback_preview(self, path: Path, limit: int = 1200) -> str:
        """读取报告文件前若干字符作为文本兜底。"""
        try:
            if path.suffix.lower() in {".md", ".txt"}:
                text = path.read_text(encoding="utf-8", errors="replace")
                return text[:limit]
        except OSError:
            return ""
        return f"报告已保存到：{path}\n（当前平台可能不支持直接发送文件，可到该路径取用。）"

    def _overview_text(self) -> str:
        return (
            "📊 astrbot_plugin_analysis\n"
            "记录各群 bot 调用情况，并按关注点复盘群聊内容。\n\n"
            f"{render_help()}"
        )

    # ==================================================================
    # 生命周期
    # ==================================================================
    async def terminate(self) -> None:
        """插件卸载/重载时落盘剩余记录。"""
        if self._storage_task is not None:
            self._storage_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._storage_task
            self._storage_task = None
        await self.recorder.shutdown()
        self._started = False
        logger.info("[analysis] 已停止，累计写入 %d 条记录", self.recorder.written)
