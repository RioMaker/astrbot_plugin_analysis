"""插件存储额度与所在文件系统的剩余空间保护。

所有生产写入共用一把线程锁，检查与写入之间预留本次操作的空间。
这是插件级保护，不能替代操作系统配额，也无法控制其他进程的写盘。
"""

from __future__ import annotations

import errno
import os
import shutil
import sqlite3
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from .analysis_utils import human_size

MIB = 1024 * 1024
T = TypeVar("T")


class StorageCapacityError(RuntimeError):
    """本次写入会触及存储保护阈值，或无法确定存储状态。"""


class BoundedWriter:
    """可寻址的二进制文件包装，实际文件长度始终不超过预留大小。"""

    def __init__(self, handle: Any, limit: int) -> None:
        self.handle = handle
        self.limit = limit

    def write(self, data: bytes) -> int:
        if self.handle.tell() + len(data) > self.limit:
            raise StorageCapacityError("生成文件超过单文件大小上限，已取消本次生成")
        return self.handle.write(data)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.handle, name)


@dataclass(frozen=True)
class StorageSnapshot:
    total_bytes: int = 0
    database_bytes: int = 0
    report_bytes: int = 0
    export_bytes: int = 0
    disk_total: int = 0
    disk_free: int = 0
    checked_at: float = 0
    state: str = "unknown"
    reason: str = "尚未检查"


