from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from typing import Any
from urllib.parse import unquote

from sqlalchemy import event, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from bot.db.models import Base
from bot.db.sqlite_session import SQLiteSafeAsyncSession
from bot.services.resource_health import register_resource_health_provider

log = logging.getLogger(__name__)

_SQLITE_TIMEOUT_SECONDS = 5
_SQLITE_BUSY_TIMEOUT_MS = _SQLITE_TIMEOUT_SECONDS * 1000
#: C3-05：``/healthz`` 的 DB 存活性探测超时。它只跑一条 ``SELECT 1``，短到不会
#: 在高频轮询里放大负载；超时即视为不健康，让 /healthz 返回 503。
_DB_LIVENESS_PROBE_TIMEOUT_SECONDS = 1.0
#: 当前 schema 版本（`PRAGMA user_version`）。每个一次性迁移用自己的历史版本号
#: 作为闸门，**不要**直接拿这个常量去判断"是否需要跑"——否则下次抬版本会把老迁移
#: 再跑一遍（时间戳迁移重跑就是再 +8 小时，属于真实数据损坏）。
_SQLITE_SCHEMA_VERSION = 2
#: v1：message_vectors 的 UTC 时间戳一次性转成本地（Asia/Shanghai）。
_SQLITE_MESSAGE_VECTOR_CLOCK_VERSION = 1
#: v2：F-050 签到/扣分台账 created_at 的 UTC → 本地（Asia/Shanghai）。
_SQLITE_LEDGER_CLOCK_VERSION = 2
_SQLITE_VOTE_BAN_DEDUPE_SQL = (
    "UPDATE vote_ban_sessions AS candidate "
    "SET status = 'cancelled' "
    "WHERE candidate.status IN ('active', 'enforcing') "
    "AND candidate.id <> ("
    "SELECT keeper.id FROM vote_ban_sessions AS keeper "
    "WHERE keeper.group_id = candidate.group_id "
    "AND keeper.target_user_id = candidate.target_user_id "
    "AND keeper.status IN ('active', 'enforcing') "
    "ORDER BY CASE keeper.status WHEN 'enforcing' THEN 0 ELSE 1 END, "
    "keeper.id DESC LIMIT 1"
    ")"
)
_SQLITE_VOTE_BAN_INDEX_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_vote_ban_open_target "
    "ON vote_ban_sessions (group_id, target_user_id) "
    "WHERE status IN ('active', 'enforcing')"
)
#: 配置变更历史的两个索引。``create_all`` 只会给**新建**的表建索引，对已经存在
#: 的表（半发版留下的"有表没索引"）什么都不会做——所以必须由启动路径显式补齐，
#: 否则 revision 唯一约束形同虚设：同一版 revision 能被记进历史两次，审计链就断了
#: （和 ix_vote_ban_open_target 同一类事故）。
_SQLITE_RUNTIME_CONFIG_HISTORY_INDEX_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_runtime_config_history_revision "
    "ON runtime_config_history (revision)",
    "CREATE INDEX IF NOT EXISTS ix_runtime_config_history_updated_at "
    "ON runtime_config_history (updated_at)",
)

#: 永久备忘的群内内容唯一键。``create_memory`` 的查重发生在写锁之外（查重走
#: ``AsyncSession.scalar``，写锁到 ``commit()`` 才获取），所以两个并发同内容
#: POST 都能通过查重、各插一行。查重只留作省一次写锁往返的快路径，唯一索引
#: 才是最终保证。和上面的历史索引同一类事故：``create_all`` 对**已存在**的表
#: 不补索引，必须由启动路径显式补。
_SQLITE_GROUP_PERMANENT_MEMORY_CONTENT_INDEX = (
    "ix_group_permanent_memories_group_content"
)
_SQLITE_GROUP_PERMANENT_MEMORY_CONTENT_INDEX_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS "
    f"{_SQLITE_GROUP_PERMANENT_MEMORY_CONTENT_INDEX} "
    "ON group_permanent_memories (group_id, content)"
)

_SQLITE_ARCHIVE_FTS_TABLE = "group_message_archive_fts"
_SQLITE_ARCHIVE_FTS_TRIGGER_NAMES = (
    "trg_group_message_archive_fts_insert",
    "trg_group_message_archive_fts_delete",
    "trg_group_message_archive_fts_update",
)
_SQLITE_ARCHIVE_EMBEDDING_TRIGGER_NAMES = (
    "trg_group_message_archive_embedding_insert",
    "trg_group_message_archive_embedding_update",
)

#: 第 4 期：``user_facts`` 的 FTS5 影子表（列只有 ``fact_text``，rowid = user_facts.id）
_SQLITE_USER_FACTS_FTS_TABLE = "user_facts_fts"
_SQLITE_USER_FACTS_FTS_TRIGGER_NAMES = (
    "trg_user_facts_fts_insert",
    "trg_user_facts_fts_delete",
    "trg_user_facts_fts_update",
)


def _sqlite_archive_fts_scope_sql(prefix: str) -> str:
    """Return a stable, tokenizer-safe scope token for one archive row."""

    return (
        f"CASE WHEN {prefix}.group_id < 0 "
        f"THEN 'group_n_' || CAST(-{prefix}.group_id AS TEXT) "
        f"ELSE 'group_p_' || CAST({prefix}.group_id AS TEXT) END"
    )


def _restrict_sqlite_file_permissions(path: Path) -> None:
    """Keep the database and WAL sidecars private on POSIX filesystems."""

    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        try:
            if candidate.exists():
                os.chmod(candidate, 0o600)
        except OSError:
            log.warning("Could not restrict SQLite file permissions: %s", candidate)


def _normalize_database_url(url: str) -> tuple[URL, Path | None]:
    """Validate the database URL and return its parsed SQLite path, if any.

    A trailing carriage return in ``DATABASE_URL`` previously created a
    second, perfectly valid SQLite file whose name only differed by an
    invisible character.  Reject control characters before SQLAlchemy or the
    OS can interpret the path, while harmless outer ASCII spaces are trimmed.
    """
    if not isinstance(url, str):
        raise TypeError("database URL must be a string")
    for char in url:
        if ord(char) < 32 or ord(char) == 127:
            raise ValueError(
                f"database URL contains forbidden control character U+{ord(char):04X}"
            )

    normalized = url.strip(" ")
    if not normalized:
        raise ValueError("database URL must not be empty")
    parsed = make_url(normalized)
    if not parsed.drivername.startswith("sqlite"):
        return parsed, None

    database = str(parsed.database or "")
    decoded_database = unquote(database)
    for char in decoded_database:
        if ord(char) < 32 or ord(char) == 127:
            raise ValueError(
                "SQLite database path contains a percent-encoded control character"
            )
    if decoded_database.rstrip() != decoded_database:
        raise ValueError("SQLite database path must not end with whitespace")
    if not database or database == ":memory:" or database.startswith("file:"):
        return parsed, None

    path = Path(database).expanduser()
    # Validation, directory creation, shadow detection and the engine must all
    # refer to the exact same file.  Keeping the original URL here would make
    # ``sqlite:///~/...`` create $HOME directories but open a literal cwd/~/...
    # database instead.
    parsed = parsed.set(database=str(path))
    return parsed, path


def _sqlite_shadow_evidence(path: Path) -> tuple[int, int, int] | None:
    """Return (domain rows, runtime rows, max runtime revision) for a DB."""

    if not path.is_file() or path.stat().st_size <= 0:
        return None
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        if not tables:
            return None
        domain_rows = 0
        for table in tables - {"runtime_config"}:
            quoted = '"' + table.replace('"', '""') + '"'
            domain_rows += max(
                0,
                int(connection.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]),
            )
        runtime_rows = 0
        runtime_revision = 0
        if "runtime_config" in tables:
            runtime_rows, runtime_revision = connection.execute(
                "SELECT COUNT(*), COALESCE(MAX(revision), 0) FROM runtime_config"
            ).fetchone()
        return int(domain_rows), int(runtime_rows), int(runtime_revision)
    finally:
        connection.close()


def _warn_about_sqlite_shadow_paths(path: Path) -> None:
    """Report sibling files whose names collapse to the selected DB name.

    The configured clean path remains usable; only a URL that itself contains
    invisible/control suffixes is rejected.  Operators still get an explicit
    warning about legacy shadow files so they can archive them deliberately.
    """
    parent = path.parent
    try:
        siblings = list(parent.iterdir())
    except OSError:
        return
    target_name = path.name.rstrip(" \t\r\n\v\f\0")
    suspicious: list[Path] = []
    for sibling in siblings:
        if (
            sibling == path
            or sibling.name.rstrip(" \t\r\n\v\f\0") != target_name
        ):
            continue
        try:
            if path.exists() and sibling.samefile(path):
                continue
        except OSError:
            pass
        suspicious.append(sibling)
    if suspicious:
        log.error(
            "Suspicious SQLite shadow database path(s) detected for %s: %s",
            path,
            ", ".join(repr(str(item)) for item in suspicious),
        )
        try:
            clean_evidence = _sqlite_shadow_evidence(path)
            dangerous: list[Path] = []
            for item in suspicious:
                if not item.is_file() or item.stat().st_size <= 0:
                    continue
                try:
                    shadow_evidence = _sqlite_shadow_evidence(item)
                except (OSError, sqlite3.DatabaseError):
                    # A non-empty collapsed sibling which is not a readable DB
                    # is still ambiguous and must be handled explicitly.
                    dangerous.append(item)
                    continue
                if shadow_evidence is None:
                    continue
                shadow_domain, shadow_runtime_rows, shadow_revision = shadow_evidence
                if clean_evidence is None:
                    dangerous.append(item)
                    continue
                clean_domain, clean_runtime_rows, clean_revision = clean_evidence
                # Never use mtimes to guess which database is real.  User data
                # in the shadow is always ambiguous.  An otherwise-empty legacy
                # bootstrap DB is only harmless when the selected DB has actual
                # domain data and a strictly newer runtime configuration.
                if (
                    shadow_domain > 0
                    or clean_domain == 0
                    or (
                        shadow_runtime_rows > 0
                        and (
                            clean_runtime_rows == 0
                            or shadow_revision >= clean_revision
                        )
                    )
                ):
                    dangerous.append(item)
        except (OSError, sqlite3.DatabaseError):
            dangerous = suspicious
        if dangerous:
            raise RuntimeError(
                "Refusing to start with an ambiguous SQLite shadow database; "
                "archive or explicitly migrate: "
                + ", ".join(repr(str(item)) for item in dangerous)
            )


async def _sqlite_table_columns(conn, table: str) -> set[str]:
    result = await conn.execute(text(f"PRAGMA table_info({table})"))
    return {str(row[1]) for row in result.fetchall()}


async def _sqlite_table_exists(conn, table: str) -> bool:
    result = await conn.execute(
        text(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name=:table LIMIT 1"
        ),
        {"table": table},
    )
    return result.first() is not None


async def _sqlite_ensure_column(conn, table: str, column: str, column_def_sql: str) -> bool:
    columns = await _sqlite_table_columns(conn, table)
    if column in columns:
        return False
    await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column_def_sql}"))
    log.info("Migrated: added %s.%s", table, column)
    return True


#: 归档内容版本触发器：任何**修改正文或删除**都必须让计数 +1，插入不动。
#:
#: 放在数据库层（而不是只在 Python 写入路径里 +1）是因为"原地编辑"可能来自任何
#: 连接：批量 upsert、ORM fallback、维护脚本、甚至人工 SQL。COUNT 口径看不见原地编辑，
#: 只有写路径全覆盖的计数器才能低成本、无遗漏地回答"摘要覆盖的原文还是原样吗"。
_SQLITE_ARCHIVE_REVISION_TRIGGERS = (
    """
    CREATE TRIGGER IF NOT EXISTS trg_archive_revision_on_update
    AFTER UPDATE ON group_message_archive
    FOR EACH ROW
    WHEN OLD.content IS NOT NEW.content OR OLD.raw_text IS NOT NEW.raw_text
    BEGIN
        INSERT INTO group_archive_state (group_id, content_revision, updated_at)
        VALUES (OLD.group_id, 1, CURRENT_TIMESTAMP)
        ON CONFLICT(group_id) DO UPDATE SET
            content_revision = content_revision + 1,
            updated_at = CURRENT_TIMESTAMP;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_archive_revision_on_delete
    AFTER DELETE ON group_message_archive
    FOR EACH ROW
    BEGIN
        INSERT INTO group_archive_state (group_id, content_revision, updated_at)
        VALUES (OLD.group_id, 1, CURRENT_TIMESTAMP)
        ON CONFLICT(group_id) DO UPDATE SET
            content_revision = content_revision + 1,
            updated_at = CURRENT_TIMESTAMP;
    END
    """,
)


async def _sqlite_install_archive_revision_triggers(conn) -> None:
    """安装/刷新归档内容版本触发器（幂等；老库冷启动也会执行）。"""

    for statement in _SQLITE_ARCHIVE_REVISION_TRIGGERS:
        await conn.execute(text(statement))


async def _sqlite_get_user_version(conn) -> int:
    result = await conn.execute(text("PRAGMA user_version"))
    row = result.first()
    return int(row[0] or 0) if row else 0


async def _sqlite_set_user_version(conn, version: int) -> None:
    await conn.execute(text(f"PRAGMA user_version = {int(version)}"))


async def _sqlite_has_unique_index(
    conn,
    table: str,
    columns: tuple[str, ...],
) -> bool:
    quoted_table = '"' + table.replace('"', '""') + '"'
    for index_row in (
        await conn.execute(text(f"PRAGMA index_list({quoted_table})"))
    ).all():
        if not bool(index_row[2]):
            continue
        index_name = str(index_row[1] or "")
        quoted_index = '"' + index_name.replace('"', '""') + '"'
        actual_columns = tuple(
            str(row[2] or "")
            for row in (
                await conn.execute(text(f"PRAGMA index_info({quoted_index})"))
            ).all()
        )
        if actual_columns == columns:
            return True
    return False


async def _sqlite_named_index_matches(
    conn,
    *,
    table: str,
    name: str,
    columns: tuple[str, ...],
    unique: bool,
) -> bool:
    quoted_table = '"' + table.replace('"', '""') + '"'
    for index_row in (
        await conn.execute(text(f"PRAGMA index_list({quoted_table})"))
    ).all():
        if str(index_row[1] or "") != name:
            continue
        if bool(index_row[2]) != bool(unique):
            return False
        quoted_index = '"' + name.replace('"', '""') + '"'
        actual_columns = tuple(
            str(row[2] or "")
            for row in (
                await conn.execute(text(f"PRAGMA index_info({quoted_index})"))
            ).all()
        )
        return actual_columns == columns
    return False


