"""用虚拟磁盘数值验证保护；不填满真实磁盘。"""

from __future__ import annotations

import errno
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from astrbot_plugin_analysis import storage_guard as storage
from astrbot_plugin_analysis.recorder import MessageRecorder
from astrbot_plugin_analysis.report_render import (
    ReportDoc,
    ReportSection,
    render_report,
)
from astrbot_plugin_analysis.storage_guard import (
    MIB,
    StorageCapacityError,
    StorageGuard,
)
from astrbot_plugin_analysis.usage_store import CallRecord, MessageRecord, UsageStore
from helpers import FakeEvent, collect, file_components, make_plugin, run, texts


@pytest.fixture
def disk(monkeypatch):
    state = SimpleNamespace(total=100 * MIB, used=0, free=80 * MIB)
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: state)
    return state


def guard(root):
    result = StorageGuard(root, max_bytes=32 * MIB, min_free_bytes=MIB)
    result.refresh()
    return result


def test_counts_database_wal_reports_exports_and_other_files(tmp_path, disk):
    for name, size in {
        "analysis.sqlite3": 31,
        "analysis.sqlite3-wal": 17,
        "analysis.sqlite3-shm": 11,
        "reports/a.docx": 29,
        "exports/a.jsonl": 23,
        "other": 7,
    }.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"x" * size)
    s = guard(tmp_path).refresh()
    assert (s.total_bytes, s.database_bytes, s.report_bytes, s.export_bytes) == (
        118,
        59,
        29,
        23,
    )


@pytest.mark.parametrize("reason", ["disk", "quota"])
def test_reservation_rejects_before_writing(tmp_path, disk, reason):
    g = guard(tmp_path)
    if reason == "disk":
        disk.free = 2 * MIB
    else:
        g.max_bytes = MIB
    with pytest.raises(StorageCapacityError):
        g.write_artifact(tmp_path / "new", lambda f: f.write(b"x"), max_bytes=2 * MIB)
    assert not (tmp_path / "new").exists()


def test_scan_failure_blocks_without_displaying_zero_usage(tmp_path, disk, monkeypatch):
    g = guard(tmp_path)
    monkeypatch.setattr(g, "_measure", lambda: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(StorageCapacityError):
        g.require()
    assert "暂不可用" in g.describe()
    assert not g.accepting


def test_warning_and_recovery(tmp_path, disk):
    g = guard(tmp_path)
    disk.free = MIB + MIB // 8
    assert g.refresh().state == "warning"
    disk.free = 0
    assert g.refresh().state == "blocked"
    disk.free = 80 * MIB
    assert g.refresh(retry=True).state == "ok"


def test_partial_artifact_removed_and_existing_artifact_preserved(tmp_path, disk):
    g = guard(tmp_path)
    path = tmp_path / "new"

    def overflow(f):
        f.write(b"1234")
        f.write(b"56789")

    with pytest.raises(StorageCapacityError):
        g.write_artifact(path, overflow, max_bytes=8)
    assert not path.exists()
    path.write_bytes(b"old")
    with pytest.raises(FileExistsError):
        g.write_artifact(path, lambda f: f.write(b"new"), max_bytes=8)
    assert path.read_bytes() == b"old"


def test_write_outside_data_directory_rejected(tmp_path, disk):
    root = tmp_path / "data"
    root.mkdir()
    with pytest.raises(StorageCapacityError):
        guard(root).write_artifact(
            tmp_path / "outside", lambda f: f.write(b"x"), max_bytes=10
        )
    assert not (tmp_path / "outside").exists()


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.ENOSPC, "disk full"),
        sqlite3.OperationalError("database or disk is full"),
    ],
)
def test_real_disk_full_pauses_until_explicit_recheck(tmp_path, disk, error):
    g = guard(tmp_path)

    def fail():
        raise error

    with pytest.raises(StorageCapacityError):
        g.run_write(fail)
    assert not g.accepting
    assert g.refresh().state == "blocked"
    assert g.refresh(retry=True).state == "ok"


def test_writes_are_serialized(tmp_path, disk):
    g = guard(tmp_path)
    started, release, second = threading.Event(), threading.Event(), threading.Event()

    def first():
        started.set()
        assert release.wait(5)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(g.run_write, first)
        assert started.wait(5)
        b = pool.submit(g.run_write, second.set)
        try:
            assert not second.wait(0.05)
        finally:
            release.set()
        a.result(timeout=5)
        b.result(timeout=5)
    assert second.is_set()


def test_database_write_paths_all_blocked(tmp_path, disk):
    store = UsageStore(tmp_path / "analysis.sqlite3")
    store.storage_guard = guard(tmp_path)
    disk.free = 0
    operations = [
        lambda: store.insert_messages([MessageRecord(message_id="m", ts=1)]),
        lambda: store.mark_called("p", "m"),
        lambda: store.insert_calls([CallRecord(message_id="m", ts=1)]),
        lambda: store.log_llm(
            task="report",
            provider_id="p",
            model="m",
            prompt_chars=1,
            reply_chars=1,
            ok=True,
            error="",
            duration_ms=1,
            ts=1,
        ),
    ]
    for operation in operations:
        with pytest.raises(StorageCapacityError):
            operation()
    assert store.count_messages(start=0, end=10**12) == 0


