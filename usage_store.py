"""SQLite 存储层：群消息原文、bot 调用事件、关键词命中、群档案与 LLM 调用日志。

设计要点：
- 所有写入都走带索引的追加表，避免长事务。
- 读接口按查询自带连接，天然线程安全；异步侧统一用 ``asyncio.to_thread`` 调用。
- 本模块不依赖 AstrBot，便于单元测试直接实例化。
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from typing import Any

from .storage_guard import MIB, StorageGuard


def _guarded_write(method):
    """让消息、调用事件和生成日志使用同一个容量门禁。"""

    @wraps(method)
    def wrapped(self, *args, **kwargs):
        guard = self.storage_guard
        if guard is None:
            return method(self, *args, **kwargs)
        reserve = MIB
        if method.__name__ in {"insert_messages", "insert_calls"}:
            records = args[0] if args else kwargs.get("records", ())
            reserve += sum(
                16384 + len(str(getattr(row, "content", "")).encode("utf-8")) * 8
                for row in records
            )
        elif method.__name__ in {"purge_before", "optimize"}:
            reserve += self.db_size() * 2
        return guard.run_write(
            lambda: method(self, *args, **kwargs), reserve_bytes=reserve
        )

    return wrapped


# 关键词分组：报告与复盘都按这四类归纳
KEYWORD_GROUPS: dict[str, tuple[str, ...]] = {
    "bug": ("bug", "BGU", "报错", "错误", "异常", "崩溃", "闪退", "失败", "没反应"),
    "error_code": (
        "traceback",
        "exception",
        "timeout",
        "refused",
        "500",
        "404",
        "429",
        "error",
        "连接失败",
        "超时",
    ),
    "feedback": (
        "感觉",
        "建议",
        "希望",
        "应该",
        "好像",
        "是不是",
        "为什么",
        "怎么",
        "能不能",
        "帮我",
        "看看",
        "不好用",
        "不行",
        "有问题",
        "崩了",
        "卡住",
        "慢了",
    ),
    "praise": ("好用", "牛", "厉害", "谢谢", "爱你", "太强", "绝了", "赞", "nb", "666"),
}

ROLE_USER = "user"
ROLE_BOT = "bot"

_INDEX_ERROR_MARKERS: tuple[str, ...] = (
    "error",
    "exception",
    "traceback",
    "失败",
    "报错",
    "无响应",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id   TEXT    NOT NULL,
    platform_id  TEXT    NOT NULL DEFAULT '',
    platform_name TEXT   NOT NULL DEFAULT '',
    group_id     TEXT    NOT NULL DEFAULT '',
    group_name   TEXT    NOT NULL DEFAULT '',
    sender_id    TEXT    NOT NULL DEFAULT '',
    sender_name  TEXT    NOT NULL DEFAULT '',
    role         TEXT    NOT NULL DEFAULT 'user',
    content      TEXT    NOT NULL DEFAULT '',
    content_type TEXT    NOT NULL DEFAULT 'text',
    called_bot   INTEGER NOT NULL DEFAULT 0,
    bot_aliases  TEXT    NOT NULL DEFAULT '',
    ts           INTEGER NOT NULL,
    created_at   INTEGER NOT NULL,
    UNIQUE (platform_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages (ts);
CREATE INDEX IF NOT EXISTS idx_messages_group_ts ON messages (group_id, ts);
CREATE INDEX IF NOT EXISTS idx_messages_called ON messages (called_bot, ts);

CREATE TABLE IF NOT EXISTS llm_calls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id  TEXT    NOT NULL DEFAULT '',
    platform_id TEXT    NOT NULL DEFAULT '',
    group_id    TEXT    NOT NULL DEFAULT '',
    sender_id   TEXT    NOT NULL DEFAULT '',
    kind        TEXT    NOT NULL DEFAULT '',
    ts          INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    ok          INTEGER NOT NULL DEFAULT 1,
    detail      TEXT    NOT NULL DEFAULT '',
    UNIQUE (platform_id, message_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_ts ON llm_calls (ts);
CREATE INDEX IF NOT EXISTS idx_llm_calls_group_ts ON llm_calls (group_id, ts);

CREATE TABLE IF NOT EXISTS keyword_hits (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT    NOT NULL DEFAULT '',
    group_id   TEXT    NOT NULL DEFAULT '',
    sender_id  TEXT    NOT NULL DEFAULT '',
    keyword    TEXT    NOT NULL DEFAULT '',
    category   TEXT    NOT NULL DEFAULT '',
    ts         INTEGER NOT NULL,
    UNIQUE (message_id, keyword)
);
CREATE INDEX IF NOT EXISTS idx_keyword_hits_ts ON keyword_hits (ts);
CREATE INDEX IF NOT EXISTS idx_keyword_hits_group ON keyword_hits (group_id, ts);

CREATE TABLE IF NOT EXISTS groups (
    group_id     TEXT NOT NULL,
    platform_id  TEXT NOT NULL DEFAULT '',
    group_name   TEXT NOT NULL DEFAULT '',
    first_seen   INTEGER NOT NULL DEFAULT 0,
    last_seen    INTEGER NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0,
    call_count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (group_id, platform_id)
);

CREATE TABLE IF NOT EXISTS llm_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task        TEXT    NOT NULL DEFAULT '',
    provider_id TEXT    NOT NULL DEFAULT '',
    model       TEXT    NOT NULL DEFAULT '',
    prompt_chars INTEGER NOT NULL DEFAULT 0,
    reply_chars INTEGER NOT NULL DEFAULT 0,
    ok          INTEGER NOT NULL DEFAULT 1,
    error       TEXT    NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    ts          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_logs_ts ON llm_logs (ts);
"""