async def _sqlite_migrate_violation_rule_fk(conn) -> bool:
    """Canonicalize violation FKs and durable moderation idempotency fields."""
    columns = await _sqlite_table_columns(conn, "violations")
    if not columns:
        return False

    changed = False
    changed |= await _sqlite_ensure_column(
        conn,
        "violations",
        "source_message_id",
        "source_message_id BIGINT",
    )
    changed |= await _sqlite_ensure_column(
        conn,
        "violations",
        "warning_count",
        "warning_count INTEGER",
    )
    changed |= await _sqlite_ensure_column(
        conn,
        "violations",
        "ban_enforced",
        "ban_enforced BOOLEAN",
    )
    changed |= await _sqlite_ensure_column(
        conn,
        "violations",
        "notice_sent_at",
        "notice_sent_at DATETIME",
    )
    changed |= await _sqlite_ensure_column(
        conn,
        "violations",
        "confidence",
        "confidence FLOAT",
    )
    changed |= await _sqlite_ensure_column(
        conn,
        "violations",
        "verdict_reason",
        "verdict_reason VARCHAR(120) DEFAULT ''",
    )
    # 人工复核（证据投递频道 + 人工放行/收回）：新增列必须与老库平滑升级，
    # 照 confidence/verdict_reason 同一套 _sqlite_ensure_column 机制加，幂等可重复。
    changed |= await _sqlite_ensure_column(
        conn,
        "violations",
        "log_channel_message_id",
        "log_channel_message_id BIGINT",
    )
    changed |= await _sqlite_ensure_column(
        conn,
        "violations",
        "review_state",
        "review_state VARCHAR(16) DEFAULT 'none'",
    )
    changed |= await _sqlite_ensure_column(
        conn,
        "violations",
        "reviewed_by",
        "reviewed_by BIGINT",
    )
    changed |= await _sqlite_ensure_column(
        conn,
        "violations",
        "reviewed_at",
        "reviewed_at DATETIME",
    )
    # 双击确认状态机（「人工放行 / 确认封禁」必须按两次）：pending_action 存
    # "rel"/"ban"，pending_at 存第一次点击时间。同样用 _sqlite_ensure_column，
    # 幂等、可重复执行，老库平滑升级。
    changed |= await _sqlite_ensure_column(
        conn,
        "violations",
        "pending_action",
        "pending_action VARCHAR(16)",
    )
    changed |= await _sqlite_ensure_column(
        conn,
        "violations",
        "pending_at",
        "pending_at DATETIME",
    )
    columns = await _sqlite_table_columns(conn, "violations")

    orphan_result = await conn.execute(
        text(
            "UPDATE violations SET rule_id = NULL "
            "WHERE rule_id IS NOT NULL AND NOT EXISTS ("
            "SELECT 1 FROM moderation_rules WHERE moderation_rules.id = violations.rule_id"
            ")"
        )
    )
    repaired = max(0, int(orphan_result.rowcount or 0))
    rule_fk_is_canonical = any(
        str(row[2] or "") == "moderation_rules"
        and str(row[3] or "") == "rule_id"
        and str(row[4] or "") == "id"
        and str(row[6] or "").upper() == "SET NULL"
        for row in (await conn.execute(text("PRAGMA foreign_key_list(violations)"))).all()
    )
    if rule_fk_is_canonical:
        if repaired:
            log.warning("Migrated: cleared %d orphan violation rule reference(s)", repaired)
        # A partially deployed build could have written duplicate source ids
        # before the unique index existed. Preserve every historical row while
        # retaining the oldest row as the canonical durable event.
        dedupe = await conn.execute(
            text(
                "UPDATE violations AS duplicate SET source_message_id = NULL "
                "WHERE source_message_id IS NOT NULL AND id <> ("
                "SELECT MIN(canonical.id) FROM violations AS canonical "
                "WHERE canonical.group_id = duplicate.group_id "
                "AND canonical.source_message_id = duplicate.source_message_id)"
            )
        )
        deduped = max(0, int(dedupe.rowcount or 0))
        index_is_canonical = await _sqlite_named_index_matches(
            conn,
            table="violations",
            name="ix_violations_group_source_message",
            columns=("group_id", "source_message_id"),
            unique=True,
        )
        if not index_is_canonical:
            await conn.execute(
                text("DROP INDEX IF EXISTS ix_violations_group_source_message")
            )
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX ix_violations_group_source_message "
                    "ON violations (group_id, source_message_id)"
                )
            )
            changed = True
        if deduped:
            log.warning(
                "Migrated: detached idempotency keys from %d duplicate violation row(s)",
                deduped,
            )
        return bool(changed or repaired or deduped)

    dedupe = await conn.execute(
        text(
            "UPDATE violations AS duplicate SET source_message_id = NULL "
            "WHERE source_message_id IS NOT NULL AND id <> ("
            "SELECT MIN(canonical.id) FROM violations AS canonical "
            "WHERE canonical.group_id = duplicate.group_id "
            "AND canonical.source_message_id = duplicate.source_message_id)"
        )
    )
    deduped = max(0, int(dedupe.rowcount or 0))
    if deduped:
        log.warning(
            "Migrated: detached idempotency keys from %d duplicate violation row(s)",
            deduped,
        )

    await conn.execute(text("DROP TABLE IF EXISTS violations_fk_migration"))
    await conn.execute(
        text(
            "CREATE TABLE violations_fk_migration ("
            "id INTEGER NOT NULL PRIMARY KEY, "
            "group_id BIGINT NOT NULL, "
            "user_id BIGINT NOT NULL, "
            "rule_id INTEGER, "
            "message_text TEXT NOT NULL DEFAULT '', "
            "action_taken VARCHAR(32) NOT NULL DEFAULT 'warn', "
            "source_message_id BIGINT, "
            "warning_count INTEGER, "
            "ban_enforced BOOLEAN, "
            "notice_sent_at DATETIME, "
            "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
            "FOREIGN KEY(group_id) REFERENCES groups(id), "
            "FOREIGN KEY(rule_id) REFERENCES moderation_rules(id) ON DELETE SET NULL"
            ")"
        )
    )
    await conn.execute(
        text(
            "INSERT INTO violations_fk_migration "
            "(id, group_id, user_id, rule_id, message_text, action_taken, "
            "source_message_id, warning_count, ban_enforced, notice_sent_at, created_at) "
            "SELECT id, group_id, user_id, rule_id, message_text, action_taken, "
            "source_message_id, warning_count, ban_enforced, notice_sent_at, created_at "
            "FROM violations"
        )
    )
    await conn.execute(text("DROP TABLE violations"))
    await conn.execute(
        text("ALTER TABLE violations_fk_migration RENAME TO violations")
    )
    await conn.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_violations_group_source_message "
            "ON violations (group_id, source_message_id)"
        )
    )
    log.info(
        "Migrated: violations.rule_id now uses ON DELETE SET NULL%s",
        f"; cleared {repaired} orphan reference(s)" if repaired else "",
    )
    return True


async def _sqlite_migrate_moderation_replay(conn) -> bool:
    """审核回放三张表的列/索引对齐（幂等，可重复执行）。

    和 ``_sqlite_migrate_violation_rule_fk`` 同一套做法：新库由 ``create_all``
    直接建全，老库（已经建过同名的中间版本表）在这里补列 + 补索引。老库根本
    没有这三张表时直接返回 —— ``create_all`` 会建好，轮不到这里补。
    """
    changed = False
    columns_by_table = {
        "moderation_replay_samples": (
            ("source_kind", "source_kind VARCHAR(24) NOT NULL DEFAULT 'manual'"),
            ("source_violation_id", "source_violation_id INTEGER"),
            ("redacted_text", "redacted_text TEXT NOT NULL DEFAULT ''"),
            ("redacted_context", "redacted_context TEXT NOT NULL DEFAULT ''"),
            ("gold_label", "gold_label VARCHAR(16)"),
            ("label_source", "label_source VARCHAR(24) NOT NULL DEFAULT ''"),
            # --- 人工金标（见 ModerationReplaySample 的 docstring） ---
            ("label_state", "label_state VARCHAR(16) NOT NULL DEFAULT 'unlabelled'"),
            ("label_reviewed_by", "label_reviewed_by BIGINT NOT NULL DEFAULT 0"),
            ("label_reviewed_at", "label_reviewed_at DATETIME"),
            ("provenance", "provenance JSON NOT NULL DEFAULT '{}'"),
            ("created_by", "created_by BIGINT NOT NULL DEFAULT 0"),
            ("created_at", "created_at DATETIME"),
            ("expires_at", "expires_at DATETIME"),
        ),
        "moderation_replay_runs": (
            ("baseline_version", "baseline_version VARCHAR(64) NOT NULL DEFAULT ''"),
            ("baseline_digest", "baseline_digest VARCHAR(64) NOT NULL DEFAULT ''"),
            ("baseline_snapshot", "baseline_snapshot JSON NOT NULL DEFAULT '{}'"),
            ("candidate_version", "candidate_version VARCHAR(64) NOT NULL DEFAULT ''"),
            ("candidate_digest", "candidate_digest VARCHAR(64) NOT NULL DEFAULT ''"),
            ("candidate_rules", "candidate_rules JSON NOT NULL DEFAULT '[]'"),
            ("candidate_prompt", "candidate_prompt TEXT NOT NULL DEFAULT ''"),
            ("status", "status VARCHAR(16) NOT NULL DEFAULT 'queued'"),
            ("stats", "stats JSON NOT NULL DEFAULT '{}'"),
            ("error", "error TEXT NOT NULL DEFAULT ''"),
            ("created_by", "created_by BIGINT NOT NULL DEFAULT 0"),
            ("created_at", "created_at DATETIME"),
            ("started_at", "started_at DATETIME"),
            ("finished_at", "finished_at DATETIME"),
            ("idempotency_key", "idempotency_key VARCHAR(64) NOT NULL DEFAULT ''"),
            # --- 模型绑定 + 租约 + 取消（回放的执行模型） ---
            ("model_binding", "model_binding JSON NOT NULL DEFAULT '{}'"),
            ("model_digest", "model_digest VARCHAR(64) NOT NULL DEFAULT ''"),
            ("fidelity", "fidelity JSON NOT NULL DEFAULT '{}'"),
            ("cancel_requested", "cancel_requested BOOLEAN NOT NULL DEFAULT 0"),
            ("lease_owner", "lease_owner VARCHAR(64) NOT NULL DEFAULT ''"),
            ("lease_expires_at", "lease_expires_at DATETIME"),
            ("attempt", "attempt INTEGER NOT NULL DEFAULT 0"),
        ),
        "moderation_replay_label_audits": (
            ("sample_id", "sample_id INTEGER NOT NULL DEFAULT 0"),
            ("group_id", "group_id BIGINT NOT NULL DEFAULT 0"),
            ("previous_label", "previous_label VARCHAR(16)"),
            ("new_label", "new_label VARCHAR(16)"),
            ("action", "action VARCHAR(24) NOT NULL DEFAULT ''"),
            ("actor_id", "actor_id BIGINT NOT NULL DEFAULT 0"),
            ("changed_at", "changed_at DATETIME"),
        ),
        "moderation_replay_results": (
            ("run_id", "run_id INTEGER NOT NULL DEFAULT 0"),
            ("group_id", "group_id BIGINT NOT NULL DEFAULT 0"),
            ("sample_id", "sample_id INTEGER NOT NULL DEFAULT 0"),
            ("baseline_verdict", "baseline_verdict VARCHAR(16) NOT NULL DEFAULT ''"),
            ("baseline_conclusive", "baseline_conclusive BOOLEAN NOT NULL DEFAULT 0"),
            ("baseline_confidence", "baseline_confidence FLOAT"),
            (
                "baseline_match_source",
                "baseline_match_source VARCHAR(24) NOT NULL DEFAULT ''",
            ),
            ("baseline_latency_ms", "baseline_latency_ms INTEGER"),
            ("baseline_error", "baseline_error VARCHAR(32) NOT NULL DEFAULT ''"),
            ("baseline_usage", "baseline_usage JSON NOT NULL DEFAULT '{}'"),
            ("candidate_verdict", "candidate_verdict VARCHAR(16) NOT NULL DEFAULT ''"),
            (
                "candidate_conclusive",
                "candidate_conclusive BOOLEAN NOT NULL DEFAULT 0",
            ),
            ("candidate_confidence", "candidate_confidence FLOAT"),
            (
                "candidate_match_source",
                "candidate_match_source VARCHAR(24) NOT NULL DEFAULT ''",
            ),
            ("candidate_latency_ms", "candidate_latency_ms INTEGER"),
            ("candidate_error", "candidate_error VARCHAR(32) NOT NULL DEFAULT ''"),
            ("candidate_usage", "candidate_usage JSON NOT NULL DEFAULT '{}'"),
            ("changed", "changed BOOLEAN NOT NULL DEFAULT 0"),
        ),
    }
    for table, columns in columns_by_table.items():
        if not await _sqlite_table_exists(conn, table):
            continue
        for column, column_def in columns:
            changed |= await _sqlite_ensure_column(conn, table, column, column_def)
    for index_sql in (
        "CREATE INDEX IF NOT EXISTS ix_moderation_replay_samples_group_created "
        "ON moderation_replay_samples (group_id, created_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS "
        "ix_moderation_replay_samples_group_violation "
        "ON moderation_replay_samples (group_id, source_violation_id)",
        "CREATE INDEX IF NOT EXISTS ix_moderation_replay_samples_expires_at "
        "ON moderation_replay_samples (expires_at)",
        "CREATE INDEX IF NOT EXISTS ix_moderation_replay_samples_label_state "
        "ON moderation_replay_samples (group_id, label_state)",
        "CREATE INDEX IF NOT EXISTS ix_moderation_replay_runs_group_created "
        "ON moderation_replay_runs (group_id, created_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_moderation_replay_runs_idempotency_key "
        "ON moderation_replay_runs (idempotency_key)",
        # 租约接管的扫描路径只看 running，按租到期时间找可接管的行。
        "CREATE INDEX IF NOT EXISTS ix_moderation_replay_runs_lease "
        "ON moderation_replay_runs (status, lease_expires_at)",
        "CREATE INDEX IF NOT EXISTS ix_moderation_replay_results_run_sample "
        "ON moderation_replay_results (run_id, sample_id)",
        "CREATE INDEX IF NOT EXISTS ix_moderation_replay_results_group_run "
        "ON moderation_replay_results (group_id, run_id)",
        "CREATE INDEX IF NOT EXISTS ix_moderation_replay_label_audits_sample "
        "ON moderation_replay_label_audits (sample_id, changed_at)",
        "CREATE INDEX IF NOT EXISTS ix_moderation_replay_label_audits_group "
        "ON moderation_replay_label_audits (group_id, changed_at)",
    ):
        await conn.execute(text(index_sql))
    changed |= await _sqlite_downgrade_machine_derived_gold_labels(conn)
    return changed


#: 老版本把**机器信号**当金标写进去的 ``label_source`` 取值（逐字对应旧代码）。
#: 命中这些值的行一律降级回无标注，机器信号搬进 ``provenance``。
_MACHINE_DERIVED_LABEL_SOURCES = ("high_confidence_hit", "admin_release")