def test_queue_retains_failed_batch_is_bounded_and_recovers(tmp_path, disk):
    store = UsageStore(tmp_path / "analysis.sqlite3")
    store.storage_guard = guard(tmp_path)
    recorder = MessageRecorder(store, max_pending=200)
    for i in range(205):
        recorder.enqueue_message(MessageRecord(message_id=str(i), ts=1))
    assert recorder.pending() == 200
    assert recorder.dropped == 5
    disk.free = 0
    assert run(recorder.flush()) == 0
    assert recorder.pending() == 200
    recorder.enqueue_message(MessageRecord(message_id="blocked", ts=1))
    assert recorder.dropped == 6
    disk.free = 80 * MIB
    store.storage_guard.refresh(retry=True)
    assert run(recorder.flush()) == 200
    assert recorder.pending() == 0


def test_shutdown_flushes_all_batches(tmp_path):
    store = UsageStore(tmp_path / "analysis.sqlite3")
    recorder = MessageRecorder(store)
    for i in range(401):
        recorder.enqueue_message(MessageRecord(message_id=str(i), ts=1))
    run(recorder.shutdown())
    assert recorder.pending() == 0
    assert store.count_messages(start=0, end=10**12) == 401


@pytest.mark.parametrize("fmt", ["word", "pdf", "md", "txt"])
def test_all_renderers_obey_real_file_limit(tmp_path, disk, fmt):
    if fmt == "pdf":
        pytest.importorskip("reportlab")
    doc = ReportDoc(
        title="Report", sections=[ReportSection(kind="text", lines=["x" * 1000])]
    )
    path = tmp_path / f"report.{fmt}"
    with pytest.raises(StorageCapacityError):
        guard(tmp_path).write_artifact(
            path, lambda f: render_report(doc, path, fmt, stream=f), max_bytes=8
        )
    assert not path.exists()


def plugin_with_budget(tmp_path):
    return make_plugin(
        tmp_path, config={"storage": {"min_free_mb": 1, "max_total_mb": 32}}
    )


def test_report_rejected_before_model_call_and_status_recovers(tmp_path, disk):
    plugin = plugin_with_budget(tmp_path)
    invoked = []

    async def fake_llm(**kwargs):
        invoked.append(kwargs)
        return "synthetic result"

    plugin.context.llm_generate = fake_llm
    run(plugin.on_group_message(FakeEvent(text="seed")))
    run(plugin.recorder.flush())
    disk.free = 0
    out = run(collect(plugin._dispatch(FakeEvent(), "report", "notify=0")))
    assert not file_components(out)
    assert "存储保护" in "".join(texts(out))
    assert not invoked
    disk.free = 80 * MIB
    out = run(collect(plugin._dispatch(FakeEvent(), "status", "")))
    assert plugin.storage_guard.accepting
    assert "所在磁盘剩余" in "".join(texts(out))


def test_quota_warning_without_disk_pressure(tmp_path, disk):
    g = guard(tmp_path)
    g.max_bytes = MIB
    (tmp_path / "existing").write_bytes(b"x" * (MIB * 81 // 100))
    assert g.refresh().state == "warning"
    assert "额度" in g.refresh().reason or "预警" in g.refresh().reason


def test_transient_database_failure_keeps_queue_for_retry(tmp_path, monkeypatch):
    store = UsageStore(tmp_path / "analysis.sqlite3")
    recorder = MessageRecorder(store)
    recorder.enqueue_message(MessageRecord(message_id="retry", ts=1))
    original = store.insert_messages

    def fail(_):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "insert_messages", fail)
    assert run(recorder.flush()) == 0
    assert recorder.pending() == 1
    monkeypatch.setattr(store, "insert_messages", original)
    assert run(recorder.flush()) == 1
    assert recorder.pending() == 0


def test_export_streams_rows_and_removes_overflow(tmp_path, disk, monkeypatch):
    plugin = plugin_with_budget(tmp_path)
    run(plugin.on_group_message(FakeEvent(text="test export")))
    run(plugin.recorder.flush())
    monkeypatch.setattr(
        plugin.store, "fetch_messages", lambda **_: pytest.fail("must stream")
    )
    out = run(collect(plugin._dispatch(FakeEvent(), "export", "range=today")))
    assert file_components(out)
    original = set(plugin.exports_dir.iterdir())
    monkeypatch.setattr(plugin, "_artifact_limit", lambda: 8)
    out = run(collect(plugin._dispatch(FakeEvent(), "export", "range=today")))
    assert not file_components(out)
    assert set(plugin.exports_dir.iterdir()) == original


def test_plugin_terminates_capacity_monitor(tmp_path, disk):
    plugin = plugin_with_budget(tmp_path)

    async def scenario():
        await plugin.initialize()
        task = plugin._storage_task
        await plugin.terminate()
        assert task.done()
        assert plugin._storage_task is None

    run(scenario())
