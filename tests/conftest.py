"""pytest 配置：注入 AstrBot 桩模块并把插件目录加入 import 路径。"""

from __future__ import annotations

import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = TESTS_DIR.parent
WORKSPACE_DIR = PLUGIN_DIR.parent

if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

import astrbot_stub  # noqa: E402

astrbot_stub.install()