class StorageGuard:
    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int = 1024 * MIB,
        min_free_bytes: int = 2048 * MIB,
        warning_percent: int = 80,
        logger: Any = None,
    ) -> None:
        self.root = root.resolve()
        self.max_bytes = max(MIB, int(max_bytes))
        self.min_free_bytes = max(MIB, int(min_free_bytes))
        self.warning_percent = max(1, min(int(warning_percent), 99))
        self.logger = logger
        self._lock = threading.RLock()
        self._snapshot = StorageSnapshot()
        self._last_notice: tuple[str, str] | None = None
        self._write_error = ""

    @property
    def accepting(self) -> bool:
        """供消息钩子快速判断；后台检查或显式 status 会恢复状态。"""
        return self._snapshot.state in {"ok", "warning"}

    def _measure(self) -> StorageSnapshot:
        totals = {"total": 0, "database": 0, "report": 0, "export": 0}

        def fail(error: OSError) -> None:
            raise error

        for directory, directories, files in os.walk(
            self.root, onerror=fail, followlinks=False
        ):
            # 无法测量链接指向的外部数据时拒绝写入，不能把未知占用当作零。
            for name in [*directories, *files]:
                item = Path(directory) / name
                try:
                    info = item.lstat()
                except FileNotFoundError:
                    continue
                reparse = getattr(info, "st_file_attributes", 0) & getattr(
                    stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
                )
                if stat.S_ISLNK(info.st_mode) or reparse:
                    raise OSError("插件数据目录包含链接，无法安全计算完整占用")
            for name in files:
                item = Path(directory) / name
                try:
                    info = item.stat()
                except FileNotFoundError:
                    # SQLite 连接关闭可删除 WAL/SHM；旧报告也可能刚被保留策略移除。
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                size = info.st_size
                totals["total"] += size
                relative = item.relative_to(self.root)
                if len(relative.parts) == 1 and name in {
                    "analysis.sqlite3",
                    "analysis.sqlite3-wal",
                    "analysis.sqlite3-shm",
                }:
                    totals["database"] += size
                elif relative.parts[0] == "reports":
                    totals["report"] += size
                elif relative.parts[0] == "exports":
                    totals["export"] += size
        disk = shutil.disk_usage(self.root)
        return StorageSnapshot(
            total_bytes=totals["total"],
            database_bytes=totals["database"],
            report_bytes=totals["report"],
            export_bytes=totals["export"],
            disk_total=disk.total,
            disk_free=disk.free,
            checked_at=time.time(),
            state="ok",
            reason="",
        )

    def _publish(self, snapshot: StorageSnapshot) -> StorageSnapshot:
        from dataclasses import replace

        if self._write_error and snapshot.state != "unknown":
            snapshot = replace(snapshot, state="blocked", reason=self._write_error)
        self._snapshot = snapshot
        notice = (snapshot.state, snapshot.reason)
        if notice != self._last_notice:
            previous = self._last_notice
            self._last_notice = notice
            if self.logger is not None and (snapshot.state != "ok" or previous):
                level = "info" if snapshot.state == "ok" else "warning"
                log = getattr(self.logger, level, None)
                if callable(log):
                    log(
                        "[analysis] 存储保护 %s：%s",
                        snapshot.state,
                        snapshot.reason or "空间充足，允许写入",
                    )
        return snapshot

    def refresh(
        self, required_bytes: int = 0, *, retry: bool = False
    ) -> StorageSnapshot:
        from dataclasses import replace

        with self._lock:
            if retry:
                self._write_error = ""
            try:
                snapshot = self._measure()
            except OSError as exc:
                return self._publish(
                    StorageSnapshot(
                        checked_at=time.time(),
                        state="unknown",
                        reason=f"容量检查失败：{type(exc).__name__}，已暂停新增写入",
                    )
                )
            required = max(0, int(required_bytes))
            if snapshot.disk_free - required < self.min_free_bytes:
                snapshot = replace(
                    snapshot, state="blocked", reason="磁盘剩余空间不足以保留安全余量"
                )
            elif snapshot.total_bytes + required > self.max_bytes:
                snapshot = replace(
                    snapshot,
                    state="blocked",
                    reason="插件占用与本次写入预留空间超过额度",
                )
            elif snapshot.total_bytes * 100 >= self.max_bytes * self.warning_percent:
                snapshot = replace(
                    snapshot, state="warning", reason="插件占用已达到预警比例"
                )
            elif snapshot.disk_free < self.min_free_bytes * 1.25:
                snapshot = replace(
                    snapshot, state="warning", reason="磁盘剩余空间接近安全余量"
                )
            return self._publish(snapshot)

    def require(self, required_bytes: int = 0) -> StorageSnapshot:
        snapshot = self.refresh(required_bytes)
        if snapshot.state in {"blocked", "unknown"}:
            raise StorageCapacityError(snapshot.reason)
        return snapshot

    def run_write(self, operation: Callable[[], T], *, reserve_bytes: int = MIB) -> T:
        """串行执行检查与写盘；空间错误触发暂停，定时检查后才允许重试。"""
        with self._lock:
            self.require(reserve_bytes)
            try:
                result = operation()
            except (OSError, sqlite3.Error) as exc:
                code = getattr(exc, "sqlite_errorcode", None)
                disk_full = getattr(exc, "errno", None) in {
                    errno.ENOSPC,
                    getattr(errno, "EDQUOT", -1),
                }
                sqlite_full = code == getattr(sqlite3, "SQLITE_FULL", 13) or (
                    isinstance(exc, sqlite3.OperationalError)
                    and str(exc) == "database or disk is full"
                )
                if disk_full or sqlite_full:
                    self._write_error = "系统拒绝写入（空间或文件系统配额不足）"
                    self.refresh()
                    raise StorageCapacityError(self._write_error) from exc
                raise
            self.refresh()
            return result

    def describe(self) -> str:
        s = self._snapshot
        labels = {
            "ok": "正常",
            "warning": "预警",
            "blocked": "暂停新增写入",
            "unknown": "检测失败，暂停新增写入",
        }
        lines = [
            f"存储保护：{labels[s.state]}",
            f"插件占用：{human_size(s.total_bytes)} / {human_size(self.max_bytes)}",
            f"数据库及 WAL：{human_size(s.database_bytes)}；报告：{human_size(s.report_bytes)}；导出：{human_size(s.export_bytes)}",
            f"所在磁盘剩余：{human_size(s.disk_free)} / {human_size(s.disk_total)}",
            f"磁盘安全余量：{human_size(self.min_free_bytes)}；插件预警：{self.warning_percent}%",
        ]
        if s.reason:
            lines.append(f"原因：{s.reason}")
        if s.state == "unknown":
            return (
                "存储保护：检测失败，暂停新增写入\n" + s.reason + "\n容量数值暂不可用。"
            )
        return "\n".join(lines)

    def write_artifact(
        self, path: Path, writer: Callable[[BoundedWriter], T], *, max_bytes: int
    ) -> T:
        """预留空间后创建新文件；失败仅删除本次创建的残留，不覆盖旧文件。"""
        resolved = path.resolve()
        if self.root not in resolved.parents:
            raise StorageCapacityError("输出路径不在插件数据目录内")

        def write() -> T:
            created = False
            try:
                with path.open("xb") as handle:
                    created = True
                    result = writer(BoundedWriter(handle, max_bytes))
                return result
            except BaseException:
                if created:
                    path.unlink(missing_ok=True)
                raise

        return self.run_write(write, reserve_bytes=max_bytes + MIB)