async def _sqlite_downgrade_machine_derived_gold_labels(conn) -> bool:
    """把机器派生的"金标"降级回无标注，信号搬进 ``provenance``。

    为什么必须做（而且是启动时做，不是"以后导入时注意"）：已经落库的行**已经**
    在过去的报告里冒充过答案键了。留着它们，下一次回放照样会把机器输出当金标算
    FP/FN —— 而且**没有任何人看得出来**，因为字段名还叫 ``gold_label``。

    只降级**机器派生**的两类：``high_confidence_hit``（纯置信度阈值）与
    ``admin_release``（"人工放行"多数时候确实是误伤，但也可能是刻意宽免，
    不能静默等同于"确认误判"）。``admin_ban`` 是管理员在证据卡上按过
    "确认封禁 · 判定准确" 的**显式确认**，保留为金标（仍可被管理员修正）。
    """

    if not await _sqlite_table_exists(conn, "moderation_replay_samples"):
        return False
    columns = await _sqlite_table_columns(conn, "moderation_replay_samples")
    if not {"label_state", "provenance"} <= columns:
        return False
    placeholders = ", ".join(
        f":src{index}" for index, _ in enumerate(_MACHINE_DERIVED_LABEL_SOURCES)
    )
    params: dict[str, Any] = {
        f"src{index}": value
        for index, value in enumerate(_MACHINE_DERIVED_LABEL_SOURCES)
    }
    result = await conn.execute(
        text(
            "UPDATE moderation_replay_samples "
            "SET gold_label = NULL, "
            "label_state = 'unlabelled', "
            "label_source = '', "
            "label_reviewed_by = 0, "
            "label_reviewed_at = NULL, "
            "provenance = json_patch("
            "  COALESCE(json(provenance), json('{}')), "
            "  json_object("
            "    'relabelled_by_migration', 1, "
            "    'previous_machine_label_source', label_source, "
            "    'previous_machine_label', gold_label"
            "  )"
            ") "
            f"WHERE label_source IN ({placeholders})"
        ),
        params,
    )
    downgraded = int(result.rowcount or 0)
    if downgraded:
        log.warning(
            "Migrated: downgraded %d machine-derived replay gold labels to unlabelled",
            downgraded,
        )
    # 紧接着**回填**人工确认过的那些：``label_state`` 是后加的列，老库里它们带
    # ``gold_label`` 但 ``label_state`` 还是建列时的默认值 ``'unlabelled'``。
    # 不回填的话，一升级就把这些**真人金标**当成无标注 —— 那是另一种（更隐蔽的）
    # 把金标丢掉的事故。放在降级**之后**，所以刚被清掉的那批不会被回填回来。
    backfilled = await conn.execute(
        text(
            "UPDATE moderation_replay_samples "
            "SET label_state = 'labelled' "
            "WHERE gold_label IS NOT NULL "
            "AND (label_state IS NULL OR label_state = '' OR label_state = 'unlabelled')"
        )
    )
    relabelled = int(backfilled.rowcount or 0)
    if relabelled:
        log.info("Migrated: marked %d replay samples as labelled", relabelled)
    return bool(downgraded or relabelled)


async def _sqlite_migrate_profile_screen_scope(conn) -> bool:
    """Move the profile-screen cache from user-only to group/user scope.

    Legacy hashes cannot be assigned safely to a group because the hash embeds
    that group's rules.  They are deliberately invalidated so each member is
    screened once under the correct policy after upgrade.
    """
    result = await conn.execute(text("PRAGMA table_info(user_profile_screens)"))
    rows = result.fetchall()
    if not rows:
        return False
    columns = {str(row[1]) for row in rows}
    primary_key = {
        str(row[1]): int(row[5] or 0)
        for row in rows
        if int(row[5] or 0) > 0
    }
    not_null_columns = {str(row[1]) for row in rows if bool(row[3])}
    if (
        columns >= {"group_id", "user_id", "profile_hash", "checked_at"}
        and primary_key == {"group_id": 1, "user_id": 2}
        and {"group_id", "user_id", "profile_hash", "checked_at"}
        <= not_null_columns
    ):
        return False

    count_result = await conn.execute(text("SELECT COUNT(*) FROM user_profile_screens"))
    old_count = int(count_result.scalar_one() or 0)
    await conn.execute(text("DROP TABLE IF EXISTS user_profile_screens_group_scoped"))
    await conn.execute(
        text(
            "CREATE TABLE user_profile_screens_group_scoped ("
            "group_id BIGINT NOT NULL, "
            "user_id BIGINT NOT NULL, "
            "profile_hash VARCHAR(64) NOT NULL DEFAULT '', "
            "checked_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, "
            "PRIMARY KEY (group_id, user_id)"
            ")"
        )
    )
    if "group_id" in columns:
        profile_hash_expr = (
            "COALESCE(profile_hash, '')" if "profile_hash" in columns else "''"
        )
        checked_at_expr = (
            "COALESCE(checked_at, CURRENT_TIMESTAMP)"
            if "checked_at" in columns
            else "CURRENT_TIMESTAMP"
        )
        await conn.execute(
            text(
                "INSERT OR REPLACE INTO user_profile_screens_group_scoped "
                "(group_id, user_id, profile_hash, checked_at) "
                f"SELECT group_id, user_id, {profile_hash_expr}, {checked_at_expr} "
                "FROM user_profile_screens "
                "WHERE group_id IS NOT NULL AND user_id IS NOT NULL"
            )
        )
    await conn.execute(text("DROP TABLE user_profile_screens"))
    await conn.execute(
        text(
            "ALTER TABLE user_profile_screens_group_scoped "
            "RENAME TO user_profile_screens"
        )
    )
    log.info(
        "Migrated: profile-screen cache is group scoped; invalidated %d legacy row(s)",
        old_count if "group_id" not in columns else 0,
    )
    return True