@dataclass
class MessageRecord:
    """一条待入库的群消息或 bot 回复。"""

    message_id: str
    ts: int
    content: str = ""
    role: str = ROLE_USER
    group_id: str = ""
    group_name: str = ""
    platform_id: str = ""
    platform_name: str = ""
    sender_id: str = ""
    sender_name: str = ""
    content_type: str = "text"
    called_bot: bool = False
    bot_aliases: list[str] = field(default_factory=list)
    keywords: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class CallRecord:
    """一次 bot 调用事件的补充信息。"""

    message_id: str
    ts: int
    kind: str = "llm"
    group_id: str = ""
    platform_id: str = ""
    sender_id: str = ""
    duration_ms: int = 0
    ok: bool = True
    detail: str = ""


def detect_keywords(content: str) -> list[tuple[str, str]]:
    """返回 [(关键词, 分类)]，同一分类内多个关键词命中都会记录。"""
    if not content:
        return []
    lowered = content.lower()
    hits: list[tuple[str, str]] = []
    for category, words in KEYWORD_GROUPS.items():
        for word in words:
            if word.lower() in lowered:
                hits.append((word, category))
    return hits


def looks_like_error(content: str) -> bool:
    """粗略判断一条消息是否像报错，用于报告里的异常样本。"""
    if not content:
        return False
    lowered = content.lower()
    return any(marker in lowered for marker in _INDEX_ERROR_MARKERS)


