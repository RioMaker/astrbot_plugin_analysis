"""AstrBot 桩模块，供本工作区在没有安装 AstrBot 的环境下运行插件测试。

只实现插件真正用到的最小接口，避免测试依赖完整框架。
"""

from __future__ import annotations

import logging
import sys
import types
from typing import Any

logger = logging.getLogger("astrbot-test")
if not logger.handlers:
    logger.addHandler(logging.NullHandler())


def _module(name: str) -> types.ModuleType:
    module = types.ModuleType(name)
    sys.modules[name] = module
    return module


def install() -> None:
    """把桩模块注册到 sys.modules（重复调用安全）。"""
    if "astrbot" in sys.modules and getattr(sys.modules["astrbot"], "__stub__", False):
        return

    astrbot = _module("astrbot")
    astrbot.__stub__ = True  # type: ignore[attr-defined]
    astrbot.logger = logger

    api = _module("astrbot.api")
    api.logger = logger

    class AstrBotConfig(dict):  # noqa: D101 - 仅用于类型标注
        pass

    class Star:  # noqa: D101
        def __init__(self, context: Any = None, config: Any = None) -> None:
            self.context = context
            self.config = config
            self.name = "stub"

        def __init_subclass__(cls, **kwargs: Any) -> None:
            super().__init_subclass__(**kwargs)

        async def put_kv_data(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def get_kv_data(self, *_args: Any, **_kwargs: Any) -> Any:
            return None

    class StarTools:  # noqa: D101
        data_dir: str = ""

        @staticmethod
        def get_data_dir(name: str) -> str:
            return f"{StarTools.data_dir}/{name}"

    class Context:  # noqa: D101
        def __init__(self) -> None:
            self.sent: list[tuple[str, Any]] = []
            self.config: dict[str, Any] = {
                "admins_id": ["10001"],
                "timezone": "Asia/Shanghai",
            }
            self.persona_manager = PersonaManager()

        async def send_message(self, umo: str, chain: Any) -> None:
            self.sent.append((umo, chain))

        async def get_current_chat_provider_id(self, umo: str = "") -> str:  # noqa: ARG002
            return "provider-current"

        async def llm_generate(self, **_kwargs: Any) -> Any:  # pragma: no cover - 测试会覆盖
            raise AssertionError("测试需要自行注入 llm_generate")

        def get_config(self) -> dict[str, Any]:
            return self.config

    class PersonaManager:  # noqa: D101
        def __init__(self, name: str = "") -> None:
            self._name = name

        def get_default_persona_v3(self) -> dict[str, Any]:
            return {"name": self._name} if self._name else {}

    def register(*_args: Any, **_kwargs: Any):
        def decorator(cls: Any) -> Any:
            return cls

        return decorator

    class _MessageChain(list):  # noqa: D101

        def message(self, text: str) -> "_MessageChain":
            self.append(self._plain(text))
            return self

        @staticmethod
        def _plain(text: str) -> Any:
            module = sys.modules["astrbot.api.message_components"]
            return module.Plain(text)

    star_module = _module("astrbot.api.star")
    star_module.Context = Context
    star_module.Star = Star
    star_module.StarTools = StarTools
    star_module.register = register

    class EventMessageType:  # noqa: D101
        ALL = "all"
        GROUP_MESSAGE = "group"
        PRIVATE_MESSAGE = "private"

    class PermissionType:  # noqa: D101
        ADMIN = "admin"

    class PlatformAdapterType:  # noqa: D101
        ALL = "all"
        AIOCQHTTP = "aiocqhttp"

    def _identity_decorator(*_args: Any, **_kwargs: Any):
        def decorator(func: Any) -> Any:
            return func

        return decorator

    class AstrMessageEvent:  # noqa: D101 - 具体行为由测试子类实现
        pass

    filter_module = _module("astrbot.api.event.filter")
    filter_module.EventMessageType = EventMessageType
    filter_module.PermissionType = PermissionType
    filter_module.PlatformAdapterType = PlatformAdapterType
    filter_module.command = _identity_decorator
    filter_module.command_group = _identity_decorator
    filter_module.permission_type = _identity_decorator
    filter_module.event_message_type = _identity_decorator
    filter_module.platform_adapter_type = _identity_decorator
    filter_module.on_llm_request = _identity_decorator
    filter_module.on_llm_response = _identity_decorator
    filter_module.after_message_sent = _identity_decorator
    filter_module.on_waiting_llm_request = _identity_decorator
    filter_module.on_astrbot_loaded = _identity_decorator
    filter_module.on_decorating_result = _identity_decorator

    event_module = _module("astrbot.api.event")
    event_module.AstrMessageEvent = AstrMessageEvent
    event_module.filter = filter_module
    event_module.MessageChain = _MessageChain

    components_module = _module("astrbot.api.message_components")

    class Plain:  # noqa: D101
        def __init__(self, text: str = "") -> None:
            self.text = text

    class At:  # noqa: D101
        def __init__(self, qq: str = "", name: str = "") -> None:
            self.qq = qq
            self.name = name

    class Image:  # noqa: D101
        def __init__(self, file: str = "", url: str = "") -> None:
            self.file = file
            self.url = url

    class Record:  # noqa: D101
        def __init__(self, file: str = "") -> None:
            self.file = file

    class File:  # noqa: D101
        def __init__(self, file: str = "", name: str = "") -> None:
            self.file = file
            self.name = name

    class Face:  # noqa: D101
        def __init__(self, id: str = "") -> None:
            self.id = id

    components_module.Plain = Plain
    components_module.At = At
    components_module.Image = Image
    components_module.Record = Record
    components_module.File = File
    components_module.Face = Face

    class _MessageChain(list):  # noqa: D101
        def message(self, text: str) -> "_MessageChain":
            self.append(Plain(text))
            return self

    core = _module("astrbot.core")
    core.AstrBotConfig = AstrBotConfig

    utils = _module("astrbot.core.utils")
    path_module = _module("astrbot.core.utils.astrbot_path")

    def get_astrbot_plugin_data_path() -> str:
        return str(StarTools.data_dir)

    path_module.get_astrbot_plugin_data_path = get_astrbot_plugin_data_path
    utils.astrbot_path = path_module

    api.star = star_module
    api.event = event_module
    api.message_components = components_module
    astrbot.api = api
    astrbot.core = core


install()