async def _sqlite_repair_missing_group_parents(conn) -> int:
    """Preserve legacy child rows by creating minimal missing group parents."""
    repaired = 0
    tables = (
        await conn.execute(
            text(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        )
    ).scalars().all()
    for raw_table in tables:
        table = str(raw_table or "")
        if not table or table == "groups":
            continue
        quoted_table = '"' + table.replace('"', '""') + '"'
        foreign_keys = (
            await conn.execute(text(f"PRAGMA foreign_key_list({quoted_table})"))
        ).all()
        for foreign_key in foreign_keys:
            parent_table = str(foreign_key[2] or "")
            child_column = str(foreign_key[3] or "")
            parent_column = str(foreign_key[4] or "id")
            if parent_table != "groups" or parent_column not in {"", "id"}:
                continue
            if not child_column:
                continue
            quoted_column = '"' + child_column.replace('"', '""') + '"'
            result = await conn.execute(
                text(
                    "INSERT OR IGNORE INTO groups (id, title, settings) "
                    f"SELECT DISTINCT child.{quoted_column}, '', '{{}}' "
                    f"FROM {quoted_table} AS child "
                    f"LEFT JOIN groups ON groups.id = child.{quoted_column} "
                    f"WHERE child.{quoted_column} IS NOT NULL AND groups.id IS NULL"
                )
            )
            repaired += max(0, int(result.rowcount or 0))
    if repaired:
        log.warning(
            "Migrated: created %d missing group parent row(s) for legacy data",
            repaired,
        )
    return repaired


async def _sqlite_validate_foreign_keys(conn) -> None:
    result = await conn.execute(text("PRAGMA foreign_key_check"))
    violations = result.fetchall()
    if not violations:
        return
    preview = ", ".join(
        f"table={row[0]} rowid={row[1]} parent={row[2]}"
        for row in violations[:10]
    )
    raise RuntimeError(
        f"SQLite foreign-key integrity check failed ({len(violations)} row(s)): {preview}"
    )


async def _sqlite_cleanup_stale_group_admins(conn) -> int:
    result = await conn.execute(
        text(
            "DELETE FROM admins WHERE NOT EXISTS ("
            "SELECT 1 FROM authorized_groups "
            "WHERE authorized_groups.group_id = admins.group_id"
            ")"
        )
    )
    removed = max(0, int(result.rowcount or 0))
    if removed:
        log.warning(
            "Migrated: removed %d stale admin grant(s) for unauthorized groups",
            removed,
        )
    return removed


async def _sqlite_cleanup_orphan_vote_ban_votes(conn) -> int:
    result = await conn.execute(
        text(
            "DELETE FROM vote_ban_votes WHERE NOT EXISTS ("
            "SELECT 1 FROM vote_ban_sessions "
            "WHERE vote_ban_sessions.id = vote_ban_votes.session_id"
            ")"
        )
    )
    removed = max(0, int(result.rowcount or 0))
    if removed:
        log.warning("Migrated: removed %d orphan vote-ban vote(s)", removed)
    return removed


async def _sqlite_migrate_admin_authorization_fk(conn) -> bool:
    """Bind admin grants to an active group authorization with CASCADE."""
    columns = await _sqlite_table_columns(conn, "admins")
    if not columns:
        return False
    admin_fk_is_canonical = any(
        str(row[2] or "") == "authorized_groups"
        and str(row[3] or "") == "group_id"
        and str(row[4] or "") == "group_id"
        and str(row[6] or "").upper() == "CASCADE"
        for row in (await conn.execute(text("PRAGMA foreign_key_list(admins)"))).all()
    )
    unique_is_canonical = await _sqlite_has_unique_index(
        conn,
        "admins",
        ("group_id", "user_id"),
    )
    if admin_fk_is_canonical and unique_is_canonical:
        return False

    await conn.execute(text("DROP TABLE IF EXISTS admins_authorization_fk"))
    await conn.execute(
        text(
            "CREATE TABLE admins_authorization_fk ("
            "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
            "group_id BIGINT NOT NULL, "
            "user_id BIGINT NOT NULL, "
            "role VARCHAR(32) NOT NULL DEFAULT 'admin', "
            "FOREIGN KEY(group_id) REFERENCES authorized_groups(group_id) "
            "ON DELETE CASCADE"
            ")"
        )
    )
    await conn.execute(
        text(
            "INSERT INTO admins_authorization_fk (id, group_id, user_id, role) "
            "SELECT admins.id, admins.group_id, admins.user_id, admins.role "
            "FROM admins JOIN authorized_groups "
            "ON authorized_groups.group_id = admins.group_id "
            "WHERE admins.id = ("
            "SELECT MAX(candidate.id) FROM admins AS candidate "
            "WHERE candidate.group_id = admins.group_id "
            "AND candidate.user_id = admins.user_id"
            ")"
        )
    )
    await conn.execute(text("DROP TABLE admins"))
    await conn.execute(
        text("ALTER TABLE admins_authorization_fk RENAME TO admins")
    )
    await conn.execute(
        text(
            "CREATE UNIQUE INDEX ix_admin_group_user "
            "ON admins (group_id, user_id)"
        )
    )
    log.info("Migrated: admins now cascade with authorized group deletion")
    return True


async def _sqlite_migrate_message_vector_timestamps(conn) -> bool:
    user_version = await _sqlite_get_user_version(conn)
    # 用自己的历史版本号做闸门：已经跑过（>=v1）就不再 +8 小时。
    if user_version >= _SQLITE_MESSAGE_VECTOR_CLOCK_VERSION:
        return False

    columns = await _sqlite_table_columns(conn, "message_vectors")
    changed = False

    # Legacy SQLite rows were stored via CURRENT_TIMESTAMP (UTC). Shift them once to Asia/Shanghai.
    if "created_at" in columns:
        await conn.execute(
            text(
                "UPDATE message_vectors "
                "SET created_at = datetime(created_at, '+8 hours') "
                "WHERE created_at IS NOT NULL"
            )
        )
        changed = True
    if "last_accessed" in columns:
        await conn.execute(
            text(
                "UPDATE message_vectors "
                "SET last_accessed = datetime(last_accessed, '+8 hours') "
                "WHERE last_accessed IS NOT NULL"
            )
        )
        changed = True

    await _sqlite_set_user_version(conn, _SQLITE_MESSAGE_VECTOR_CLOCK_VERSION)
    if changed:
        log.info("Migrated: normalized message_vectors timestamps to Asia/Shanghai")
    return changed


async def _sqlite_migrate_ledger_created_at_clock(conn) -> bool:
    """F-050：把签到/扣分台账里由 SQLite ``CURRENT_TIMESTAMP``（UTC）写入的
    ``created_at`` 一次性转成 Asia/Shanghai。

    这两张表（``member_checkins`` / ``member_point_spends``）此前**只**有库级默认值，
    代码从不显式传 ``created_at``，所以存量行全部是 UTC。ORM 现在改为本地默认之后，
    如果不迁移存量行，老库与新库就会出现两套时钟口径（本地 00:00-08:00 的行会落到
    前一个 UTC 日）。迁移用 ``PRAGMA user_version`` 的独立版本号做闸门，**只跑一次**：
    重跑会再次 +8 小时，属于真实数据损坏。
    """

    user_version = await _sqlite_get_user_version(conn)
    if user_version >= _SQLITE_LEDGER_CLOCK_VERSION:
        return False

    changed_tables: list[str] = []
    for table in ("member_checkins", "member_point_spends"):
        if not await _sqlite_table_exists(conn, table):
            continue
        columns = await _sqlite_table_columns(conn, table)
        if "created_at" not in columns:
            continue
        result = await conn.execute(
            text(
                f"UPDATE {table} "
                "SET created_at = datetime(created_at, '+8 hours') "
                "WHERE created_at IS NOT NULL"
            )
        )
        shifted = max(0, int(getattr(result, "rowcount", 0) or 0))
        if shifted:
            changed_tables.append(f"{table}={shifted}")

    await _sqlite_set_user_version(conn, _SQLITE_LEDGER_CLOCK_VERSION)
    if changed_tables:
        log.warning(
            "Migrated: normalized ledger created_at to Asia/Shanghai | %s",
            ", ".join(changed_tables),
        )
    return bool(changed_tables)


async def _sqlite_ensure_message_vector_unique_key(conn) -> bool:
    """Make deferred memory inserts idempotent on upgraded SQLite databases."""

    if not await _sqlite_table_exists(conn, "message_vectors"):
        return False
    columns = await _sqlite_table_columns(conn, "message_vectors")
    if not {"group_id", "message_id"}.issubset(columns):
        return False
    if await _sqlite_has_unique_index(conn, "message_vectors", ("message_id",)):
        return False

    prefix = "CAST(group_id AS TEXT) || ':'"
    vector_update = ""
    if "vector_id" in columns:
        vector_update = (
            "vector_id = CASE WHEN vector_id IS NULL OR vector_id = '' "
            f"OR vector_id = message_id THEN {prefix} || message_id "
            "ELSE vector_id END, "
        )
    normalized = await conn.execute(
        text(
            "UPDATE message_vectors SET "
            f"{vector_update}message_id = {prefix} || message_id "
            "WHERE group_id IS NOT NULL AND message_id IS NOT NULL "
            "AND substr(message_id, 1, length(CAST(group_id AS TEXT)) + 1) "
            f"<> {prefix}"
        )
    )
    deduplicated = await conn.execute(
        text(
            "DELETE FROM message_vectors WHERE rowid NOT IN ("
            "SELECT MAX(rowid) FROM message_vectors GROUP BY message_id"
            ")"
        )
    )
    # Older releases created this name as a non-unique performance index.
    # SQLite cannot replace it in place, so recreate it with the invariant the
    # ORM and ON CONFLICT path require.
    await conn.execute(text("DROP INDEX IF EXISTS ix_message_vectors_message_id"))
    await conn.execute(
        text(
            "CREATE UNIQUE INDEX ix_message_vectors_message_id "
            "ON message_vectors (message_id)"
        )
    )
    log.info(
        "Migrated: message_vectors idempotency key enforced "
        "(scoped=%d deduplicated=%d)",
        max(0, int(normalized.rowcount or 0)),
        max(0, int(deduplicated.rowcount or 0)),
    )
    return True


async def _sqlite_backfill_group_message_archive(conn) -> int:
    """Copy legacy working-memory rows into the lossless archive once.

    The archive's group-scoped message key makes this safe to run on every
    startup.  Existing archive rows are never updated: they may already contain
    richer Telegram data than the old ``message_vectors`` row can provide.
    """
    if not await _sqlite_table_exists(conn, "message_vectors"):
        return 0
    if not await _sqlite_table_exists(conn, "group_message_archive"):
        return 0

    columns = await _sqlite_table_columns(conn, "message_vectors")
    if not {"group_id", "message_id"}.issubset(columns):
        return 0

    role_expr = "COALESCE(role, 'user')" if "role" in columns else "'user'"
    sender_id_expr = "sender_id" if "sender_id" in columns else "NULL"
    sender_name_expr = (
        "COALESCE(sender_name, '')" if "sender_name" in columns else "''"
    )
    message_type_expr = (
        "COALESCE(message_type, 'text')"
        if "message_type" in columns
        else "'text'"
    )
    content_expr = "COALESCE(content, '')" if "content" in columns else "''"
    sent_at_expr = (
        "COALESCE(created_at, CURRENT_TIMESTAMP)"
        if "created_at" in columns
        else "CURRENT_TIMESTAMP"
    )
    access_count_expr = (
        "COALESCE(access_count, 0)" if "access_count" in columns else "0"
    )
    last_accessed_expr = "last_accessed" if "last_accessed" in columns else "NULL"
    raw_message_id = "CAST(message_id AS TEXT)"
    numeric_message_id = (
        f"CASE WHEN instr({raw_message_id}, ':') > 0 "
        f"THEN substr({raw_message_id}, instr({raw_message_id}, ':') + 1) "
        f"ELSE {raw_message_id} END"
    )
    telegram_message_id_expr = (
        f"CASE WHEN ({numeric_message_id}) <> '' "
        f"AND ({numeric_message_id}) NOT GLOB '*[^0-9]*' "
        f"THEN CAST(({numeric_message_id}) AS INTEGER) ELSE NULL END"
    )

    result = await conn.execute(
        text(
            "INSERT OR IGNORE INTO group_message_archive ("
            "group_id, message_key, telegram_message_id, role, direction, "
            "sender_kind, sender_id, sender_username, sender_first_name, "
            "sender_last_name, sender_display_name, sender_is_bot, "
            "sender_is_premium, sender_language_code, sender_chat_id, "
            "sender_chat_type, sender_chat_title, author_signature, "
            "message_type, content, raw_text, derived_text, sent_at, edited_at, "
            "ingested_at, is_reply, reply_to_message_id, reply_to_sender_id, "
            "reply_to_sender_name, reply_to_content, message_thread_id, "
            "media_group_id, media_metadata, forward_metadata, entities, "
            "extra_metadata, access_count, last_accessed"
            ") SELECT "
            f"group_id, {raw_message_id}, {telegram_message_id_expr}, "
            f"{role_expr}, "
            f"CASE WHEN {role_expr} = 'assistant' THEN 'outbound' "
            "ELSE 'inbound' END, "
            f"CASE WHEN {role_expr} = 'assistant' THEN 'bot' "
            f"WHEN {sender_id_expr} IS NOT NULL THEN 'user' ELSE 'unknown' END, "
            f"{sender_id_expr}, '', '', '', {sender_name_expr}, "
            f"CASE WHEN {role_expr} = 'assistant' THEN 1 "
            f"WHEN {sender_id_expr} IS NOT NULL THEN 0 ELSE NULL END, "
            "NULL, '', NULL, '', '', '', "
            f"{message_type_expr}, {content_expr}, {content_expr}, "
            f"{content_expr}, {sent_at_expr}, NULL, {sent_at_expr}, "
            "0, NULL, NULL, '', '', NULL, '', '{}', '{}', '[]', '{}', "
            f"{access_count_expr}, {last_accessed_expr} "
            "FROM message_vectors "
            "WHERE group_id IS NOT NULL AND message_id IS NOT NULL "
            f"AND {raw_message_id} <> ''"
        )
    )
    inserted = max(0, int(result.rowcount or 0))
    if inserted:
        log.info(
            "Migrated: archived %s existing message_vectors row(s)",
            inserted,
        )
    return inserted


async def _sqlite_ensure_group_message_archive_fts(conn) -> bool:
    """Create and maintain the SQLite FTS5/BM25 archive projection.

    This is an ordinary (content-owning) FTS table instead of an external-
    content table.  The duplicated searchable text makes trigger behavior
    explicit and lets DELETE/UPDATE remain compatible with all supported
    SQLite versions.  ``rowid`` is always the source archive id; the archive
    table remains the source of truth.
    """

    if not await _sqlite_table_exists(conn, "group_message_archive"):
        return False

    expected_columns = (
        "group_scope",
        "message_key",
        "content",
        "raw_text",
        "derived_text",
        "sender_display_name",
        "sender_username",
        "reply_to_content",
    )
    exists = await _sqlite_table_exists(conn, _SQLITE_ARCHIVE_FTS_TABLE)
    existing_trigger_names = set(
        (
            await conn.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type='trigger' "
                    "AND name IN ("
                    "'trg_group_message_archive_fts_insert', "
                    "'trg_group_message_archive_fts_delete', "
                    "'trg_group_message_archive_fts_update'"
                    ")"
                )
            )
        ).scalars()
    )
    projection_may_be_stale = bool(
        exists
        and existing_trigger_names != set(_SQLITE_ARCHIVE_FTS_TRIGGER_NAMES)
    )
    rebuild = False
    if exists:
        actual_columns = tuple(
            row[1]
            for row in (
                await conn.execute(
                    text(f"PRAGMA table_info({_SQLITE_ARCHIVE_FTS_TABLE})")
                )
            ).all()
        )
        schema_sql = str(
            (
                await conn.execute(
                    text(
                        "SELECT sql FROM sqlite_master "
                        "WHERE type='table' AND name=:name"
                    ),
                    {"name": _SQLITE_ARCHIVE_FTS_TABLE},
                )
            ).scalar_one_or_none()
            or ""
        ).lower()
        if actual_columns != expected_columns or "trigram" not in schema_sql:
            rebuild = True

    if rebuild:
        for trigger_name in _SQLITE_ARCHIVE_FTS_TRIGGER_NAMES:
            await conn.execute(text(f"DROP TRIGGER IF EXISTS {trigger_name}"))
        await conn.execute(text(f"DROP TABLE {_SQLITE_ARCHIVE_FTS_TABLE}"))
        exists = False

    if not exists:
        try:
            await conn.execute(
                text(
                    f"CREATE VIRTUAL TABLE {_SQLITE_ARCHIVE_FTS_TABLE} "
                    "USING fts5("
                    "group_scope, "
                    "message_key UNINDEXED, "
                    "content, raw_text, derived_text, "
                    "sender_display_name, sender_username, reply_to_content, "
                    "tokenize='trigram case_sensitive 0'"
                    ")"
                )
            )
        except Exception as exc:
            # Some downstream Python/SQLite builds omit FTS5 entirely.  Keep
            # startup usable there; MemoryService will use its bounded LIKE
            # compatibility path and health logs will make the downgrade clear.
            detail = str(exc).lower()
            if (
                "no such module: fts5" not in detail
                and "no such tokenizer: trigram" not in detail
            ):
                raise
            log.warning(
                "SQLite FTS5 trigram unavailable; archive recall uses LIKE fallback"
            )
            return False

    new_scope = _sqlite_archive_fts_scope_sql("new")
    insert_values = (
        f"{new_scope}, new.message_key, "
        "COALESCE(new.content, ''), COALESCE(new.raw_text, ''), "
        "COALESCE(new.derived_text, ''), "
        "COALESCE(new.sender_display_name, ''), "
        "COALESCE(new.sender_username, ''), "
        "COALESCE(new.reply_to_content, '')"
    )
    trigger_sql = {
        "trg_group_message_archive_fts_insert": (
            "AFTER INSERT ON group_message_archive BEGIN "
            f"INSERT INTO {_SQLITE_ARCHIVE_FTS_TABLE} "
            "(rowid, group_scope, message_key, content, raw_text, derived_text, "
            "sender_display_name, sender_username, reply_to_content) "
            f"VALUES (new.id, {insert_values}); END"
        ),
        "trg_group_message_archive_fts_delete": (
            "AFTER DELETE ON group_message_archive BEGIN "
            f"DELETE FROM {_SQLITE_ARCHIVE_FTS_TABLE} WHERE rowid = old.id; END"
        ),
        "trg_group_message_archive_fts_update": (
            "AFTER UPDATE OF group_id, message_key, content, raw_text, "
            "derived_text, sender_display_name, sender_username, reply_to_content "
            "ON group_message_archive BEGIN "
            f"DELETE FROM {_SQLITE_ARCHIVE_FTS_TABLE} WHERE rowid = old.id; "
            f"INSERT INTO {_SQLITE_ARCHIVE_FTS_TABLE} "
            "(rowid, group_scope, message_key, content, raw_text, derived_text, "
            "sender_display_name, sender_username, reply_to_content) "
            f"VALUES (new.id, {insert_values}); END"
        ),
    }
    for trigger_name, body in trigger_sql.items():
        await conn.execute(text(f"DROP TRIGGER IF EXISTS {trigger_name}"))
        await conn.execute(text(f"CREATE TRIGGER {trigger_name} {body}"))

    archive_count = int(
        (
            await conn.execute(text("SELECT COUNT(*) FROM group_message_archive"))
        ).scalar_one()
        or 0
    )
    fts_count = int(
        (
            await conn.execute(
                text(f"SELECT COUNT(*) FROM {_SQLITE_ARCHIVE_FTS_TABLE}")
            )
        ).scalar_one()
        or 0
    )
    if (
        not exists
        or rebuild
        or projection_may_be_stale
        or archive_count != fts_count
    ):
        await conn.execute(text(f"DELETE FROM {_SQLITE_ARCHIVE_FTS_TABLE}"))
        archive_scope = _sqlite_archive_fts_scope_sql("archive")
        await conn.execute(
            text(
                f"INSERT INTO {_SQLITE_ARCHIVE_FTS_TABLE} "
                "(rowid, group_scope, message_key, content, raw_text, derived_text, "
                "sender_display_name, sender_username, reply_to_content) "
                f"SELECT archive.id, {archive_scope}, archive.message_key, "
                "COALESCE(archive.content, ''), COALESCE(archive.raw_text, ''), "
                "COALESCE(archive.derived_text, ''), "
                "COALESCE(archive.sender_display_name, ''), "
                "COALESCE(archive.sender_username, ''), "
                "COALESCE(archive.reply_to_content, '') "
                "FROM group_message_archive AS archive"
            )
        )
        log.info("Rebuilt group message archive FTS5 index: rows=%d", archive_count)
    return True


#: C3 起 ``user_facts`` 新增的列。老库（中间开发版、手工库、被降级过的库）没有
#: 这些列，而 ``Base.metadata.create_all`` 只建**缺失的表**、绝不给已存在的表补列，
#: 于是启动后第一条 ``SELECT ... FROM user_facts`` 就直接 ``no such column``。
#: ``revision`` 用 ``NOT NULL DEFAULT 1``：SQLite 的 ``ADD COLUMN`` 会给旧行填默认值，
#: 再显式回填 1（不是 NULL、不是时间戳），C3 的 (id, revision, status) CAS 才成立。
_SQLITE_USER_FACTS_LEGACY_COLUMNS = (
    ("revision", "revision INTEGER NOT NULL DEFAULT 1"),
    ("source_thread_id", "source_thread_id BIGINT"),
    ("corrected_by", "corrected_by BIGINT"),
    ("corrected_at", "corrected_at DATETIME"),
)


async def _sqlite_migrate_user_facts_legacy_columns(conn) -> bool:
    """给已存在的 ``user_facts`` 补 C3 新增列，并把旧行的修订号回填为 1。

    幂等：列已存在就不动；回填只看缺失/非正值，**绝不重置已有的 >1 修订号**，
    也不碰正文、指纹、状态、来源链（``source_*``）与纠错审计表。DDL 失败不吞：
    直接抛给调用方，让 ``init_db`` 明确失败，而不是返回一个缺列的残库。
    """

    if not await _sqlite_table_exists(conn, "user_facts"):
        return False
    changed = False
    for column, column_def_sql in _SQLITE_USER_FACTS_LEGACY_COLUMNS:
        if await _sqlite_ensure_column(conn, "user_facts", column, column_def_sql):
            changed = True
    # 中间版本可能把 revision 加成可空列：显式补 1，只补缺失/非正值。
    result = await conn.execute(
        text("UPDATE user_facts SET revision = 1 WHERE revision IS NULL OR revision < 1")
    )
    backfilled = int(getattr(result, "rowcount", 0) or 0)
    if backfilled > 0:
        log.info(
            "Migrated: backfilled user_facts.revision=1 for %d legacy row(s)",
            backfilled,
        )
        changed = True
    return changed


