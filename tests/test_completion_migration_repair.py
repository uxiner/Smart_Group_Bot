"""C 线补丁：最小关闭 ``user_facts`` legacy 迁移阻断（真 init_db + 真 SQLite）。

红检口径（本文件应当能抓住的**真实**产品缺陷）：老库的 ``user_facts`` 表缺
``revision`` / ``source_thread_id`` / ``corrected_by`` / ``corrected_at`` 时，
``Base.metadata.create_all`` 只建**缺失的表**、不会给已存在的表补列，于是
``init_db`` 正常返回、第一条 ``SELECT ... FROM user_facts`` 却直接
``sqlite3.OperationalError: no such column: user_facts.revision``（父红日志
``parent-migration-original-red.log`` 即此形态）。

验收口径：只用真 SQLite 文件 + ``init_db`` 真启动 + stdlib ``sqlite3`` 回读，
不静态读源码、不 mock 数据库、不跳过任何断言。被测产品的迁移入口必须做到：
补列、旧行修订号回填 1、**不重置**已有 >1 的修订号、正文/指纹/来源链/纠错审计
原值保全、重复启动幂等、FTS 投影与触发器仍可写读、DDL 失败时 ``init_db``
明确失败而不是返回一个缺列的残库。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError

from bot.db import engine as engine_module
from bot.db.engine import init_db
from bot.db.models import UserFact, UserFactCorrection

C3_COLUMNS = ("revision", "source_thread_id", "corrected_by", "corrected_at")

#: 迁移前的真实表形状（``create_all`` 时代的 user_facts 去掉 C3 四列）。
_LEGACY_COLUMN_SQL = (
    "id INTEGER NOT NULL",
    "scope VARCHAR(16) NOT NULL",
    "scope_id BIGINT NOT NULL",
    "subject_user_id BIGINT NOT NULL",
    "fact_text VARCHAR(200) NOT NULL",
    "category VARCHAR(16) NOT NULL",
    "confidence INTEGER NOT NULL",
    "source_kind VARCHAR(16) NOT NULL",
    "source_message_id BIGINT",
    "evidence_excerpt VARCHAR(200) NOT NULL",
    "fingerprint VARCHAR(64) NOT NULL",
    "first_seen_at DATETIME DEFAULT (CURRENT_TIMESTAMP) NOT NULL",
    "last_confirmed_at DATETIME DEFAULT (CURRENT_TIMESTAMP) NOT NULL",
    "confirm_count INTEGER NOT NULL",
    "expires_at DATETIME",
    "status VARCHAR(16) NOT NULL",
    "superseded_by BIGINT",
    "created_at DATETIME DEFAULT (CURRENT_TIMESTAMP) NOT NULL",
)

_C3_COLUMN_SQL = {
    "revision": "revision INTEGER NOT NULL DEFAULT 1",
    "source_thread_id": "source_thread_id BIGINT",
    "corrected_by": "corrected_by BIGINT",
    "corrected_at": "corrected_at DATETIME",
}

_GROUP_ID = -1001234567890
_OTHER_GROUP_ID = -1009999999999
_MEMBER_ID = 777
_SOURCE_MESSAGE_ID = 55

#: 临时目录放在**本根**（``.migration-repair-tmp/``）而不是系统 /tmp。
_TEMP_ROOT = Path(__file__).resolve().parents[1] / ".migration-repair-tmp"


def tearDownModule() -> None:
    shutil.rmtree(_TEMP_ROOT, ignore_errors=True)


def _legacy_row(**overrides):
    """一行真实旧数据的默认值（覆盖项逐个用例给）。"""

    row = {
        "scope": "group",
        "scope_id": _GROUP_ID,
        "subject_user_id": _MEMBER_ID,
        "fact_text": "迁移前的事实",
        "category": "preference",
        "confidence": 60,
        "source_kind": "passive",
        "source_message_id": _SOURCE_MESSAGE_ID,
        "evidence_excerpt": "迁移前的原文证据",
        "fingerprint": "fp-legacy",
        "first_seen_at": "2026-01-01 09:00:00.000000",
        "last_confirmed_at": "2026-01-04 12:00:00.000000",
        "confirm_count": 3,
        "expires_at": None,
        "status": "active",
        "superseded_by": None,
        "created_at": "2026-01-01 09:00:00.000000",
    }
    row.update(overrides)
    return row


def _create_legacy_database(
    path: str,
    *,
    drop: tuple[str, ...] = C3_COLUMNS,
    rows: list[dict] | None = None,
    revision_nullable: bool = False,
    with_indexes: bool = True,
) -> None:
    """造一个**真**旧库：``user_facts`` 缺 ``drop`` 里的列，没有 FTS、没有纠错表。"""

    columns = list(_LEGACY_COLUMN_SQL)
    for name, column_sql in _C3_COLUMN_SQL.items():
        if name in drop:
            continue
        columns.append("revision INTEGER" if name == "revision" and revision_nullable else column_sql)
    ddl = "CREATE TABLE user_facts (" + ", ".join(columns) + ", PRIMARY KEY (id))"
    with sqlite3.connect(path) as conn:
        conn.execute(ddl)
        if with_indexes:
            # 真实旧库在当初建表时就带了这些索引：迁移不许丢。
            conn.execute(
                "CREATE UNIQUE INDEX ix_user_facts_scope_subject_fingerprint "
                "ON user_facts (scope, scope_id, subject_user_id, fingerprint)"
            )
            conn.execute(
                "CREATE INDEX ix_user_facts_scope_subject_status "
                "ON user_facts (scope, scope_id, subject_user_id, status)"
            )
            conn.execute(
                "CREATE INDEX ix_user_facts_created_at ON user_facts (created_at)"
            )
        for row in rows or []:
            names = sorted(row)
            placeholders = ", ".join("?" for _ in names)
            conn.execute(
                f"INSERT INTO user_facts ({', '.join(names)}) VALUES ({placeholders})",
                [row[name] for name in names],
            )
        conn.commit()


def _rebuild_existing_as_legacy(path: str, *, drop: tuple[str, ...] = C3_COLUMNS) -> None:
    """把已存在的 ``user_facts`` 原地降级成缺列旧表（真旧库形状）。

    列定义从 ``PRAGMA table_info`` 重建，不依赖建表 SQL 的换行格式；纠错审计表与
    FTS 影子表**不动**，用来验证迁移不会连带破坏它们。
    """

    with sqlite3.connect(path) as conn:
        info = list(conn.execute("PRAGMA table_info(user_facts)"))
        keep = [row for row in info if row[1] not in drop]
        definitions = []
        for _cid, name, column_type, not_null, default, _primary_key in keep:
            definition = f"{name} {column_type or 'TEXT'}"
            if not_null:
                definition += " NOT NULL"
            if default is not None:
                definition += f" DEFAULT {default}"
            definitions.append(definition)
        conn.execute("DROP TABLE IF EXISTS user_facts_legacy")
        conn.execute(
            "CREATE TABLE user_facts_legacy ("
            + ", ".join(definitions)
            + ", PRIMARY KEY (id))"
        )
        joined = ", ".join(name for _, name, *_ in keep)
        conn.execute(
            f"INSERT INTO user_facts_legacy ({joined}) SELECT {joined} FROM user_facts"
        )
        conn.execute("DROP TABLE user_facts")
        conn.execute("ALTER TABLE user_facts_legacy RENAME TO user_facts")
        conn.commit()
        present = {row[1] for row in conn.execute("PRAGMA table_info(user_facts)")}
        assert not present & set(drop), "前置条件：降级后旧库确实缺这些列"


def _columns(path: str, table: str = "user_facts") -> set[str]:
    with sqlite3.connect(path) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _object_names(path: str, *, kind: str, like: str = "%") -> set[str]:
    with sqlite3.connect(path) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type=? AND name LIKE ?",
                (kind, like),
            )
        }


class _MigrationRepairCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        _TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.temp_dir = tempfile.mkdtemp(prefix="case-", dir=_TEMP_ROOT)
        self.db_path = os.path.join(self.temp_dir, "legacy.db")
        self.url = f"sqlite+aiosqlite:///{self.db_path}"
        self._engines = []

    async def asyncTearDown(self) -> None:
        for engine in self._engines:
            await engine.dispose()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    async def _init(self):
        engine, factory = await init_db(self.url)
        self._engines.append(engine)
        return engine, factory

    async def _facts(self, factory) -> list[UserFact]:
        async with factory() as session:
            return list((await session.execute(select(UserFact))).scalars())


class FreshDatabaseTests(_MigrationRepairCase):
    async def test_fresh_database_stores_the_c3_default_revision(self) -> None:
        _engine, factory = await self._init()
        self.assertTrue(set(C3_COLUMNS) <= _columns(self.db_path))

        async with factory() as session:
            session.add(
                UserFact(
                    scope="group",
                    scope_id=_GROUP_ID,
                    subject_user_id=_MEMBER_ID,
                    fact_text="全新库的事实",
                    fingerprint="fp-fresh",
                )
            )
            await session.commit()
        with sqlite3.connect(self.db_path) as conn:
            stored = conn.execute(
                "SELECT revision, source_thread_id, corrected_by, corrected_at "
                "FROM user_facts"
            ).fetchone()
        self.assertEqual(
            stored,
            (1, None, None, None),
            "全新库的修订号必须是明确的 1，而不是 NULL",
        )


class LegacyColumnRepairTests(_MigrationRepairCase):
    async def test_every_missing_column_subset_is_repaired(self) -> None:
        subsets = (
            ("revision",),
            ("source_thread_id",),
            ("corrected_by",),
            ("corrected_at",),
            ("revision", "source_thread_id"),
            C3_COLUMNS,
        )
        for index, drop in enumerate(subsets):
            with self.subTest(drop=drop):
                path = os.path.join(self.temp_dir, f"subset-{index}.db")
                _create_legacy_database(path, drop=drop, rows=[_legacy_row()])
                self.assertEqual(
                    set(drop) - _columns(path), set(drop), "前置条件：旧库确实缺列"
                )
                engine, factory = await init_db(f"sqlite+aiosqlite:///{path}")
                self._engines.append(engine)
                self.assertTrue(
                    set(C3_COLUMNS) <= _columns(path),
                    f"缺列子集 {drop} 迁移后仍缺列：{sorted(set(C3_COLUMNS) - _columns(path))}",
                )
                facts = await self._facts(factory)
                self.assertEqual(len(facts), 1)
                self.assertEqual(int(facts[0].revision), 1)
                self.assertEqual(str(facts[0].fact_text), "迁移前的事实")
                self.assertIsNone(facts[0].source_thread_id)
                self.assertIsNone(facts[0].corrected_by)
                self.assertIsNone(facts[0].corrected_at)

    async def test_empty_legacy_table_is_repaired_and_accepts_new_rows(self) -> None:
        _create_legacy_database(self.db_path, rows=[])
        _engine, factory = await self._init()
        self.assertTrue(set(C3_COLUMNS) <= _columns(self.db_path))
        self.assertEqual(await self._facts(factory), [])

        async with factory() as session:
            row = UserFact(
                scope="private",
                scope_id=_MEMBER_ID,
                subject_user_id=_MEMBER_ID,
                fact_text="迁移后新增",
                fingerprint="fp-after",
            )
            session.add(row)
            await session.commit()
            self.assertEqual(int(row.revision), 1)

    async def test_legacy_rows_keep_every_preexisting_value(self) -> None:
        active = _legacy_row()
        superseded = _legacy_row(
            fact_text="已被替代的旧事实",
            fingerprint="fp-superseded",
            scope="private",
            scope_id=_MEMBER_ID,
            subject_user_id=_MEMBER_ID,
            category="event",
            confidence=71,
            source_kind="tool",
            source_message_id=None,
            evidence_excerpt="另一段原文证据",
            confirm_count=9,
            expires_at="2026-02-01 00:00:00.000000",
            status="superseded",
            superseded_by=1,
            first_seen_at="2025-12-31 23:59:59.000000",
            last_confirmed_at="2026-01-05 06:07:08.000000",
            created_at="2025-12-31 23:59:59.000000",
        )
        _create_legacy_database(self.db_path, rows=[active, superseded])
        _engine, factory = await self._init()

        facts = {int(fact.id): fact for fact in await self._facts(factory)}
        self.assertEqual(len(facts), 2)
        kept = facts[1]
        self.assertEqual(kept.scope, "group")
        self.assertEqual(int(kept.scope_id), _GROUP_ID)
        self.assertEqual(int(kept.subject_user_id), _MEMBER_ID)
        self.assertEqual(kept.fact_text, "迁移前的事实")
        self.assertEqual(kept.category, "preference")
        self.assertEqual(int(kept.confidence), 60)
        self.assertEqual(kept.source_kind, "passive")
        self.assertEqual(int(kept.source_message_id), _SOURCE_MESSAGE_ID)
        self.assertEqual(kept.evidence_excerpt, "迁移前的原文证据")
        self.assertEqual(kept.fingerprint, "fp-legacy")
        self.assertEqual(int(kept.confirm_count), 3)
        self.assertEqual(
            kept.first_seen_at, datetime(2026, 1, 1, 9, 0, 0)
        )
        self.assertEqual(
            kept.last_confirmed_at, datetime(2026, 1, 4, 12, 0, 0)
        )
        self.assertIsNone(kept.expires_at)
        self.assertEqual(kept.status, "active")
        self.assertIsNone(kept.superseded_by)
        self.assertEqual(int(kept.revision), 1)

        other = facts[2]
        self.assertEqual(other.scope, "private")
        self.assertEqual(other.fact_text, "已被替代的旧事实")
        self.assertEqual(other.evidence_excerpt, "另一段原文证据")
        self.assertEqual(other.fingerprint, "fp-superseded")
        self.assertEqual(int(other.confirm_count), 9)
        self.assertEqual(other.expires_at, datetime(2026, 2, 1, 0, 0, 0))
        self.assertEqual(other.status, "superseded")
        self.assertEqual(int(other.superseded_by), 1)
        self.assertEqual(int(other.revision), 1)

        # 旧库原有的索引不能被迁移抹掉；唯一键仍然真的生效。
        indexes = _object_names(self.db_path, kind="index")
        self.assertIn("ix_user_facts_scope_subject_fingerprint", indexes)
        self.assertIn("ix_user_facts_scope_subject_status", indexes)
        async with factory() as session:
            session.add(
                UserFact(
                    scope="group",
                    scope_id=_GROUP_ID,
                    subject_user_id=_MEMBER_ID,
                    fact_text="指纹重复",
                    fingerprint="fp-legacy",
                )
            )
            with self.assertRaises(IntegrityError):
                await session.commit()


class IdempotencyTests(_MigrationRepairCase):
    async def test_repeated_init_db_never_resets_a_higher_revision(self) -> None:
        _create_legacy_database(self.db_path, rows=[_legacy_row()])
        _engine, factory = await self._init()
        self.assertEqual(int((await self._facts(factory))[0].revision), 1)

        with sqlite3.connect(self.db_path) as conn:
            conn.execute("UPDATE user_facts SET revision = 5")
            conn.commit()

        first_columns = _columns(self.db_path)
        for _ in range(2):
            _engine, factory = await self._init()
            facts = await self._facts(factory)
            self.assertEqual(len(facts), 1, "重复启动不许复制或丢行")
            self.assertEqual(
                int(facts[0].revision), 5, "已有 >1 的修订号绝不能被重置"
            )
            self.assertEqual(_columns(self.db_path), first_columns)

    async def test_null_and_zero_revisions_are_backfilled_but_positive_kept(
        self,
    ) -> None:
        rows = [
            _legacy_row(fact_text="空修订", fingerprint="fp-null", revision=None),
            _legacy_row(fact_text="零修订", fingerprint="fp-zero", revision=0),
            _legacy_row(fact_text="一修订", fingerprint="fp-one", revision=1),
            _legacy_row(fact_text="七修订", fingerprint="fp-seven", revision=7),
        ]
        _create_legacy_database(
            self.db_path, drop=(), rows=rows, revision_nullable=True
        )
        _engine, factory = await self._init()
        facts = {fact.fact_text: int(fact.revision) for fact in await self._facts(factory)}
        self.assertEqual(
            facts, {"空修订": 1, "零修订": 1, "一修订": 1, "七修订": 7}
        )


class AuditAndSourceChainTests(_MigrationRepairCase):
    async def test_correction_audit_and_source_chain_survive_the_repair(self) -> None:
        """纠错审计行与事实来源链必须原值活过补列；旧库本就没有 corrected_by。"""

        _create_legacy_database(self.db_path, rows=[_legacy_row()])
        _engine, factory = await self._init()

        async with factory() as session:
            fact = await session.get(UserFact, 1)
            fact.revision = 2
            fact.corrected_by = 99
            fact.corrected_at = datetime(2026, 1, 6, 8, 30, 0)
            session.add(
                UserFactCorrection(
                    scope="group",
                    scope_id=_GROUP_ID,
                    subject_user_id=_MEMBER_ID,
                    old_fact_id=1,
                    old_revision=1,
                    new_fact_id=1,
                    new_revision=2,
                    operator_user_id=777,
                    operator_kind="self",
                    action="correct",
                    result="corrected",
                    old_text="旧的正文",
                    new_text="迁移前的事实",
                )
            )
            await session.commit()

        # 再降级一次：C3 四列被物理移除（真旧库形状），审计表保持不动。
        _rebuild_existing_as_legacy(self.db_path)
        _engine, factory = await self._init()

        async with factory() as session:
            repaired = await session.get(UserFact, 1)
            self.assertIsNotNone(repaired)
            # 旧库没有这一列，只能回填 1；「不重置已有 >1 修订号」由幂等用例主张。
            self.assertEqual(int(repaired.revision), 1)
            self.assertEqual(repaired.fact_text, "迁移前的事实")
            self.assertIsNone(repaired.corrected_by, "旧库无此列，不许捏造纠错人")
            self.assertEqual(int(repaired.source_message_id), _SOURCE_MESSAGE_ID)
            self.assertEqual(repaired.source_kind, "passive")
            self.assertEqual(repaired.evidence_excerpt, "迁移前的原文证据")
            self.assertEqual(repaired.fingerprint, "fp-legacy")
            self.assertEqual(repaired.status, "active")
            self.assertEqual(int(repaired.confirm_count), 3)
            self.assertIsNone(repaired.source_thread_id)
            corrections = list(
                (await session.execute(select(UserFactCorrection))).scalars()
            )
        self.assertEqual(len(corrections), 1, "纠错审计行不许被迁移清掉")
        audit = corrections[0]
        self.assertEqual(int(audit.old_fact_id), 1)
        self.assertEqual(int(audit.old_revision), 1)
        self.assertEqual(int(audit.new_revision), 2)
        self.assertEqual(int(audit.operator_user_id), 777)
        self.assertEqual(audit.operator_kind, "self")
        self.assertEqual(audit.result, "corrected")
        self.assertEqual(audit.old_text, "旧的正文")
        self.assertEqual(audit.new_text, "迁移前的事实")

    async def test_partial_legacy_keeps_the_c3_values_that_already_exist(self) -> None:
        """只缺一列时，其它三列里已有的值必须原样保留（不许被回填覆盖）。"""

        row = _legacy_row(revision=3, corrected_by=99, corrected_at="2026-01-06 08:30:00.000000")
        _create_legacy_database(self.db_path, drop=("source_thread_id",), rows=[row])
        _engine, factory = await self._init()

        fact = (await self._facts(factory))[0]
        self.assertEqual(int(fact.revision), 3)
        self.assertEqual(int(fact.corrected_by), 99)
        self.assertEqual(fact.corrected_at, datetime(2026, 1, 6, 8, 30, 0))
        self.assertIsNone(fact.source_thread_id)

    async def test_missing_correction_table_is_recreated_empty(self) -> None:
        _create_legacy_database(self.db_path, rows=[_legacy_row()])
        self.assertNotIn("user_fact_corrections", _object_names(self.db_path, kind="table"))
        _engine, factory = await self._init()
        self.assertIn("user_fact_corrections", _object_names(self.db_path, kind="table"))
        async with factory() as session:
            corrections = list(
                (await session.execute(select(UserFactCorrection))).scalars()
            )
        self.assertEqual(corrections, [])


class FtsProjectionTests(_MigrationRepairCase):
    async def test_fts_projection_and_triggers_work_after_the_repair(self) -> None:
        _create_legacy_database(self.db_path, rows=[_legacy_row()])
        self.assertNotIn("user_facts_fts", _object_names(self.db_path, kind="table"))
        _engine, factory = await self._init()

        self.assertIn("user_facts_fts", _object_names(self.db_path, kind="table"))
        triggers = _object_names(self.db_path, kind="trigger", like="trg_user_facts_fts%")
        self.assertEqual(
            triggers,
            {
                "trg_user_facts_fts_insert",
                "trg_user_facts_fts_delete",
                "trg_user_facts_fts_update",
            },
        )

        def _projection() -> list[tuple[int, str]]:
            with sqlite3.connect(self.db_path) as conn:
                return [
                    (int(row[0]), str(row[1]))
                    for row in conn.execute(
                        "SELECT rowid, fact_text FROM user_facts_fts ORDER BY rowid"
                    )
                ]

        self.assertEqual(_projection(), [(1, "迁移前的事实")], "旧行要被回填进影子表")

        async with factory() as session:
            session.add(
                UserFact(
                    scope="group",
                    scope_id=_OTHER_GROUP_ID,
                    subject_user_id=_MEMBER_ID,
                    fact_text="迁移后新增的事实",
                    fingerprint="fp-new",
                )
            )
            await session.commit()
        self.assertEqual(
            _projection(), [(1, "迁移前的事实"), (2, "迁移后新增的事实")]
        )

        async with factory() as session:
            row = await session.get(UserFact, 1)
            row.fact_text = "迁移后被改写的事实"
            await session.commit()
        self.assertEqual(
            _projection(), [(1, "迁移后被改写的事实"), (2, "迁移后新增的事实")]
        )

        async with factory() as session:
            row = await session.get(UserFact, 2)
            await session.delete(row)
            await session.commit()
        self.assertEqual(_projection(), [(1, "迁移后被改写的事实")])


class DdlFailureTests(_MigrationRepairCase):
    async def test_ddl_failure_fails_init_db_instead_of_returning_a_crippled_db(
        self,
    ) -> None:
        _create_legacy_database(self.db_path, rows=[_legacy_row()])
        real_ensure_column = engine_module._sqlite_ensure_column

        async def _fail_on_user_facts(conn, table, column, column_def_sql):
            if table == "user_facts":
                raise OperationalError(
                    f"ALTER TABLE user_facts ADD COLUMN {column_def_sql}",
                    {},
                    sqlite3.OperationalError("synthetic DDL failure"),
                )
            return await real_ensure_column(conn, table, column, column_def_sql)

        with (
            mock.patch.object(
                engine_module, "_sqlite_ensure_column", _fail_on_user_facts
            ),
            self.assertRaises(OperationalError),
        ):
            await init_db(self.url)

        missing = set(C3_COLUMNS) - _columns(self.db_path)
        self.assertEqual(
            missing,
            set(C3_COLUMNS),
            "DDL 失败必须整体回滚：不许留下半补列的残库",
        )
        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM user_facts").fetchone()[0], 1
            )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
