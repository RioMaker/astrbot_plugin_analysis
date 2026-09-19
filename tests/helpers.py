"""测试辅助：构造事件、上下文与插件实例。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import astrbot_stub  # noqa: F401 - 导入即触发桩模块安装

from astrbot.api.star import Context, StarTools

from astrbot_plugin_analysis import main as plugin_main

# 测试统一使用固定基准时间，避免真实时钟导致相对时间断言漂移
TEST_TS = 1787059800  # 2026-08-18 21:30:00 +08:00


class Result:
    """事件结果的简化实现。"""

    def __init__(self, chain: list[Any], text: str = "") -> None:
        self.chain = chain
        self.text = text


class FakeMessage:
    """AstrBotMessage 的最小实现。"""

    def __init__(
        self,
        *,
        message_id: str,
        group_id: str = "",
        text: str = "",
        chain: list[Any] | None = None,
        sender_id: str = "20001",
        self_id: str = "19999",
        timestamp: int | None = None,
    ) -> None:
        self.type = "group" if group_id else "private"
        self.self_id = self_id
        self.session_id = group_id or sender_id
        self.message_id = message_id
        self.group_id = group_id
        self.message = chain if chain is not None else []
        self.message_str = text
        self.raw_message = {"message_id": message_id}
        self.timestamp = TEST_TS if timestamp is None else timestamp
        self.sender = type("Sender", (), {"user_id": sender_id, "nickname": "测试用户"})()


class FakeEvent:
    """AstrMessageEvent 的最小实现，覆盖插件用到的全部接口。"""

    def __init__(
        self,
        *,
        message_id: str = "m1",
        group_id: str = "123456789",
        text: str = "",
        sender_id: str = "20001",
        sender_name: str = "小明",
        self_id: str = "19999",
        platform_id: str = "aiocqhttp-1",
        platform_name: str = "aiocqhttp",
        is_admin: bool = True,
        timestamp: int | None = None,
        chain: list[Any] | None = None,
        umo: str = "",
        group_name: str = "",
    ) -> None:
        self.message_obj = FakeMessage(
            message_id=message_id,
            group_id=group_id,
            text=text,
            chain=chain,
            sender_id=sender_id,
            self_id=self_id,
            timestamp=timestamp,
        )
        self.message_str = text
        self.unified_msg_origin = umo or f"{platform_name}:GroupMessage:{group_id}"
        self._sender_id = sender_id
        self._sender_name = sender_name
        self._platform_id = platform_id
        self._platform_name = platform_name
        self._admin = is_admin
        self._group_name = group_name or "测试群"
        self._stopped = False
        self._result: Result | None = None

    # --- 事件接口 ---
    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return self._sender_name

    def get_group_id(self) -> str:
        return self.message_obj.group_id

    def get_group_name(self) -> str:
        return self._group_name

    def get_platform_id(self) -> str:
        return self._platform_id

    def get_platform_name(self) -> str:
        return self._platform_name

    def is_admin(self) -> bool:
        return self._admin

    def stop_event(self) -> None:
        self._stopped = True

    def get_result(self) -> Result | None:
        return self._result

    def set_result_text(self, text: str) -> None:
        from astrbot.api.message_components import Plain

        self._result = Result([Plain(text)], text)

    def plain_result(self, text: str) -> Result:
        from astrbot.api.message_components import Plain

        return Result([Plain(text)], text)

    def chain_result(self, chain: list[Any]) -> Result:
        return Result(list(chain))


def make_event(**kwargs: Any) -> FakeEvent:
    """便捷构造事件。"""
    return FakeEvent(**kwargs)


def make_plugin(
    tmp_path: Path,
    *,
    config: dict[str, Any] | None = None,
    llm=None,
    persona_name: str = "",
) -> Any:
    """构造插件实例：数据目录与 StarTools 都指向临时目录。"""
    import shutil
    import tempfile

    root = Path(tempfile.mkdtemp(prefix="analysis-test-", dir=str(tmp_path)))
    StarTools.data_dir = str(root)
    context = Context()
    if persona_name:
        context.persona_manager = type(
            "PM",
            (),
            {"get_default_persona_v3": lambda self: {"name": persona_name}},
        )()
    if llm is not None:
        context.llm_generate = llm  # type: ignore[method-assign]
    plugin = plugin_main.AnalysisPlugin(context, config or {})
    plugin._test_root = root  # type: ignore[attr-defined]
    plugin._test_cleanup = lambda: shutil.rmtree(  # type: ignore[attr-defined]
        root, ignore_errors=True
    )
    return plugin


async def collect(agen: Any) -> list[Any]:
    """把 async generator 收集成列表。"""
    return [item async for item in agen]


def run(coro: Any) -> Any:
    """在独立事件循环里跑一个协程（测试无需 pytest-asyncio）。"""
    import asyncio

    return asyncio.run(coro)


def drain(plugin: Any) -> None:
    """把记录队列里的内容同步落盘，便于断言。"""
    run(plugin.recorder.flush())


def texts(results: list[Any]) -> list[str]:
    """从结果列表里抽取纯文本。"""
    output: list[str] = []
    for item in results:
        text = getattr(item, "text", "")
        if text:
            output.append(str(text))
            continue
        for component in getattr(item, "chain", []) or []:
            if hasattr(component, "text"):
                output.append(str(component.text))
    return output


def file_components(results: list[Any]) -> list[Any]:
    """抽取结果里的文件消息段。"""
    from astrbot.api.message_components import File

    return [
        component
        for item in results
        for component in (getattr(item, "chain", []) or [])
        if isinstance(component, File)
    ]