async def _sqlite_ensure_user_facts_fts(conn) -> bool:
    """Create and maintain the SQLite FTS5 projection for ``user_facts``.

    形状照 ``group_message_archive_fts`` 的既有先例：普通（自己存内容）的 FTS5 表
    + 显式触发器维护，``rowid`` 永远是 ``user_facts.id``，源表仍是唯一事实来源。
    列只有 ``fact_text``；trigram 分词器让中文子串召回不依赖词典。FTS5/trigram
    不可用时返回 False，读取侧退化成有界的关键词重叠排序（不报错、不注入错东西）。
    """

    if not await _sqlite_table_exists(conn, "user_facts"):
        return False

    expected_columns = ("fact_text",)
    exists = await _sqlite_table_exists(conn, _SQLITE_USER_FACTS_FTS_TABLE)
    existing_trigger_names = set(
        (
            await conn.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type='trigger' "
                    "AND name IN ("
                    "'trg_user_facts_fts_insert', "
                    "'trg_user_facts_fts_delete', "
                    "'trg_user_facts_fts_update'"
                    ")"
                )
            )
        ).scalars()
    )
    projection_may_be_stale = bool(
        exists and existing_trigger_names != set(_SQLITE_USER_FACTS_FTS_TRIGGER_NAMES)
    )
    rebuild = False
    if exists:
        actual_columns = tuple(
            row[1]
            for row in (
                await conn.execute(
                    text(f"PRAGMA table_info({_SQLITE_USER_FACTS_FTS_TABLE})")
                )
            ).all()
        )
        schema_sql = str(
            (
                await conn.execute(
                    text(
                        "SELECT sql FROM sqlite_master "
                        "WHERE type='table' AND name=:name"
                    ),
                    {"name": _SQLITE_USER_FACTS_FTS_TABLE},
                )
            ).scalar_one_or_none()
            or ""
        ).lower()
        if actual_columns != expected_columns or "trigram" not in schema_sql:
            rebuild = True

    if rebuild:
        for trigger_name in _SQLITE_USER_FACTS_FTS_TRIGGER_NAMES:
            await conn.execute(text(f"DROP TRIGGER IF EXISTS {trigger_name}"))
        await conn.execute(text(f"DROP TABLE {_SQLITE_USER_FACTS_FTS_TABLE}"))
        exists = False

    if not exists:
        try:
            await conn.execute(
                text(
                    f"CREATE VIRTUAL TABLE {_SQLITE_USER_FACTS_FTS_TABLE} "
                    "USING fts5("
                    "fact_text, tokenize='trigram case_sensitive 0'"
                    ")"
                )
            )
        except Exception as exc:
            detail = str(exc).lower()
            if (
                "no such module: fts5" not in detail
                and "no such tokenizer: trigram" not in detail
            ):
                raise
            log.warning(
                "SQLite FTS5 trigram unavailable; "
                "long-term memory recall uses the keyword fallback"
            )
            return False

    trigger_sql = {
        "trg_user_facts_fts_insert": (
            "AFTER INSERT ON user_facts BEGIN "
            f"INSERT INTO {_SQLITE_USER_FACTS_FTS_TABLE} (rowid, fact_text) "
            "VALUES (new.id, COALESCE(new.fact_text, '')); END"
        ),
        "trg_user_facts_fts_delete": (
            "AFTER DELETE ON user_facts BEGIN "
            f"DELETE FROM {_SQLITE_USER_FACTS_FTS_TABLE} WHERE rowid = old.id; END"
        ),
        "trg_user_facts_fts_update": (
            "AFTER UPDATE OF fact_text ON user_facts BEGIN "
            f"DELETE FROM {_SQLITE_USER_FACTS_FTS_TABLE} WHERE rowid = old.id; "
            f"INSERT INTO {_SQLITE_USER_FACTS_FTS_TABLE} (rowid, fact_text) "
            "VALUES (new.id, COALESCE(new.fact_text, '')); END"
        ),
    }
    for trigger_name, body in trigger_sql.items():
        await conn.execute(text(f"DROP TRIGGER IF EXISTS {trigger_name}"))
        await conn.execute(text(f"CREATE TRIGGER {trigger_name} {body}"))

    fact_count = int(
        (await conn.execute(text("SELECT COUNT(*) FROM user_facts"))).scalar_one() or 0
    )
    fts_count = int(
        (
            await conn.execute(
                text(f"SELECT COUNT(*) FROM {_SQLITE_USER_FACTS_FTS_TABLE}")
            )
        ).scalar_one()
        or 0
    )
    if not exists or rebuild or projection_may_be_stale or fact_count != fts_count:
        await conn.execute(text(f"DELETE FROM {_SQLITE_USER_FACTS_FTS_TABLE}"))
        await conn.execute(
            text(
                f"INSERT INTO {_SQLITE_USER_FACTS_FTS_TABLE} (rowid, fact_text) "
                "SELECT id, COALESCE(fact_text, '') FROM user_facts"
            )
        )
        log.info("Rebuilt user facts FTS5 index: rows=%d", fact_count)
    return True


async def _sqlite_ensure_group_message_archive_embeddings(conn) -> bool:
    """Maintain durable pending jobs for the archive embedding projection.

    Embedding generation is intentionally not performed in a SQLite trigger.
    The trigger only records that a source row needs asynchronous indexing.
    Existing archives are backfilled idempotently, and any searchable source
    edit invalidates the previous vector before it can be recalled.
    """

    if not await _sqlite_table_exists(conn, "group_message_archive"):
        return False
    if not await _sqlite_table_exists(
        conn,
        "group_message_archive_embeddings",
    ):
        return False

    inserted = await conn.execute(
        text(
            "INSERT OR IGNORE INTO group_message_archive_embeddings ("
            "archive_id, group_id, message_key, source_hash, space_id, "
            "dimensions, encoding, embedding, embedding_norm, "
            "status, attempt_count, next_attempt_at, last_error, "
            "created_at, updated_at"
            ") SELECT id, group_id, message_key, '', '', 0, 'f16le', "
            "NULL, NULL, 'pending', 0, NULL, '', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP "
            "FROM group_message_archive"
        )
    )

    trigger_sql = {
        "trg_group_message_archive_embedding_insert": (
            "AFTER INSERT ON group_message_archive BEGIN "
            "INSERT OR IGNORE INTO group_message_archive_embeddings ("
            "archive_id, group_id, message_key, source_hash, space_id, "
            "dimensions, encoding, embedding, embedding_norm, "
            "status, attempt_count, next_attempt_at, last_error, "
            "created_at, updated_at"
            ") VALUES (new.id, new.group_id, new.message_key, '', '', 0, "
            "'f16le', NULL, NULL, 'pending', 0, NULL, '', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP); END"
        ),
        "trg_group_message_archive_embedding_update": (
            "AFTER UPDATE OF group_id, message_key, content, raw_text, "
            "derived_text, sender_display_name, sender_username, "
            "reply_to_content ON group_message_archive BEGIN "
            "DELETE FROM group_message_archive_embeddings "
            "WHERE archive_id = old.id; "
            "INSERT INTO group_message_archive_embeddings ("
            "archive_id, group_id, message_key, source_hash, space_id, "
            "dimensions, encoding, embedding, embedding_norm, "
            "status, attempt_count, next_attempt_at, last_error, "
            "created_at, updated_at"
            ") VALUES (new.id, new.group_id, new.message_key, '', '', 0, "
            "'f16le', NULL, NULL, 'pending', 0, NULL, '', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP); END"
        ),
    }
    for trigger_name, body in trigger_sql.items():
        await conn.execute(text(f"DROP TRIGGER IF EXISTS {trigger_name}"))
        await conn.execute(text(f"CREATE TRIGGER {trigger_name} {body}"))

    backfilled = max(0, int(inserted.rowcount or 0))
    if backfilled:
        log.info(
            "Created %d pending archive embedding job(s)",
            backfilled,
        )
    return True


async def _sqlite_migrate_join_verifications(conn) -> bool:
    """Convert captcha/link-token rows into durable permission releases.

    Members represented by these legacy rows may still be restricted in the
    Telegram group. Dropping the table would destroy the only recovery work
    item and could leave them muted forever. Preserve the common identity and
    prompt fields as immediately-expired ``releasing`` leases; the current
    sweeper will idempotently restore permissions and then remove the row.
    """
    columns = await _sqlite_table_columns(conn, "join_verifications")
    if not columns or not ({"answer", "token"} & columns):
        return False
    display_expr = "display_name" if "display_name" in columns else "''"
    prompt_expr = "prompt_message_id" if "prompt_message_id" in columns else "0"
    deadline_expr = "deadline_at" if "deadline_at" in columns else "CURRENT_TIMESTAMP"
    created_expr = "created_at" if "created_at" in columns else "CURRENT_TIMESTAMP"

    await conn.execute(text("DROP TABLE IF EXISTS join_verifications_legacy_recovery"))
    await conn.execute(
        text(
            "CREATE TABLE join_verifications_legacy_recovery ("
            "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
            "group_id BIGINT NOT NULL, "
            "user_id BIGINT NOT NULL, "
            "kind VARCHAR(32) NOT NULL DEFAULT 'join', "
            "provider VARCHAR(32) NOT NULL DEFAULT 'turnstile', "
            "reason TEXT NOT NULL DEFAULT '', "
            "status VARCHAR(16) NOT NULL DEFAULT 'pending', "
            "lease_until DATETIME, "
            "display_name VARCHAR(255) NOT NULL DEFAULT '', "
            "prompt_message_id BIGINT NOT NULL DEFAULT 0, "
            "deadline_at DATETIME NOT NULL, "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP"
            ")"
        )
    )
    await conn.execute(
        text(
            "INSERT INTO join_verifications_legacy_recovery "
            "(id, group_id, user_id, kind, provider, reason, status, lease_until, "
            "display_name, prompt_message_id, deadline_at, created_at) "
            "SELECT id, group_id, user_id, 'join', 'turnstile', "
            "'legacy verification recovery', 'releasing', "
            "datetime('now', '-1 second'), "
            f"{display_expr}, {prompt_expr}, {deadline_expr}, {created_expr} "
            "FROM join_verifications"
        )
    )
    await conn.execute(text("DROP TABLE join_verifications"))
    await conn.execute(
        text(
            "ALTER TABLE join_verifications_legacy_recovery "
            "RENAME TO join_verifications"
        )
    )
    await conn.execute(
        text(
            "CREATE UNIQUE INDEX ix_join_verification_group_user "
            "ON join_verifications (group_id, user_id)"
        )
    )
    await conn.execute(
        text(
            "CREATE INDEX ix_join_verifications_user_id "
            "ON join_verifications (user_id)"
        )
    )
    await conn.execute(
        text(
            "CREATE INDEX ix_join_verifications_status_lease "
            "ON join_verifications (status, lease_until)"
        )
    )
    log.info(
        "Migrated: legacy join verifications queued for permission recovery"
    )
    return True


async def _sqlite_migrate_join_verification_autoincrement(conn) -> bool:
    """Make verification IDs monotonic while preserving pending rows.

    Older SQLite databases used a plain INTEGER primary key, so deleting the
    last pending row allowed the next issuance to reuse its ID. That collides
    with the web server's short-lived idempotence cache.
    """
    result = await conn.execute(
        text(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'join_verifications'"
        )
    )
    row = result.first()
    table_sql = str(row[0] or "") if row else ""
    if not table_sql or "AUTOINCREMENT" in table_sql.upper():
        return False

    columns = await _sqlite_table_columns(conn, "join_verifications")
    status_expr = "status" if "status" in columns else "'pending'"
    lease_expr = "lease_until" if "lease_until" in columns else "NULL"

    table_columns = [
        "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT",
        "group_id BIGINT NOT NULL",
        "user_id BIGINT NOT NULL",
        "kind VARCHAR(32) NOT NULL DEFAULT 'join'",
        "provider VARCHAR(32) NOT NULL DEFAULT 'turnstile'",
        "reason TEXT NOT NULL DEFAULT ''",
    ]
    insert_columns = ["id", "group_id", "user_id", "kind", "provider", "reason"]
    select_columns = ["id", "group_id", "user_id", "kind", "provider", "reason"]
    if "ban_on_timeout" in columns:
        table_columns.append("ban_on_timeout BOOLEAN NOT NULL DEFAULT 0")
        insert_columns.append("ban_on_timeout")
        select_columns.append("COALESCE(ban_on_timeout, 0)")
    table_columns.extend(
        [
            "status VARCHAR(16) NOT NULL DEFAULT 'pending'",
            "lease_until DATETIME",
            "display_name VARCHAR(255) NOT NULL",
            "prompt_message_id BIGINT NOT NULL",
        ]
    )
    insert_columns.extend(
        ["status", "lease_until", "display_name", "prompt_message_id"]
    )
    select_columns.extend(
        [status_expr, lease_expr, "display_name", "prompt_message_id"]
    )
    if "private_message_id" in columns:
        table_columns.append("private_message_id BIGINT NOT NULL DEFAULT 0")
        insert_columns.append("private_message_id")
        select_columns.append("private_message_id")
    table_columns.extend(
        [
            "deadline_at DATETIME NOT NULL",
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP",
        ]
    )
    insert_columns.extend(["deadline_at", "created_at"])
    select_columns.extend(["deadline_at", "created_at"])

    await conn.execute(
        text("DROP TABLE IF EXISTS join_verifications_autoincrement")
    )
    await conn.execute(
        text(
            "CREATE TABLE join_verifications_autoincrement ("
            + ", ".join(table_columns)
            + ")"
        )
    )
    await conn.execute(
        text(
            "INSERT INTO join_verifications_autoincrement "
            f"({', '.join(insert_columns)}) "
            f"SELECT {', '.join(select_columns)} FROM join_verifications"
        )
    )
    await conn.execute(text("DROP TABLE join_verifications"))
    await conn.execute(
        text(
            "ALTER TABLE join_verifications_autoincrement "
            "RENAME TO join_verifications"
        )
    )
    await conn.execute(
        text(
            "CREATE UNIQUE INDEX ix_join_verification_group_user "
            "ON join_verifications (group_id, user_id)"
        )
    )
    await conn.execute(
        text(
            "CREATE INDEX ix_join_verifications_user_id "
            "ON join_verifications (user_id)"
        )
    )
    await conn.execute(
        text(
            "CREATE INDEX ix_join_verifications_status_lease "
            "ON join_verifications (status, lease_until)"
        )
    )
    log.info("Migrated: enabled AUTOINCREMENT for join_verifications")
    return True


async def _sqlite_ensure_vote_ban_open_index(conn) -> None:
    """Repair legacy duplicate open polls before enforcing uniqueness."""
    result = await conn.execute(
        text(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'index' AND name = 'ix_vote_ban_open_target'"
        )
    )
    row = result.first()
    if row is not None:
        # Skip the former unconditional DROP/CREATE on every process start.
        # Compare normalized SQL so a superficially similar but weaker index
        # (for example one that also includes ``status``) is still repaired.
        existing_sql = "".join(str(row[0] or "").lower().split())
        canonical_sql = "".join(_SQLITE_VOTE_BAN_INDEX_SQL.lower().split()).replace(
            "ifnotexists",
            "",
        )
        if existing_sql == canonical_sql:
            return
        await conn.execute(text("DROP INDEX ix_vote_ban_open_target"))
        log.info("Migrated: rebuilt canonical vote-ban open-session index")

    # Earlier development builds could create more than one active/enforcing
    # row before the partial unique index existed. Prefer an enforcing row
    # (Telegram side effects may already be in progress), otherwise the newest
    # active row, and close every duplicate before CREATE UNIQUE INDEX.
    await conn.execute(
        text(_SQLITE_VOTE_BAN_DEDUPE_SQL)
    )
    await conn.execute(text(_SQLITE_VOTE_BAN_INDEX_SQL))