class UsageStore:
    """群聊使用情况数据库。"""

    def __init__(self, path: Path | str) -> None:
        self.storage_guard: StorageGuard | None = None
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.executescript(SCHEMA_SQL)
            connection.commit()

    # ------------------------------------------------------------------
    # 基础设施
    # ------------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=15.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _normalize_records(self, records: Iterable[MessageRecord]) -> list[MessageRecord]:
        normalized: list[MessageRecord] = []
        for record in records:
            if not record.message_id:
                record.message_id = uuid.uuid4().hex
            normalized.append(record)
        return normalized

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    @_guarded_write
    def insert_messages(self, records: Sequence[MessageRecord]) -> int:
        """批量写入消息，返回实际新增条数（重复消息会被忽略）。"""
        if not records:
            return 0
        rows = self._normalize_records(records)
        inserted = 0
        with closing(self._connect()) as connection:
            with connection:
                before = connection.total_changes
                connection.executemany(
                    """
                    INSERT OR IGNORE INTO messages (
                        message_id, platform_id, platform_name, group_id, group_name,
                        sender_id, sender_name, role, content, content_type,
                        called_bot, bot_aliases, ts, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    [
                        (
                            row.message_id,
                            row.platform_id,
                            row.platform_name,
                            row.group_id,
                            row.group_name,
                            row.sender_id,
                            row.sender_name,
                            row.role,
                            row.content,
                            row.content_type,
                            1 if row.called_bot else 0,
                            ",".join(row.bot_aliases),
                            int(row.ts),
                            int(row.ts),
                        )
                        for row in rows
                    ],
                )
                inserted = connection.total_changes - before

                hit_rows = [
                    (
                        row.message_id,
                        row.group_id,
                        row.sender_id,
                        word,
                        category,
                        int(row.ts),
                    )
                    for row in rows
                    for word, category in row.keywords
                ]
                if hit_rows:
                    connection.executemany(
                        """
                        INSERT OR IGNORE INTO keyword_hits
                            (message_id, group_id, sender_id, keyword, category, ts)
                        VALUES (?,?,?,?,?,?)
                        """,
                        hit_rows,
                    )

                group_rows: dict[tuple[str, str], list[Any]] = {}
                for row in rows:
                    if not row.group_id:
                        continue
                    key = (row.group_id, row.platform_id)
                    current = group_rows.get(key)
                    calls = 1 if row.called_bot else 0
                    if current is None:
                        group_rows[key] = [
                            row.group_id,
                            row.platform_id,
                            row.group_name,
                            int(row.ts),
                            int(row.ts),
                            1,
                            calls,
                        ]
                    else:
                        current[2] = row.group_name or current[2]
                        current[3] = min(current[3], int(row.ts))
                        current[4] = max(current[4], int(row.ts))
                        current[5] += 1
                        current[6] += calls
                if group_rows:
                    connection.executemany(
                        """
                        INSERT INTO groups (
                            group_id, platform_id, group_name,
                            first_seen, last_seen, message_count, call_count
                        ) VALUES (?,?,?,?,?,?,?)
                        ON CONFLICT (group_id, platform_id) DO UPDATE SET
                            group_name = CASE
                                WHEN excluded.group_name <> '' THEN excluded.group_name
                                ELSE groups.group_name END,
                            first_seen = MIN(groups.first_seen, excluded.first_seen),
                            last_seen = MAX(groups.last_seen, excluded.last_seen),
                            message_count = groups.message_count + excluded.message_count,
                            call_count = groups.call_count + excluded.call_count
                        """,
                        list(group_rows.values()),
                    )
        return inserted

    @_guarded_write
    def mark_called(
        self, platform_id: str, message_id: str, aliases: Sequence[str] = ()
    ) -> int:
        """把某条消息标记为“触发了 bot”。"""
        if not message_id:
            return 0
        with closing(self._connect()) as connection:
            with connection:
                cursor = connection.execute(
                    """
                    UPDATE messages
                       SET called_bot = 1,
                           bot_aliases = CASE
                               WHEN ? <> '' THEN ?
                               ELSE bot_aliases END
                     WHERE message_id = ? AND platform_id = ?
                       AND called_bot = 0
                    """,
                    (",".join(aliases), ",".join(aliases), message_id, platform_id),
                )
                changed = cursor.rowcount or 0
                if changed:
                    connection.execute(
                        """
                        UPDATE groups SET call_count = call_count + 1
                         WHERE group_id = (
                             SELECT group_id FROM messages
                              WHERE message_id = ? AND platform_id = ?
                         )
                        """,
                        (message_id, platform_id),
                    )
        return changed

    @_guarded_write
    def insert_calls(self, records: Sequence[CallRecord]) -> int:
        """写入 bot 调用事件（用于统计触发次数与耗时）。"""
        if not records:
            return 0
        with closing(self._connect()) as connection:
            with connection:
                before = connection.total_changes
                connection.executemany(
                    """
                    INSERT OR IGNORE INTO llm_calls (
                        message_id, platform_id, group_id, sender_id,
                        kind, ts, duration_ms, ok, detail
                    ) VALUES (?,?,?,?,?,?,?,?,?)
                    """,
                    [
                        (
                            row.message_id,
                            row.platform_id,
                            row.group_id,
                            row.sender_id,
                            row.kind,
                            int(row.ts),
                            int(row.duration_ms),
                            1 if row.ok else 0,
                            row.detail,
                        )
                        for row in records
                    ],
                )
                return connection.total_changes - before

    @_guarded_write
    def log_llm(
        self,
        *,
        task: str,
        provider_id: str,
        model: str,
        prompt_chars: int,
        reply_chars: int,
        ok: bool,
        error: str,
        duration_ms: int,
        ts: int,
    ) -> None:
        """记录一次插件自身的 LLM 调用，便于排查汇总失败原因。"""
        with closing(self._connect()) as connection:
            with connection:
                connection.execute(
                    """
                    INSERT INTO llm_logs (
                        task, provider_id, model, prompt_chars, reply_chars,
                        ok, error, duration_ms, ts
                    ) VALUES (?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        task,
                        provider_id,
                        model,
                        int(prompt_chars),
                        int(reply_chars),
                        1 if ok else 0,
                        error[:500],
                        int(duration_ms),
                        int(ts),
                    ),
                )

    @_guarded_write
    def purge_before(self, cutoff: int) -> dict[str, int]:
        """清理早于 cutoff 的消息、调用与关键词记录。"""
        removed: dict[str, int] = {}
        with closing(self._connect()) as connection:
            with connection:
                for table, column in (
                    ("keyword_hits", "ts"),
                    ("llm_calls", "ts"),
                    ("messages", "ts"),
                    ("llm_logs", "ts"),
                ):
                    cursor = connection.execute(
                        f"DELETE FROM {table} WHERE {column} < ?",  # noqa: S608 - 表名来自常量
                        (int(cutoff),),
                    )
                    removed[table] = cursor.rowcount or 0
        return removed

    @_guarded_write
    def optimize(self) -> None:
        """回收空间并更新统计信息。"""
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("VACUUM")
            connection.execute("ANALYZE")

    # ------------------------------------------------------------------
    # 读取：维度与总量
    # ------------------------------------------------------------------
    def group_options(self, start: int = 0, end: int = 0) -> list[dict[str, Any]]:
        """列出有数据的群，附带消息量与调用量。"""
        sql = """
            SELECT m.group_id AS group_id,
                   MAX(m.group_name) AS group_name,
                   MAX(m.platform_id) AS platform_id,
                   COUNT(*) AS message_count,
                   SUM(CASE WHEN m.called_bot = 1 THEN 1 ELSE 0 END) AS call_count,
                   SUM(CASE WHEN m.role = 'bot' THEN 1 ELSE 0 END) AS bot_message_count,
                   MIN(m.ts) AS first_ts,
                   MAX(m.ts) AS last_ts
              FROM messages m
             WHERE 1 = 1
        """
        params: list[Any] = []
        if start:
            sql += " AND m.ts >= ?"
            params.append(int(start))
        if end:
            sql += " AND m.ts < ?"
            params.append(int(end))
        sql += " GROUP BY m.group_id ORDER BY message_count DESC"
        with closing(self._connect()) as connection:
            rows = connection.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def group_labels(self, group_ids: Sequence[str] | None = None) -> dict[str, str]:
        """返回 {群号: 群名}。"""
        with closing(self._connect()) as connection:
            if group_ids:
                placeholders = ",".join("?" for _ in group_ids)
                rows = connection.execute(
                    f"SELECT group_id, group_name FROM groups "  # noqa: S608
                    f"WHERE group_id IN ({placeholders})",
                    list(group_ids),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT group_id, group_name FROM groups"
                ).fetchall()
        return {
            str(row["group_id"]): str(row["group_name"] or "")
            for row in rows
        }

    def overview(
        self,
        *,
        start: int,
        end: int,
        group_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """区间总览：总量、调用量、群数、活跃人数、首次/末次时间。"""
        where, params = self._scope(start, end, group_ids)
        sql = f"""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN role = '{ROLE_BOT}' THEN 1 ELSE 0 END) AS bot_total,
                   SUM(CASE WHEN called_bot = 1 THEN 1 ELSE 0 END) AS called_total,
                   COUNT(DISTINCT group_id) AS group_count,
                   COUNT(DISTINCT CASE WHEN role = '{ROLE_USER}'
                                       THEN sender_id END) AS user_count,
                   COUNT(DISTINCT CASE WHEN called_bot = 1
                                       THEN sender_id END) AS caller_count,
                   MIN(ts) AS first_ts,
                   MAX(ts) AS last_ts
              FROM messages
             WHERE {where}
        """  # noqa: S608 - where 由 _scope 生成，仅含占位符
        with closing(self._connect()) as connection:
            row = connection.execute(sql, params).fetchone()
            calls = connection.execute(
                f"""
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END) AS failed,
                       AVG(NULLIF(duration_ms, 0)) AS avg_ms
                  FROM llm_calls
                 WHERE {where}
                """,  # noqa: S608
                params,
            ).fetchone()
        result = dict(row) if row else {}
        result["call_events"] = int((calls or {})["total"] or 0) if calls else 0
        result["failed_calls"] = int((calls or {})["failed"] or 0) if calls else 0
        avg_ms = (calls or {})["avg_ms"] if calls else None
        result["avg_call_ms"] = int(avg_ms) if avg_ms else 0
        counters = (
            "total",
            "bot_total",
            "called_total",
            "group_count",
            "user_count",
            "caller_count",
        )
        for key in counters:
            result[key] = int(result.get(key) or 0)
        return result

    def group_stats(
        self,
        *,
        start: int,
        end: int,
        group_ids: Sequence[str] | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """按群聚合，用于报告明细表。"""
        where, params = self._scope(start, end, group_ids)
        sql = f"""
            SELECT group_id,
                   MAX(group_name) AS group_name,
                   MAX(platform_name) AS platform_name,
                   COUNT(*) AS message_count,
                   SUM(CASE WHEN called_bot = 1 THEN 1 ELSE 0 END) AS call_count,
                   SUM(CASE WHEN role = '{ROLE_BOT}' THEN 1 ELSE 0 END) AS bot_message_count,
                   COUNT(DISTINCT CASE WHEN role = '{ROLE_USER}'
                                       THEN sender_id END) AS user_count,
                   MAX(ts) AS last_ts
              FROM messages
             WHERE {where}
             GROUP BY group_id
             ORDER BY call_count DESC, message_count DESC
             LIMIT ?
        """  # noqa: S608
        with closing(self._connect()) as connection:
            rows = connection.execute(sql, [*params, int(limit)]).fetchall()
        stats = []
        for row in rows:
            item = dict(row)
            item["message_count"] = int(item.get("message_count") or 0)
            item["call_count"] = int(item.get("call_count") or 0)
            item["bot_message_count"] = int(item.get("bot_message_count") or 0)
            item["user_count"] = int(item.get("user_count") or 0)
            item["call_ratio"] = (
                round(item["call_count"] / item["message_count"], 4)
                if item["message_count"]
                else 0.0
            )
            stats.append(item)
        return stats

    def user_stats(
        self,
        *,
        start: int,
        end: int,
        group_ids: Sequence[str] | None = None,
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        """按用户聚合，用于找出最活跃的群友。"""
        where, params = self._scope(start, end, group_ids)
        sql = f"""
            SELECT sender_id,
                   MAX(sender_name) AS sender_name,
                   COUNT(*) AS message_count,
                   SUM(CASE WHEN called_bot = 1 THEN 1 ELSE 0 END) AS call_count
              FROM messages
             WHERE {where} AND role = '{ROLE_USER}' AND sender_id <> ''
             GROUP BY sender_id
             ORDER BY message_count DESC
             LIMIT ?
        """  # noqa: S608
        with closing(self._connect()) as connection:
            rows = connection.execute(sql, [*params, int(limit)]).fetchall()
        return [dict(row) for row in rows]

    def hourly_distribution(
        self,
        *,
        start: int,
        end: int,
        group_ids: Sequence[str] | None = None,
        tz_offset: str = "+8 hours",
    ) -> list[dict[str, Any]]:
        """按小时聚合（本地小时由调用方通过 tz_offset 指定）。"""
        where, params = self._scope(start, end, group_ids)
        sql = f"""
            SELECT CAST(strftime('%H', ts, 'unixepoch', ?) AS INTEGER) AS hour,
                   COUNT(*) AS message_count,
                   SUM(CASE WHEN called_bot = 1 THEN 1 ELSE 0 END) AS call_count
              FROM messages
             WHERE {where}
             GROUP BY hour
             ORDER BY hour
        """  # noqa: S608
        with closing(self._connect()) as connection:
            rows = connection.execute(sql, [tz_offset, *params]).fetchall()
        return [dict(row) for row in rows]

    def daily_distribution(
        self,
        *,
        start: int,
        end: int,
        group_ids: Sequence[str] | None = None,
        tz_offset: str = "+8 hours",
    ) -> list[dict[str, Any]]:
        """按天聚合，用于时间趋势。"""
        where, params = self._scope(start, end, group_ids)
        sql = f"""
            SELECT strftime('%Y-%m-%d', ts, 'unixepoch', ?) AS day,
                   COUNT(*) AS message_count,
                   SUM(CASE WHEN called_bot = 1 THEN 1 ELSE 0 END) AS call_count,
                   COUNT(DISTINCT group_id) AS group_count
              FROM messages
             WHERE {where}
             GROUP BY day
             ORDER BY day
        """  # noqa: S608
        with closing(self._connect()) as connection:
            rows = connection.execute(sql, [tz_offset, *params]).fetchall()
        return [dict(row) for row in rows]

    def keyword_stats(
        self,
        *,
        start: int,
        end: int,
        group_ids: Sequence[str] | None = None,
        limit: int = 40,
    ) -> dict[str, Any]:
        """关键词命中：按分类与关键词汇总，并给出样本消息。"""
        where, params = self._scope(start, end, group_ids, alias="k")
        by_category_sql = f"""
            SELECT category, COUNT(*) AS hits, COUNT(DISTINCT message_id) AS messages
              FROM keyword_hits k
             WHERE {where}
             GROUP BY category
             ORDER BY hits DESC
        """  # noqa: S608
        by_keyword_sql = f"""
            SELECT keyword, category, COUNT(*) AS hits
              FROM keyword_hits k
             WHERE {where}
             GROUP BY keyword, category
             ORDER BY hits DESC
             LIMIT ?
        """  # noqa: S608
        samples_sql = f"""
            SELECT k.keyword AS keyword,
                   k.category AS category,
                   k.ts AS ts,
                   m.group_id AS group_id,
                   m.sender_name AS sender_name,
                   m.content AS content
              FROM keyword_hits k
              JOIN messages m ON m.message_id = k.message_id
             WHERE {where}
             ORDER BY k.ts DESC
             LIMIT ?
        """  # noqa: S608
        with closing(self._connect()) as connection:
            categories = [dict(row) for row in connection.execute(by_category_sql, params)]
            keywords = [
                dict(row) for row in connection.execute(by_keyword_sql, [*params, int(limit)])
            ]
            samples = [
                dict(row) for row in connection.execute(samples_sql, [*params, int(limit)])
            ]
        return {"categories": categories, "keywords": keywords, "samples": samples}

    def content_type_stats(
        self,
        *,
        start: int,
        end: int,
        group_ids: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """消息类型分布，用于判断图片/语音等功能的使用与失败比例。"""
        where, params = self._scope(start, end, group_ids)
        sql = f"""
            SELECT content_type,
                   COUNT(*) AS message_count,
                   SUM(CASE WHEN called_bot = 1 THEN 1 ELSE 0 END) AS call_count
              FROM messages
             WHERE {where} AND role = '{ROLE_USER}'
             GROUP BY content_type
             ORDER BY message_count DESC
        """  # noqa: S608
        with closing(self._connect()) as connection:
            rows = connection.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def alias_stats(
        self,
        *,
        start: int,
        end: int,
        group_ids: Sequence[str] | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """统计点名 bot 时用了哪些称呼。"""
        where, params = self._scope(start, end, group_ids)
        sql = f"""
            SELECT bot_aliases, COUNT(*) AS hits
              FROM messages
             WHERE {where} AND called_bot = 1 AND bot_aliases <> ''
             GROUP BY bot_aliases
             ORDER BY hits DESC
             LIMIT ?
        """  # noqa: S608
        with closing(self._connect()) as connection:
            rows = connection.execute(sql, [*params, int(limit)]).fetchall()
        counter: dict[str, int] = {}
        for row in rows:
            for alias in str(row["bot_aliases"]).split(","):
                alias = alias.strip()
                if alias:
                    counter[alias] = counter.get(alias, 0) + int(row["hits"] or 0)
        return [
            {"alias": alias, "hits": hits}
            for alias, hits in sorted(counter.items(), key=lambda item: -item[1])[:limit]
        ]

    def error_samples(
        self,
        *,
        start: int,
        end: int,
        group_ids: Sequence[str] | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """抓取疑似报错的消息原文，作为复盘的异常证据。"""
        markers = list(_INDEX_ERROR_MARKERS)
        where, params = self._scope(start, end, group_ids)
        clause = " OR ".join("LOWER(content) LIKE ?" for _ in markers)
        sql = f"""
            SELECT ts, group_id, sender_name, content, called_bot
              FROM messages
             WHERE {where} AND role = '{ROLE_USER}' AND ({clause})
             ORDER BY ts DESC
             LIMIT ?
        """  # noqa: S608
        like_params = [f"%{marker}%" for marker in markers]
        with closing(self._connect()) as connection:
            rows = connection.execute(sql, [*params, *like_params, int(limit)]).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # 读取：原文素材
    # ------------------------------------------------------------------
    def fetch_messages(
        self,
        *,
        start: int,
        end: int,
        group_ids: Sequence[str] | None = None,
        limit: int = 200000,
        only_calls: bool = False,
    ) -> list[dict[str, Any]]:
        """按时间升序取出原文，供 LLM 复盘使用。"""
        where, params = self._scope(start, end, group_ids)
        extra = " AND called_bot = 1" if only_calls else ""
        sql = f"""
            SELECT message_id, platform_id, ts, role, group_id, group_name,
                   sender_id, sender_name, content, content_type, called_bot,
                   bot_aliases
              FROM messages
             WHERE {where}{extra}
             ORDER BY ts ASC
             LIMIT ?
        """  # noqa: S608
        with closing(self._connect()) as connection:
            rows = connection.execute(sql, [*params, int(limit)]).fetchall()
        return [dict(row) for row in rows]

    def iter_messages(self, *, start: int, end: int, group_ids=None):
        """按固定批次读取导出数据，避免一次装入几十万条消息。"""
        where, params = self._scope(start, end, group_ids)
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                f"""SELECT message_id, platform_id, ts, role, group_id, group_name,
                           sender_id, sender_name, content, content_type, called_bot, bot_aliases
                      FROM messages WHERE {where} ORDER BY ts ASC, id ASC""",
                params,
            )
            while rows := cursor.fetchmany(200):
                for row in rows:
                    yield dict(row)

    def fetch_recent_messages(
        self,
        *,
        start: int,
        end: int,
        group_ids: Sequence[str] | None = None,
        char_budget: int = 12000,
        only_calls: bool = False,
        around_calls: int = 3,
    ) -> list[dict[str, Any]]:
        """按字符预算取回最近的上下文，保证“群友提问 + bot 回答”成对出现。

        做法：先取最近 N 条（N 逐步放大直到超过预算），再对命中 bot 调用的消息
        向前后各扩展 ``around_calls`` 条，最后去重并按时间排序。
        """
        if char_budget <= 0:
            return []
        probe_limit = 4000
        rows = self._fetch_tail(
            start=start,
            end=end,
            group_ids=group_ids,
            limit=probe_limit,
            only_calls=only_calls,
        )
        if not rows:
            return []
        selected: dict[tuple[str, str], dict[str, Any]] = {}
        total = 0
        for index in range(len(rows) - 1, -1, -1):
            row = rows[index]
            window = [row]
            if row.get("called_bot"):
                low = max(0, index - around_calls)
                high = min(len(rows), index + around_calls + 1)
                window = rows[low:high]
            added = 0
            for item in window:
                key = (str(item.get("platform_id", "")), str(item.get("message_id", "")))
                if key in selected:
                    continue
                selected[key] = item
                added += len(str(item.get("content") or "")) + 32
            total += added
            if total >= char_budget:
                break
        ordered = sorted(selected.values(), key=lambda item: int(item.get("ts") or 0))
        return ordered

    def _fetch_tail(
        self,
        *,
        start: int,
        end: int,
        group_ids: Sequence[str] | None,
        limit: int,
        only_calls: bool,
    ) -> list[dict[str, Any]]:
        where, params = self._scope(start, end, group_ids)
        extra = " AND called_bot = 1" if only_calls else ""
        sql = f"""
            SELECT message_id, platform_id, ts, role, group_id, group_name,
                   sender_id, sender_name, content, content_type, called_bot,
                   bot_aliases
              FROM messages
             WHERE {where}{extra}
             ORDER BY ts DESC
             LIMIT ?
        """  # noqa: S608
        with closing(self._connect()) as connection:
            rows = connection.execute(sql, [*params, int(limit)]).fetchall()
        return [dict(row) for row in reversed(rows)]

    def count_messages(
        self,
        *,
        start: int,
        end: int,
        group_ids: Sequence[str] | None = None,
    ) -> int:
        """区间内消息总数。"""
        where, params = self._scope(start, end, group_ids)
        with closing(self._connect()) as connection:
            row = connection.execute(
                f"SELECT COUNT(*) AS c FROM messages WHERE {where}",  # noqa: S608
                params,
            ).fetchone()
        return int(row["c"] if row else 0)

    def db_size(self) -> int:
        """数据库文件占用字节数（含 WAL）。"""
        total = 0
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.path) + suffix)
            if candidate.exists():
                total += candidate.stat().st_size
        return total

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _scope(
        self,
        start: int,
        end: int,
        group_ids: Sequence[str] | None,
        *,
        alias: str = "",
    ) -> tuple[str, list[Any]]:
        """构造 WHERE 片段与参数；时间区间为左闭右开。"""
        prefix = f"{alias}." if alias else ""
        clauses = [f"{prefix}ts >= ?", f"{prefix}ts < ?"]
        params: list[Any] = [int(start), int(end)]
        cleaned = [str(g).strip() for g in (group_ids or []) if str(g).strip()]
        if cleaned:
            placeholders = ",".join("?" for _ in cleaned)
            clauses.append(f"{prefix}group_id IN ({placeholders})")
            params.extend(cleaned)
        return " AND ".join(clauses), params