async def _sqlite_ensure_runtime_config_history_indexes(conn) -> None:
    """保证配置变更历史的两个索引在**任何**已有库上都存在（幂等）。

    ``create_all`` 只建新表；一个"表已经建了但索引没建"的半发版库必须靠这里
    补上，否则同一版 revision 可以被重复写进历史，审计链断掉却毫无报错。
    唯一索引建不起来（老库里已经有重复 revision）时，保留 id 最小的那条、
    其余删除并打告警——重复行本身就是 bug 产物，审计上以最早那条为准。
    """

    if not await _sqlite_table_exists(conn, "runtime_config_history"):
        return
    canonical = await _sqlite_named_index_matches(
        conn,
        table="runtime_config_history",
        name="ix_runtime_config_history_revision",
        columns=("revision",),
        unique=True,
    )
    if not canonical:
        # 先确认真的有重复再删：这条 DELETE 会全表扫，如果索引只是"名字对不上"
        # （某个开发发版自己建的），每次启动都扫一遍历史表就越攒越贵。
        duplicated = await conn.scalar(
            text(
                "SELECT 1 FROM runtime_config_history "
                "GROUP BY revision HAVING COUNT(*) > 1 LIMIT 1"
            )
        )
        if duplicated is not None:
            dropped = await conn.execute(
                text(
                    "DELETE FROM runtime_config_history WHERE id NOT IN ("
                    "SELECT MIN(id) FROM runtime_config_history GROUP BY revision)"
                )
            )
            log.warning(
                "Migrated: dropped %d duplicate runtime config history row/rows "
                "so the revision unique index could be created",
                int(dropped.rowcount or 0),
            )
    for statement in _SQLITE_RUNTIME_CONFIG_HISTORY_INDEX_SQL:
        await conn.execute(text(statement))


async def _sqlite_ensure_group_permanent_memory_unique_key(conn) -> bool:
    """Make Mini App permanent-memory creation idempotent per group.

    ``create_memory`` 的查重在写锁之外（查重走 ``AsyncSession.scalar``，写锁到
    ``commit()`` 才获取），所以两个并发同内容 POST 都能通过查重、各插一行。
    这里把「群内内容唯一」变成数据库层面的保证。已有的重复行必须先收敛，
    否则唯一索引建不起来——保留 id 最大的一行，与 message_vectors 的
    ``MAX(rowid)`` 去重语义一致。
    """

    if not await _sqlite_table_exists(conn, "group_permanent_memories"):
        return False
    columns = await _sqlite_table_columns(conn, "group_permanent_memories")
    if not {"group_id", "content"}.issubset(columns):
        return False
    if await _sqlite_has_unique_index(
        conn, "group_permanent_memories", ("group_id", "content")
    ):
        return False

    # 先确认真的有重复再删：这条 DELETE 全表扫，只在确实要建索引时才付代价。
    duplicated = await conn.scalar(
        text(
            "SELECT 1 FROM group_permanent_memories "
            "GROUP BY group_id, content HAVING COUNT(*) > 1 LIMIT 1"
        )
    )
    if duplicated is not None:
        dropped = await conn.execute(
            text(
                "DELETE FROM group_permanent_memories WHERE id NOT IN ("
                "SELECT MAX(id) FROM group_permanent_memories "
                "GROUP BY group_id, content)"
            )
        )
        log.warning(
            "Migrated: dropped %d duplicate permanent memory row/rows "
            "so the (group_id, content) unique index could be created",
            max(0, int(dropped.rowcount or 0)),
        )
    # 早期版本可能用同一个名字建过非唯一索引，SQLite 不能原地替换，只能重建。
    await conn.execute(
        text(f"DROP INDEX IF EXISTS {_SQLITE_GROUP_PERMANENT_MEMORY_CONTENT_INDEX}")
    )
    await conn.execute(text(_SQLITE_GROUP_PERMANENT_MEMORY_CONTENT_INDEX_SQL))
    log.info("Migrated: permanent memories content key enforced")
    return True


async def _sqlite_ensure_group_task_policy_unique_key(conn) -> bool:
    """Enforce one policy row per ``(group_id, task_id)`` on already-created DBs.

    ``group_task_policies`` 是新表，``create_all`` 建表时会带上唯一约束；但在
    **已存在该表**的库上 ``create_all`` 不补索引。策略写入的 CAS 依赖这一行
    只可能有一条，所以这里显式补唯一索引（幂等）。
    """

    if not await _sqlite_table_exists(conn, "group_task_policies"):
        return False
    columns = await _sqlite_table_columns(conn, "group_task_policies")
    if not {"group_id", "task_id", "revision"}.issubset(columns):
        return False
    if await _sqlite_has_unique_index(conn, "group_task_policies", ("group_id", "task_id")):
        return False
    await conn.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_group_task_policies_identity "
            "ON group_task_policies (group_id, task_id)"
        )
    )
    log.info("Migrated: group task policy identity key enforced")
    return True


async def _sqlite_migrate_telegram_delete_jobs(conn) -> None:
    """Bring development/legacy cleanup tables to the durable scheduler schema."""

    columns = await _sqlite_table_columns(conn, "telegram_delete_jobs")
    if not columns:
        return

    if "id" not in columns:
        # A short-lived development build used the message pair itself as the
        # key.  Rebuild rather than dropping recoverable cleanup work merely
        # because SQLite cannot ALTER a new autoincrement primary key in place.
        await conn.execute(text("DROP TABLE IF EXISTS telegram_delete_jobs_rebuilt"))
        await conn.execute(
            text(
                "CREATE TABLE telegram_delete_jobs_rebuilt ("
                "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
                "chat_id BIGINT NOT NULL, message_id BIGINT NOT NULL, "
                "due_at DATETIME NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, "
                "lease_until DATETIME, last_error TEXT NOT NULL DEFAULT '', "
                "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
            )
        )
        if {"chat_id", "message_id"} <= columns:
            due_expr = (
                "MIN(COALESCE(due_at, CURRENT_TIMESTAMP))"
                if "due_at" in columns
                else "CURRENT_TIMESTAMP"
            )
            attempts_expr = (
                "MAX(COALESCE(attempts, 0))" if "attempts" in columns else "0"
            )
            lease_expr = "MAX(lease_until)" if "lease_until" in columns else "NULL"
            error_expr = (
                "MAX(COALESCE(last_error, ''))"
                if "last_error" in columns
                else "''"
            )
            created_expr = (
                "MIN(COALESCE(created_at, CURRENT_TIMESTAMP))"
                if "created_at" in columns
                else "CURRENT_TIMESTAMP"
            )
            updated_expr = (
                "MAX(COALESCE(updated_at, CURRENT_TIMESTAMP))"
                if "updated_at" in columns
                else "CURRENT_TIMESTAMP"
            )
            await conn.execute(
                text(
                    "INSERT INTO telegram_delete_jobs_rebuilt "
                    "(chat_id, message_id, due_at, attempts, lease_until, "
                    "last_error, created_at, updated_at) "
                    f"SELECT chat_id, message_id, {due_expr}, {attempts_expr}, "
                    f"{lease_expr}, {error_expr}, {created_expr}, {updated_expr} "
                    "FROM telegram_delete_jobs "
                    "WHERE chat_id <> 0 AND message_id > 0 "
                    "GROUP BY chat_id, message_id"
                )
            )
        await conn.execute(text("DROP TABLE telegram_delete_jobs"))
        await conn.execute(
            text(
                "ALTER TABLE telegram_delete_jobs_rebuilt "
                "RENAME TO telegram_delete_jobs"
            )
        )
        columns = await _sqlite_table_columns(conn, "telegram_delete_jobs")
        log.info("Migrated: rebuilt legacy Telegram cleanup job primary key")

    # ``create_all`` creates the canonical table for normal upgrades.  These
    # guards also support databases produced by intermediate development
    # builds without discarding still-pending message deletions.
    await _sqlite_ensure_column(
        conn,
        "telegram_delete_jobs",
        "chat_id",
        "chat_id BIGINT NOT NULL DEFAULT 0",
    )
    await _sqlite_ensure_column(
        conn,
        "telegram_delete_jobs",
        "message_id",
        "message_id BIGINT NOT NULL DEFAULT 0",
    )
    await _sqlite_ensure_column(
        conn,
        "telegram_delete_jobs",
        "due_at",
        "due_at DATETIME",
    )
    await _sqlite_ensure_column(
        conn,
        "telegram_delete_jobs",
        "attempts",
        "attempts INTEGER NOT NULL DEFAULT 0",
    )
    await _sqlite_ensure_column(
        conn,
        "telegram_delete_jobs",
        "lease_until",
        "lease_until DATETIME",
    )
    await _sqlite_ensure_column(
        conn,
        "telegram_delete_jobs",
        "last_error",
        "last_error TEXT NOT NULL DEFAULT ''",
    )
    await _sqlite_ensure_column(
        conn,
        "telegram_delete_jobs",
        "created_at",
        "created_at DATETIME",
    )
    await _sqlite_ensure_column(
        conn,
        "telegram_delete_jobs",
        "updated_at",
        "updated_at DATETIME",
    )
    await conn.execute(
        text(
            "UPDATE telegram_delete_jobs SET "
            "due_at = COALESCE(due_at, CURRENT_TIMESTAMP), "
            "created_at = COALESCE(created_at, CURRENT_TIMESTAMP), "
            "updated_at = COALESCE(updated_at, CURRENT_TIMESTAMP), "
            "attempts = COALESCE(attempts, 0), "
            "last_error = COALESCE(last_error, '')"
        )
    )
    # Invalid zero identifiers can only originate in a partial legacy table;
    # Telegram never assigns either value to a deletable message.
    await conn.execute(
        text(
            "DELETE FROM telegram_delete_jobs "
            "WHERE chat_id = 0 OR message_id <= 0"
        )
    )
    await conn.execute(
        text(
            "UPDATE telegram_delete_jobs AS keeper SET due_at = ("
            "SELECT MIN(candidate.due_at) FROM telegram_delete_jobs AS candidate "
            "WHERE candidate.chat_id = keeper.chat_id "
            "AND candidate.message_id = keeper.message_id) "
            "WHERE keeper.id = ("
            "SELECT MIN(first_row.id) FROM telegram_delete_jobs AS first_row "
            "WHERE first_row.chat_id = keeper.chat_id "
            "AND first_row.message_id = keeper.message_id)"
        )
    )
    await conn.execute(
        text(
            "DELETE FROM telegram_delete_jobs AS duplicate "
            "WHERE EXISTS ("
            "SELECT 1 FROM telegram_delete_jobs AS keeper "
            "WHERE keeper.chat_id = duplicate.chat_id "
            "AND keeper.message_id = duplicate.message_id "
            "AND keeper.id < duplicate.id)"
        )
    )
    if not await _sqlite_named_index_matches(
        conn,
        table="telegram_delete_jobs",
        name="ix_telegram_delete_jobs_message",
        columns=("chat_id", "message_id"),
        unique=True,
    ):
        await conn.execute(text("DROP INDEX IF EXISTS ix_telegram_delete_jobs_message"))
        await conn.execute(
            text(
                "CREATE UNIQUE INDEX ix_telegram_delete_jobs_message "
                "ON telegram_delete_jobs (chat_id, message_id)"
            )
        )
    if not await _sqlite_named_index_matches(
        conn,
        table="telegram_delete_jobs",
        name="ix_telegram_delete_jobs_recovery",
        columns=("due_at", "lease_until"),
        unique=False,
    ):
        await conn.execute(text("DROP INDEX IF EXISTS ix_telegram_delete_jobs_recovery"))
        await conn.execute(
            text(
                "CREATE INDEX ix_telegram_delete_jobs_recovery "
                "ON telegram_delete_jobs (due_at, lease_until)"
            )
        )


# 生产规则 #6 的规则正文。**只用于算指纹**（见 ``_ScanScopeUpgrade``）：升级前必须
# 核对"这一行确实是这条规则"，而不是只看自增 id。
#
# 正文按生产库实测抄录（`moderation_rules` 里 id=6 那一行，63 字符，sha256 前 16 位
# ``e9d32f1e00b0e9e2``）。**不要凭记忆改写**：早先的版本写成 ``"探花|招募"``（审计报告里的
# 截断转述），指纹与生产实际不符 → 守卫会把真·生产规则也跳过，迁移在本部署里变成永不生效
# 的死代码；注释与事实不符。改这里必须用生产库里的原值重新算指纹并同步改用例。
_PRODUCTION_RULE_6_PATTERN = (
    r"(?i)(招募?探花|收探花|探花(视频|资源)|提供设备[^\n。]{0,12}(收|买|收购|结算)|(收|买)探花视频)"
)


def moderation_rule_pattern_fingerprint(pattern: str) -> str:
    """规则正文的指纹，用来确认"这一行确实是那条生产规则"。

    归一化只做 ``strip()`` + ``casefold()``：本地匹配一律带 ``IGNORECASE``，所以
    大小写差异本来就不是另一条规则；空白只去首尾，**不折叠中间的空白**——``"a  b"``
    和 ``"a b"`` 在正则里并不等价，宁可对不上（跳过）也不误升级别人。
    """

    normalized = str(pattern or "").strip().casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class _ScanScopeUpgrade:
    """一条"必须升级扫描范围"的规则，连同**确认它是它自己**所需的全部条件。"""

    rule_id: int
    rule_type: str
    action: str
    scope: str
    #: ``moderation_rule_pattern_fingerprint`` 算出的规则正文指纹
    pattern_fingerprint: str


# 一次性生产配置升级：规则 #6 是部署时用 Mini App 建的硬规则（regex + ban，
# 「探花招募族」），它必须同时扫「被引用的正文」和「机器人生成的图片描述」——
# 广告正文常常只存在于被引用/转发的消息或截图里。列默认值仍是 ``message``，
# 其余老规则（#1–#5 等）行为不变。
#
# F-011：原来这里只按 **id + 类型 + 动作** 匹配，于是**在 id=6 含义不同的部署里**
# 会把别人的规则静默升级成"正文 + 引用 + 图片描述"；引文里常含广告词，等于批量
# 误删/误封。现在每条升级都多一道**内容核对**：类型、动作和规则正文指纹三者全中
# 才动手，对不上就跳过并留 INFO 说明跳过原因。整体还可以用
# ``Settings.legacy_scan_scope_migration_enabled``（默认 True = 今天的行为）显式关掉。
_MODERATION_SCAN_SCOPE_UPGRADES: tuple[_ScanScopeUpgrade, ...] = (
    _ScanScopeUpgrade(
        rule_id=6,
        rule_type="regex",
        action="ban",
        scope="message+quote+vision",
        pattern_fingerprint=moderation_rule_pattern_fingerprint(
            _PRODUCTION_RULE_6_PATTERN
        ),
    ),
)


async def _sqlite_upgrade_moderation_rule_scan_scopes(
    conn, *, enabled: bool = True
) -> int:
    """把已知的生产规则升级到需要的扫描范围（幂等，可重复启动）。

    返回被升级的行数，方便启动日志与迁移测试断言。只动仍是默认值
    （``message``/NULL/空）的行，已经手工配置过的规则不会被覆盖。

    ``enabled=False`` 时一段写入都不做（显式开关；默认 ``True``，与今天一致）。

    F-011：动手之前先**核对这一行确实是那条生产规则**——``id`` 只用来定位候选行，
    真正的判据是 类型 + 动作 + 规则正文指纹。对不上的行一律跳过，并且只记
    指纹（不记规则正文，规则正文是管理员自由文本）。
    """

    if not enabled:
        log.info(
            "审核规则扫描范围的一次性升级已通过开关关闭"
            "（legacy_scan_scope_migration_enabled=false）"
        )
        return 0

    changed = 0
    for upgrade in _MODERATION_SCAN_SCOPE_UPGRADES:
        candidate = (
            await conn.execute(
                text(
                    "SELECT pattern FROM moderation_rules "
                    "WHERE id = :rule_id AND rule_type = :rule_type AND action = :action"
                ),
                {
                    "rule_id": int(upgrade.rule_id),
                    "rule_type": upgrade.rule_type,
                    "action": upgrade.action,
                },
            )
        ).first()
        if candidate is None:
            log.info(
                "跳过审核规则扫描范围升级: rule_id=%s 没有同类型同动作的规则"
                "（该 id 含义不同或行不存在），不改任何行",
                upgrade.rule_id,
            )
            continue
        fingerprint = moderation_rule_pattern_fingerprint(str(candidate[0] or ""))
        if fingerprint != upgrade.pattern_fingerprint:
            log.info(
                "跳过审核规则扫描范围升级: rule_id=%s 的规则正文指纹与已知生产规则不同"
                "（expected=%s actual=%s），不静默放大它的扫描范围",
                upgrade.rule_id,
                upgrade.pattern_fingerprint,
                fingerprint,
            )
            continue
        result = await conn.execute(
            text(
                "UPDATE moderation_rules SET scan_scope = :scope "
                "WHERE id = :rule_id AND rule_type = :rule_type "
                "AND action = :action "
                "AND (scan_scope IS NULL OR TRIM(scan_scope) = '' "
                "OR scan_scope = 'message')"
            ),
            {
                "scope": upgrade.scope,
                "rule_id": int(upgrade.rule_id),
                "rule_type": upgrade.rule_type,
                "action": upgrade.action,
            },
        )
        changed += int(result.rowcount or 0)
    if changed:
        log.info(
            "Migrated: upgraded %s moderation rule(s) to the production scan scope",
            changed,
        )
    return changed


async def _sqlite_migrate_user_fact_revisions(conn) -> bool:
    """C3：老库的 ``user_facts`` 补修订号与人工纠错/可信 thread 列（幂等）。

    ``revision`` 用**常量**默认值补列（SQLite 的 ``ADD COLUMN ... NOT NULL
    DEFAULT 1`` 允许），再显式回填 ``NULL → 1``：旧行因此拿到明确的初始版本 1，
    而不是 NULL、也不是拿时间戳冒充版本。``source_thread_id`` / ``corrected_by``
    / ``corrected_at`` 一律可空 —— 旧行没有可信 thread、没被人工纠错过，NULL
    就是"没有"，**不许捏造**。
    """

    if not await _sqlite_table_exists(conn, "user_facts"):
        return False
    changed = await _sqlite_ensure_column(
        conn,
        "user_facts",
        "revision",
        "revision INTEGER NOT NULL DEFAULT 1",
    )
    changed |= await _sqlite_ensure_column(
        conn,
        "user_facts",
        "source_thread_id",
        "source_thread_id BIGINT",
    )
    changed |= await _sqlite_ensure_column(
        conn,
        "user_facts",
        "corrected_by",
        "corrected_by BIGINT",
    )
    changed |= await _sqlite_ensure_column(
        conn,
        "user_facts",
        "corrected_at",
        "corrected_at DATETIME",
    )
    await conn.execute(
        text("UPDATE user_facts SET revision = 1 WHERE revision IS NULL")
    )
    return changed


async def init_db(
    url: str = "sqlite+aiosqlite:///./data/bot.db",
    *,
    legacy_scan_scope_migration_enabled: bool = True,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    """Create engine, ensure tables exist, return engine + session factory.

    ``legacy_scan_scope_migration_enabled``（F-011 的显式开关）只控制
    ``_sqlite_upgrade_moderation_rule_scan_scopes``：默认 ``True`` = 今天的行为
    （确认是那条生产规则的行照旧升级）。
    """
    parsed_url, sqlite_path = _normalize_database_url(url)
    is_sqlite = parsed_url.drivername.startswith("sqlite")
    if sqlite_path is not None:
        sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        _warn_about_sqlite_shadow_paths(sqlite_path)

    engine_kwargs: dict[str, Any] = {
        "echo": False,
        "hide_parameters": True,
        "connect_args": {"timeout": _SQLITE_TIMEOUT_SECONDS} if is_sqlite else {},
    }
    if is_sqlite and str(parsed_url.database or "") not in {"", ":memory:"}:
        # Reserved critical/security update workers need read connections even
        # when ordinary handlers are busy. Writers remain serialized by the
        # priority-aware process lock, so extra connections do not create extra
        # concurrent SQLite writers.
        engine_kwargs.update(
            pool_size=16,
            max_overflow=16,
            # Critical workers must fail fast into durable retry/self-heal
            # instead of sitting behind ordinary connection holders for 30s.
            pool_timeout=1.0,
        )
    engine = create_async_engine(parsed_url, **engine_kwargs)

    if is_sqlite:
        @event.listens_for(engine.sync_engine, "connect")
        def _configure_sqlite_connection(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
                cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute("PRAGMA journal_size_limit=67108864")
                # This value is per connection. The enlarged pool protects
                # critical/security readers from ordinary-worker starvation,
                # so keep each cache modest to avoid a large aggregate RSS.
                cursor.execute("PRAGMA cache_size=-2048")
            finally:
                cursor.close()
            if sqlite_path is not None:
                _restrict_sqlite_file_permissions(sqlite_path)

    async with engine.begin() as conn:
        if is_sqlite:
            # New ORM indexes may reference columns added by an intermediate
            # release.  Add those columns before ``create_all`` attempts to
            # create the indexes on an already-existing table.
            if await _sqlite_table_exists(conn, "webhook_inbox_updates"):
                await _sqlite_ensure_column(
                    conn,
                    "webhook_inbox_updates",
                    "priority",
                    "priority INTEGER NOT NULL DEFAULT 100",
                )
                await _sqlite_ensure_column(
                    conn,
                    "webhook_inbox_updates",
                    "auth_candidate",
                    "auth_candidate BOOLEAN NOT NULL DEFAULT 0",
                )
                # Repair intermediate/manual schemas where the column existed
                # but allowed NULL. Recovery partitions use exact boolean
                # predicates, so leaving NULL would make a durable row invisible.
                await conn.execute(
                    text(
                        "UPDATE webhook_inbox_updates "
                        "SET auth_candidate = 0 WHERE auth_candidate IS NULL"
                    )
                )
                await _sqlite_ensure_column(
                    conn,
                    "webhook_inbox_updates",
                    "next_attempt_at",
                    "next_attempt_at DATETIME",
                )
                await _sqlite_ensure_column(
                    conn,
                    "webhook_inbox_updates",
                    "dead_lettered_at",
                    "dead_lettered_at DATETIME",
                )
            if await _sqlite_table_exists(conn, "telegram_delete_jobs"):
                await _sqlite_migrate_telegram_delete_jobs(conn)
        await conn.run_sync(Base.metadata.create_all)
        if is_sqlite:
            # B13a 返工 R1：运营 run 的「预览目标快照」列。新库由 create_all 直接建，
            # 老库靠这里补；``operations_business_receipts`` 是**新表**，create_all
            # 已经建好，重复执行是空操作。
            await _sqlite_ensure_column(
                conn, "operations_runs", "target_keys", "target_keys JSON"
            )
            # B13b：确认那一刻的按群策略版本（来源切换 / 周期计划改动后旧确认
            # 必须在真实不可逆准入被挡住）。老库补列，新库由 create_all 建好。
            await _sqlite_ensure_column(
                conn, "operations_runs", "policy_revision", "policy_revision INTEGER NOT NULL DEFAULT 0"
            )
        if is_sqlite:
            # B13b：按群执行来源/周期计划是**新表**（create_all 建），但已存在的库
            # 上 create_all 不补索引，唯一键必须显式建（同其它显式索引的做法）。
            await _sqlite_ensure_group_task_policy_unique_key(conn)
        if is_sqlite:
            # C3：长期事实的修订号 / 可信 thread / 人工纠错标记。老库靠这里补列，
            # 新库由 create_all 直接建好；重复执行是空操作。
            await _sqlite_migrate_user_fact_revisions(conn)
        if is_sqlite:
            # 配置变更历史：表由 create_all 建，索引必须显式补（create_all 对
            # 已存在的表不补索引）。
            await _sqlite_ensure_runtime_config_history_indexes(conn)
        if is_sqlite:
            # 永久备忘的 (group_id, content) 唯一键：同 create_all 的其它索引，
            # 已存在的表不会被补，必须显式建。
            await _sqlite_ensure_group_permanent_memory_unique_key(conn)
        if is_sqlite:
            # B-27：老库的 checkin_reminder_posts 补 delivered_at（可空）。
            # NULL = "这条占位从没确认送达"，与「刚 claim 正在发」同义，靠
            # created_at 宽限期区分（见 checkin_reminder.reap_stale_reminder_slots）。
            await _sqlite_ensure_column(
                conn,
                "checkin_reminder_posts",
                "delivered_at",
                "delivered_at DATETIME",
            )
        if is_sqlite:
            # 老库（已建过 group_summaries 的部署）补保护字段：默认 -1 = "无保护数据"，
            # 前台据此把旧摘要判失效并重建，绝不沿用没有来源保护的摘要。
            await _sqlite_ensure_column(
                conn,
                "group_summaries",
                "source_revision",
                "source_revision INTEGER NOT NULL DEFAULT -1",
            )
            await _sqlite_install_archive_revision_triggers(conn)
        if is_sqlite:
            await _sqlite_ensure_column(
                conn,
                "authorized_groups",
                "bot_present",
                "bot_present BOOLEAN NOT NULL DEFAULT 1",
            )
            # 第 2 期：贴纸库扩成通用素材库（sticker/photo/animation）。
            # 全部走 ``_sqlite_ensure_column``：老库（只有贴纸列）与重复启动都幂等，
            # 不加回填脚本，旧行靠列默认值读成 "sticker"。
            await _sqlite_ensure_column(
                conn,
                "sticker_library",
                "media_type",
                "media_type VARCHAR(16) NOT NULL DEFAULT 'sticker'",
            )
            await _sqlite_ensure_column(
                conn,
                "sticker_library",
                "mime_type",
                "mime_type VARCHAR(64) NOT NULL DEFAULT ''",
            )
            await _sqlite_ensure_column(
                conn,
                "sticker_library",
                "width",
                "width INTEGER NOT NULL DEFAULT 0",
            )
            await _sqlite_ensure_column(
                conn,
                "sticker_library",
                "height",
                "height INTEGER NOT NULL DEFAULT 0",
            )
            await _sqlite_ensure_column(
                conn,
                "sticker_library",
                "file_unique_id",
                "file_unique_id VARCHAR(255) NOT NULL DEFAULT ''",
            )
            # 第 3 期：异步识图入库的幂等账本。唯一索引在 ``create_all`` 里建，
            # 这里只为"表已存在但索引缺失"的中间态兜一次底。
            if await _sqlite_table_exists(conn, "media_ingest_log"):
                await conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS "
                        "ix_media_ingest_group_unique "
                        "ON media_ingest_log (group_id, file_unique_id)"
                    )
                )
                await conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS "
                        "ix_media_ingest_message_unique "
                        "ON media_ingest_log (group_id, telegram_message_id) "
                        "WHERE telegram_message_id > 0"
                    )
                )
            await conn.execute(
                text(
                    "UPDATE authorized_groups SET bot_present = 1 "
                    "WHERE bot_present IS NULL"
                )
            )
            # Ensure message_vectors schema keeps compatibility with previous versions.
            await _sqlite_ensure_column(
                conn,
                "message_vectors",
                "role",
                "role VARCHAR(16) NOT NULL DEFAULT 'user'",
            )
            await _sqlite_ensure_column(
                conn,
                "message_vectors",
                "content",
                "content TEXT NOT NULL DEFAULT ''",
            )
            await _sqlite_ensure_column(
                conn,
                "message_vectors",
                "embedding",
                "embedding BLOB",
            )
            await _sqlite_ensure_column(
                conn,
                "message_vectors",
                "sender_id",
                "sender_id BIGINT",
            )
            await _sqlite_ensure_column(
                conn,
                "message_vectors",
                "sender_name",
                "sender_name TEXT NOT NULL DEFAULT ''",
            )
            await _sqlite_ensure_column(
                conn,
                "message_vectors",
                "message_type",
                "message_type VARCHAR(64) NOT NULL DEFAULT 'text'",
            )
            # 系统写入的身份快照（is_owner / trusted_source）。历史重建的身份与信任
            # 只认这一列，绝不从正文前缀推断（F-002）。旧行留空 = 按 member 处理。
            await _sqlite_ensure_column(
                conn,
                "message_vectors",
                "extra_metadata",
                "extra_metadata JSON NOT NULL DEFAULT '{}'",
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_message_vectors_group_created "
                    "ON message_vectors (group_id, created_at)"
                )
            )
            await _sqlite_migrate_message_vector_timestamps(conn)
            await _sqlite_migrate_ledger_created_at_clock(conn)
            await _sqlite_ensure_message_vector_unique_key(conn)
            for archive_index_sql in (
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "ix_group_message_archive_group_message_key "
                "ON group_message_archive (group_id, message_key)",
                "CREATE INDEX IF NOT EXISTS "
                "ix_group_message_archive_group_sent_id "
                "ON group_message_archive (group_id, sent_at, id)",
                "CREATE INDEX IF NOT EXISTS "
                "ix_group_message_archive_group_telegram_message "
                "ON group_message_archive (group_id, telegram_message_id)",
                "CREATE INDEX IF NOT EXISTS "
                "ix_group_message_archive_group_reply_to_message "
                "ON group_message_archive (group_id, reply_to_message_id)",
            ):
                await conn.execute(text(archive_index_sql))
            await _sqlite_backfill_group_message_archive(conn)
            await _sqlite_ensure_group_message_archive_fts(conn)
            # C3：老库的 ``user_facts`` 缺 revision/source_thread_id/corrected_*。
            # 必须在任何 ORM 读取**之前**补列（``create_all`` 不会给已存在的表补列），
            # 也必须在 FTS 投影之前，让影子表与触发器面对的是完整源表。
            await _sqlite_migrate_user_facts_legacy_columns(conn)
            # 第 4 期：长期记忆（``user_facts``）的 FTS5 影子表，建法同上一行。
            await _sqlite_ensure_user_facts_fts(conn)
            await _sqlite_ensure_group_message_archive_embeddings(conn)
            await _sqlite_migrate_join_verifications(conn)
            await _sqlite_ensure_column(
                conn,
                "join_verifications",
                "kind",
                "kind VARCHAR(32) NOT NULL DEFAULT 'join'",
            )
            await _sqlite_ensure_column(
                conn,
                "join_verifications",
                "provider",
                "provider VARCHAR(32) NOT NULL DEFAULT 'turnstile'",
            )
            await _sqlite_ensure_column(
                conn,
                "join_verifications",
                "reason",
                "reason TEXT NOT NULL DEFAULT ''",
            )
            await _sqlite_migrate_join_verification_autoincrement(conn)
            await _sqlite_ensure_column(
                conn,
                "join_verifications",
                "status",
                "status VARCHAR(16) NOT NULL DEFAULT 'pending'",
            )
            await _sqlite_ensure_column(
                conn,
                "join_verifications",
                "lease_until",
                "lease_until DATETIME",
            )
            await _sqlite_ensure_column(
                conn,
                "join_verifications",
                "ban_on_timeout",
                "ban_on_timeout BOOLEAN NOT NULL DEFAULT 0",
            )
            await _sqlite_ensure_column(
                conn,
                "join_verifications",
                "private_message_id",
                "private_message_id BIGINT NOT NULL DEFAULT 0",
            )
            # Older moderation challenges did not preserve the originating
            # rule action, so they cannot be distinguished safely. Run this
            # cleanup on every startup: SQLite may have committed ADD COLUMN
            # before a crash prevented the first cleanup pass from completing.
            legacy_release = await conn.execute(
                text(
                    "UPDATE join_verifications "
                    "SET ban_on_timeout = 0, status = 'unbanning', "
                    "lease_until = datetime('now', '-1 second') "
                    "WHERE kind = 'moderation' "
                    "AND COALESCE(ban_on_timeout, 0) = 0 "
                    "AND status IN ('preparing', 'pending', 'enforcing', 'releasing')"
                )
            )
            if int(legacy_release.rowcount or 0):
                log.warning(
                    "Migrated: queued %s moderation challenges without ban "
                    "authorization for safe release",
                    int(legacy_release.rowcount or 0),
                )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_join_verifications_status_lease "
                    "ON join_verifications (status, lease_until)"
                )
            )
            await _sqlite_migrate_profile_screen_scope(conn)
            await _sqlite_cleanup_stale_group_admins(conn)
            await _sqlite_migrate_admin_authorization_fk(conn)
            await _sqlite_cleanup_orphan_vote_ban_votes(conn)
            await _sqlite_repair_missing_group_parents(conn)
            await _sqlite_migrate_violation_rule_fk(conn)
            await _sqlite_migrate_moderation_replay(conn)
            # 预算预留行新增完整价格快照列（老库平滑升级）。
            await _sqlite_ensure_column(
                conn,
                "group_budget_reservations",
                "price_snapshot",
                "price_snapshot JSON",
            )
            # 告警事件新增「已开始发送」列：租约恢复据此区分可重发与 unknown。
            await _sqlite_ensure_column(
                conn,
                "budget_alert_events",
                "dispatch_started",
                "dispatch_started BOOLEAN NOT NULL DEFAULT 0",
            )
            # operation 额度按 feature 分别报 -> 唯一键必须含 feature。
            # 老库上的旧索引只有 (群,日,类型,档)：不重建的话 tts 与 search 会
            # 互吞掉对方的一条告警。只改 ORM metadata 不会碰老库的索引。
            #
            # DDL 必须走 exec_driver_sql：conn.execute 会把裸字符串当成语句对象
            # 处理（'str' object has no attribute '_execute_on_connection'）。
            await _sqlite_ensure_column(
                conn,
                "budget_alert_events",
                "feature",
                "feature TEXT NOT NULL DEFAULT ''",
            )
            await conn.exec_driver_sql(
                "DROP INDEX IF EXISTS ux_budget_alert_daily_threshold"
            )
            await conn.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_budget_alert_daily_threshold "
                "ON budget_alert_events "
                "(group_id, budget_date, limit_kind, feature, threshold_kind)"
            )
            await _sqlite_ensure_column(
                conn,
                "group_members",
                "patrol_hash",
                "patrol_hash VARCHAR(64) NOT NULL DEFAULT ''",
            )
            # Vote-ban tables may already exist from an earlier development
            # build. Keep them forward-compatible with the richer audit data.
            await _sqlite_ensure_column(
                conn,
                "vote_ban_sessions",
                "evidence",
                "evidence TEXT NOT NULL DEFAULT ''",
            )
            await _sqlite_ensure_column(
                conn,
                "vote_ban_sessions",
                "source",
                "source VARCHAR(32) NOT NULL DEFAULT 'command'",
            )
            await _sqlite_ensure_column(
                conn,
                "vote_ban_sessions",
                "target_message_id",
                "target_message_id BIGINT NOT NULL DEFAULT 0",
            )
            await _sqlite_ensure_column(
                conn,
                "vote_ban_sessions",
                "pin_message",
                "pin_message BOOLEAN NOT NULL DEFAULT 0",
            )
            await _sqlite_ensure_column(
                conn,
                "vote_ban_sessions",
                "enforcing_started_at",
                "enforcing_started_at DATETIME",
            )
            await _sqlite_ensure_column(
                conn,
                "vote_ban_sessions",
                "resolution",
                "resolution VARCHAR(16) NOT NULL DEFAULT ''",
            )
            await _sqlite_ensure_column(
                conn,
                "vote_ban_sessions",
                "resolver_user_id",
                "resolver_user_id BIGINT NOT NULL DEFAULT 0",
            )
            await _sqlite_ensure_column(
                conn,
                "vote_ban_sessions",
                "resolver_display",
                "resolver_display VARCHAR(255) NOT NULL DEFAULT ''",
            )
            await _sqlite_ensure_vote_ban_open_index(conn)
            # Hot-path/recovery indexes added after the initial schema shipped.
            # ``create_all`` does not add indexes to an existing SQLite table,
            # so keep these idempotent upgrade statements here.
            for index_sql in (
                "CREATE INDEX IF NOT EXISTS ix_moderation_rules_group_enabled_id "
                "ON moderation_rules (group_id, enabled, id)",
                "CREATE INDEX IF NOT EXISTS ix_violations_group_user_ban "
                "ON violations (group_id, user_id, ban_enforced)",
                "CREATE INDEX IF NOT EXISTS ix_ban_audit_group_id_desc "
                "ON ban_audit_events (group_id, id)",
                "CREATE INDEX IF NOT EXISTS ix_join_verifications_status_deadline "
                "ON join_verifications (status, deadline_at)",
                "CREATE INDEX IF NOT EXISTS ix_vote_ban_status_deadline "
                "ON vote_ban_sessions (status, deadline_at)",
                "CREATE INDEX IF NOT EXISTS ix_message_vectors_group_row "
                "ON message_vectors (group_id, id)",
                # F-030：已有的库里 member_checkins 只有
                # (group_id, user_id, checkin_date) 唯一索引，按日期过滤的每日
                # 提醒只能全表扫。``create_all`` 不会给已存在的表补索引，必须
                # 在这里用幂等语句建，老库启动即生效。
                "CREATE INDEX IF NOT EXISTS ix_member_checkins_group_day "
                "ON member_checkins (group_id, checkin_date)",
                # F-032：violations 原来只有 (group_id, user_id, ban_enforced) 与
                # (group_id, source_message_id) 两个索引，审核质量报表按时间窗口统计
                # 时每次都全表扫。和 F-030 同理，create_all 不会给已存在的表补索引。
                "CREATE INDEX IF NOT EXISTS ix_violations_group_created_at "
                "ON violations (group_id, created_at)",
                # 按群成本明细台账：表由 create_all 建，索引按惯例在这里幂等补齐
                # （半发版可能出现"有表没索引"）。
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_llm_cost_daily_key "
                "ON llm_cost_daily (usage_date, scope, group_id, purpose, "
                "stage, provider, model)",
                "CREATE INDEX IF NOT EXISTS ix_llm_cost_daily_group_day "
                "ON llm_cost_daily (group_id, usage_date)",
                # 接入申请：单群仅一条有效 pending。部分唯一索引 create_all 会建，
                # 这里再声明一次是为了让"老库里已经建过同名表"的半发版也能补上。
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_group_onboarding_open_request "
                "ON group_onboarding_requests (group_id) WHERE status = 'pending'",
                "CREATE INDEX IF NOT EXISTS ix_group_onboarding_group_created "
                "ON group_onboarding_requests (group_id, created_at)",
                "CREATE INDEX IF NOT EXISTS ix_group_onboarding_applicant_created "
                "ON group_onboarding_requests (applicant_id, created_at)",
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_group_onboarding_request_id "
                "ON group_onboarding_requests (request_id)",
            ):
                await conn.execute(text(index_sql))
            # 审核规则的扫描范围：列存在性 + 老数据默认值 + 生产规则的一次性升级。
            await _sqlite_ensure_column(
                conn,
                "moderation_rules",
                "scan_scope",
                "scan_scope VARCHAR(32) NOT NULL DEFAULT 'message'",
            )
            await conn.execute(
                text(
                    "UPDATE moderation_rules SET scan_scope = 'message' "
                    "WHERE scan_scope IS NULL OR TRIM(scan_scope) = ''"
                )
            )
            await _sqlite_upgrade_moderation_rule_scan_scopes(
                conn, enabled=legacy_scan_scope_migration_enabled
            )
            await _sqlite_ensure_column(
                conn,
                "keyword_replies",
                "buttons",
                "buttons JSON NOT NULL DEFAULT '[]'",
            )
            await _sqlite_ensure_column(
                conn,
                "keyword_replies",
                "disable_link_preview",
                "disable_link_preview BOOLEAN NOT NULL DEFAULT 1",
            )
            await conn.execute(
                text(
                    "UPDATE keyword_replies SET disable_link_preview = 1 "
                    "WHERE disable_link_preview IS NULL"
                )
            )
            await _sqlite_ensure_column(
                conn,
                "scheduled_messages",
                "buttons",
                "buttons JSON NOT NULL DEFAULT '[]'",
            )
            await _sqlite_ensure_column(
                conn,
                "scheduled_messages",
                "disable_link_preview",
                "disable_link_preview BOOLEAN NOT NULL DEFAULT 1",
            )
            await conn.execute(
                text(
                    "UPDATE scheduled_messages SET disable_link_preview = 1 "
                    "WHERE disable_link_preview IS NULL"
                )
            )
            await _sqlite_ensure_column(
                conn,
                "webhook_inbox_updates",
                "priority",
                "priority INTEGER NOT NULL DEFAULT 100",
            )
            await _sqlite_ensure_column(
                conn,
                "webhook_inbox_updates",
                "auth_candidate",
                "auth_candidate BOOLEAN NOT NULL DEFAULT 0",
            )
            await _sqlite_ensure_column(
                conn,
                "webhook_inbox_updates",
                "next_attempt_at",
                "next_attempt_at DATETIME",
            )
            await _sqlite_ensure_column(
                conn,
                "webhook_inbox_updates",
                "dead_lettered_at",
                "dead_lettered_at DATETIME",
            )
            await conn.execute(
                text("DROP INDEX IF EXISTS ix_webhook_inbox_completed_lease")
            )
            if not await _sqlite_named_index_matches(
                conn,
                table="webhook_inbox_updates",
                name="ix_webhook_inbox_recovery",
                columns=(
                    "priority",
                    "auth_candidate",
                    "completed_at",
                    "dead_lettered_at",
                    "next_attempt_at",
                    "lease_until",
                ),
                unique=False,
            ):
                await conn.execute(
                    text("DROP INDEX IF EXISTS ix_webhook_inbox_recovery")
                )
                await conn.execute(
                    text(
                        "CREATE INDEX ix_webhook_inbox_recovery "
                        "ON webhook_inbox_updates "
                        "(priority, auth_candidate, completed_at, dead_lettered_at, "
                        "next_attempt_at, lease_until)"
                    )
                )
            for index_name, column_name in (
                ("ix_webhook_inbox_completed_retention", "completed_at"),
                ("ix_webhook_inbox_dead_letter_retention", "dead_lettered_at"),
            ):
                if not await _sqlite_named_index_matches(
                    conn,
                    table="webhook_inbox_updates",
                    name=index_name,
                    columns=(column_name,),
                    unique=False,
                ):
                    await conn.execute(text(f"DROP INDEX IF EXISTS {index_name}"))
                    await conn.execute(
                        text(
                            f"CREATE INDEX {index_name} "
                            f"ON webhook_inbox_updates ({column_name})"
                        )
                    )
            await _sqlite_validate_foreign_keys(conn)

    if sqlite_path is not None:
        _restrict_sqlite_file_permissions(sqlite_path)

    session_factory = async_sessionmaker(
        engine,
        class_=SQLiteSafeAsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    def _database_liveness_probe() -> tuple[bool, str]:
        """C3-05：真的打一条查询，而不是只读连接池计数器。

        过去 ``database_pool_health_snapshot`` 只统计 checkedout/overflow 这些
        **计数器**，所以 DB 文件损坏、磁盘满、锁死、WAL 异常时 ``/healthz`` 照样
        200——对最需要它的故障是瞎的，compose 的 healthcheck 同样发现不了。

        ``resource_health_snapshot()`` 是同步的、而引擎是 async 的（``sync_engine``
        离开协程会抛 ``MissingGreenlet``），所以这里用 stdlib ``sqlite3`` 开一条
        **只读**短连接跑 ``SELECT 1``：它是独立连接，因此文件级故障同样会暴露。
        内存库（``sqlite_path is None``）没有独立文件可探，跳过并保持原口径。
        """

        if sqlite_path is None:
            return True, ""
        probe: sqlite3.Connection | None = None
        try:
            probe = sqlite3.connect(
                f"file:{sqlite_path}?mode=ro",
                uri=True,
                timeout=_DB_LIVENESS_PROBE_TIMEOUT_SECONDS,
            )
            probe.execute("SELECT 1").fetchone()
        except Exception as exc:  # noqa: BLE001 - 任何失败都等于"不健康"
            return False, f"{type(exc).__name__}: {exc}"[:200]
        finally:
            if probe is not None:
                try:
                    probe.close()
                except Exception:  # noqa: BLE001 - 关闭失败不影响判定
                    pass
        return True, ""

    def database_pool_health_snapshot() -> dict[str, Any]:
        pool = engine.sync_engine.pool
        checked_out_fn = getattr(pool, "checkedout", None)
        size_fn = getattr(pool, "size", None)
        overflow_fn = getattr(pool, "overflow", None)
        checked_out = int(checked_out_fn()) if callable(checked_out_fn) else 0
        base_size = int(size_fn()) if callable(size_fn) else 0
        overflow = int(overflow_fn()) if callable(overflow_fn) else 0
        max_overflow = max(0, int(getattr(pool, "_max_overflow", 0) or 0))
        capacity = max(1, base_size + max_overflow)
        ratio = checked_out / capacity
        probe_ok, probe_error = _database_liveness_probe()
        return {
            "ok": probe_ok and ratio < 0.80,
            "fatal": probe_ok and ratio >= 0.95,
            "probe_ok": probe_ok,
            "checked_out": checked_out,
            "pool_size": base_size,
            "overflow": overflow,
            "max_overflow": max_overflow,
            "capacity": capacity,
            "utilization": round(ratio, 4),
            "error": probe_error,
        }

    register_resource_health_provider("database_pool", database_pool_health_snapshot)
    log.info(
        "Database initialized: %s",
        engine.url.render_as_string(hide_password=True),
    )
    return engine, session_factory
