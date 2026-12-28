"""Regression tests for core logic guardrails (gating, dedup, timestamps, push)."""

import asyncio
import importlib
import importlib.util
import logging
import sys
import types
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _install_astrbot_stubs():
    """Install minimal astrbot.api stubs so core modules load without AstrBot."""
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    logger = logging.getLogger("test_core_logic_guardrails")
    logger.addHandler(logging.NullHandler())
    api.logger = logger
    components = types.ModuleType("astrbot.api.message_components")
    components.Plain = type("Plain", (), {})
    components.Image = type("Image", (), {})
    components.Reply = type("Reply", (), {})
    components.At = type("At", (), {})
    api.message_components = components
    events = types.ModuleType("astrbot.api.event")
    events.AstrMessageEvent = type("AstrMessageEvent", (), {})
    events.MessageChain = type("MessageChain", (), {})
    astrbot.api = api

    db_pkg = types.ModuleType("core.db_mysql")
    db_pkg.__path__ = [str(ROOT / "core" / "db_mysql")]
    base = types.ModuleType("core.db_mysql.base")
    base.DDL_TIMEOUT_SECONDS = 300.0
    base.QUERY_TIMEOUT_SECONDS = 30.0
    base.IMAGE_URL_MAX_LENGTH = 700
    core_pkg = types.ModuleType("core")
    core_pkg.__path__ = [str(ROOT / "core")]
    core_pkg.db_mysql = db_pkg
    stats_pkg = types.ModuleType("core.stats")
    stats_pkg.__path__ = [str(ROOT / "core" / "stats")]
    core_pkg.stats = stats_pkg
    stats_models = types.ModuleType("core.stats.models")
    stats_models.StatsTimeRange = lambda **kwargs: types.SimpleNamespace(**kwargs)
    stats_models.StatsQuery = type("StatsQuery", (), {})
    stats_models.StatsData = type("StatsData", (), {})
    stats_models.GroupRankItem = type("GroupRankItem", (), {})
    stats_models.MemberStats = type("MemberStats", (), {})
    stats_models.SenderRankItem = type("SenderRankItem", (), {})
    stats_pkg.models = stats_models
    stats_pkg.renderer = types.ModuleType("core.stats.renderer")
    stats_pkg.repository = types.ModuleType("core.stats.repository")
    stats_pkg.snapshot = types.ModuleType("core.stats.snapshot")
    stats_pkg.repository.StatsRepository = type("StatsRepository", (), {})
    stats_pkg.renderer.StatsT2IRenderer = type("StatsT2IRenderer", (), {})

    return {
        "core": core_pkg,
        "astrbot": astrbot,
        "astrbot.api": api,
        "astrbot.api.message_components": components,
        "astrbot.api.event": events,
        "core.db_mysql": db_pkg,
        "core.db_mysql.base": base,
        "core.stats": stats_pkg,
        "core.stats.models": stats_models,
        "core.stats.renderer": stats_pkg.renderer,
        "core.stats.repository": stats_pkg.repository,
        "core.stats.snapshot": stats_pkg.snapshot,
    }


def _load_module(name: str, relative_path: str, stubs: dict):
    """Load a single core module by file path with the stub environment active."""
    with patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location(
            name, ROOT / "core" / relative_path
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return module


_STUBS = _install_astrbot_stubs()
BACKFILL = _load_module("core.backfill", "backfill.py", _STUBS)
SAVER = _load_module("core.saver", "saver.py", _STUBS)
BASE = _load_module("core.db_mysql.base", "db_mysql/base.py", _STUBS)
CHAT_HISTORY = _load_module(
    "core.db_mysql.chat_history", "db_mysql/chat_history.py", _STUBS
)
IMAGES = _load_module("core.db_mysql.images", "db_mysql/images.py", _STUBS)
STATS_SERVICE = _load_module("core.stats.service", "stats/service.py", _STUBS)
STATS_SCHEDULER = _load_module("core.stats.scheduler", "stats/scheduler.py", _STUBS)


@pytest.fixture(autouse=True)
def _isolate_core_module_state():
    """Keep module-level mutable state from leaking across test files."""
    saved_modules = dict(sys.modules)
    yield
    sys.modules.clear()
    sys.modules.update(saved_modules)


class _FakeEvent:
    def __init__(self, group_id="12345", seq=42, post_type="message"):
        self._group_id = group_id
        self.message_obj = types.SimpleNamespace(
            raw_message={"post_type": post_type, "message_seq": seq}
        )

    def get_group_id(self):
        return self._group_id


class _FakeConfig:
    def __init__(self, settings=None, enabled_groups=()):
        self.settings = settings or {}
        self.enabled_groups = set(enabled_groups)
        self.queries = []

    async def get_setting(self, key, default=None):
        return self.settings.get(key, default)

    async def is_group_enabled(self, group_id):
        self.queries.append(group_id)
        return group_id in self.enabled_groups


class _FakeSaver:
    def __init__(self, initialized=True):
        self.is_initialized = initialized
        self.backfill_started = []
        self.backfill_ended = []
        self.gated = set()

    def begin_backfill(self, group_id):
        self.backfill_started.append(group_id)
        self.gated.add(group_id)

    async def end_backfill(self, group_id):
        self.backfill_ended.append(group_id)
        self.gated.discard(group_id)


def _make_backfill(config, saver=None):
    """Build ReloadBackfill without invoking its protocol/MySQL dependencies."""
    instance = BACKFILL.ReloadBackfill.__new__(BACKFILL.ReloadBackfill)
    instance.context = None
    instance.mysql_mgr = None
    instance.config_mgr = config
    instance.saver = saver if saver is not None else _FakeSaver()
    instance.stats_service = None
    instance._backfilled_groups = set()
    instance._active_groups = set()
    instance._tasks = set()
    instance._last_snapshot_ts = 0.0
    return instance


class _FakeCursor:
    def __init__(
        self, execute_result=0, rows=None, fail_on=None, warnings=None, row_map=None
    ):
        self.execute_result = execute_result
        self.rows = rows if rows is not None else []
        self.fail_on = fail_on
        self.statements = []
        self.rowcount = 0
        self.warnings = warnings if warnings is not None else []
        self._pending_rows = self.rows
        self.row_map = {
            key: list(value) if isinstance(value, list) else value
            for key, value in (row_map or {}).items()
        }

    def cursor(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, sql, params=None):
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError(f"simulated failure on {self.fail_on}")
        self.statements.append((sql, params))
        if sql.startswith("SHOW WARNINGS"):
            self._pending_rows = self.warnings
        else:
            self._pending_rows = self.rows
        if self.row_map:
            self._row_map_result = None
            # Most specific needle wins; each list entry is consumed once per
            # matching execute so callers can script sequential probe results.
            for needle, value in sorted(
                self.row_map.items(), key=lambda item: -len(item[0])
            ):
                if needle in sql:
                    if callable(value):
                        self._row_map_result = value(sql, params)
                    elif isinstance(value, list):
                        self._row_map_result = value.pop(0) if value else None
                    else:
                        self._row_map_result = value
                    break
        return self.execute_result

    async def fetchone(self):
        if self.row_map:
            return self._row_map_result
        return self._pending_rows[0] if self._pending_rows else None

    async def fetchall(self):
        return self._pending_rows


class _MigrationCursor:
    """In-memory MySQL-like shadow migration cursor with real row semantics.

    Models two tables (chat_history, image_records) with row lists, tracks
    INSERT INTO shadow SELECT *, dedup DELETE, long-URL cleanup, COUNT(*),
    and RENAME/DROP so migration tests verify actual row survival instead
    of only matching SQL strings.
    """

    def __init__(
        self,
        chat_rows=None,
        image_rows=None,
        *,
        image_url_length: int = 1024,
        chat_nullable: bool = False,
        unique_prefix: int | None = None,
        fail_on=None,
        shadow_copy_loss: bool = False,
        migrated: bool = False,
    ):
        self.tables = {
            "chat_history": [list(r) for r in (chat_rows or [])],
            "image_records": [list(r) for r in (image_rows or [])],
        }
        self.image_url_length = (
            BASE.IMAGE_URL_MAX_LENGTH if migrated else image_url_length
        )
        self.chat_nullable = chat_nullable
        self.unique_prefix = unique_prefix
        self.migrated = migrated
        self.fail_on = fail_on
        self.shadow_copy_loss = shadow_copy_loss
        self.statements = []
        self.rowcount = 0
        self._pending = None
        self._current_sql = ""
        # (group_id, message_id) / (group_id, image_url) with NULL allowed
        self._unique = {
            "chat_history": set(),
            "image_records": set(),
        }

    def cursor(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def _existing_unique(self, table: str) -> bool:
        if table == "chat_history":
            return self.chat_nullable
        return self.migrated

    async def execute(self, sql, params=None):
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError(f"simulated failure on {self.fail_on}")
        self.statements.append((sql, params))
        self.rowcount = 0
        self._pending = None
        self._current_sql = sql
        s = " ".join(sql.split())
        if s.startswith("SELECT DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS"):
            self._pending = [("varchar",)]
            return
        if s.startswith("SELECT IS_NULLABLE, CHARACTER_MAXIMUM_LENGTH"):
            table = params[0]
            if table == "chat_history":
                self._pending = [("YES" if self.chat_nullable else "NO", 64)]
            else:
                self._pending = [("YES", self.image_url_length)]
            return
        if s.startswith("SELECT INDEX_NAME, SUB_PART"):
            table = params[0]
            index_name = params[1]
            if index_name == "uq_group_image_url" and self.unique_prefix is not None:
                self._pending = [(index_name, self.unique_prefix)]
                return
            if self._existing_unique(table):
                self._pending = [
                    (
                        index_name,
                        None,
                    )
                ]
            return
        if s.startswith("SELECT INDEX_NAME FROM INFORMATION_SCHEMA.STATISTICS"):
            self._pending = [("idx",)]
            return
        if s.startswith("SELECT IS_NULLABLE FROM INFORMATION_SCHEMA.COLUMNS"):
            self._pending = [("YES" if self.chat_nullable else "NO",)]
            return
        if s.startswith("CREATE TABLE _hist_save_mig_"):
            shadow = s.split()[2]
            self.tables[shadow] = []
            return
        if s.startswith("INSERT INTO _hist_save_mig_"):
            shadow = s.split()[2]
            source = s.split(" FROM ", 1)[1]
            self.tables[shadow] = [] if self.shadow_copy_loss else list(self.tables[source])
            self.rowcount = len(self.tables[shadow])
            return
        if s.startswith("UPDATE _hist_save_mig_chat_history SET message_id = NULL"):
            rows = self.tables["_hist_save_mig_chat_history"]
            for row in rows:
                if row[7] == "":
                    row[7] = None
            return
        if s.startswith("SELECT COUNT(*) FROM _hist_save_mig_") and "CHAR_LENGTH" in s:
            shadow = s.split()[3]
            self._pending = [(sum(1 for r in self.tables[shadow] if len(r[5]) > params[0]),)]
            return
        if s.startswith("DELETE FROM _hist_save_mig_") and "CHAR_LENGTH" in s:
            shadow = s.split()[2]
            kept = [r for r in self.tables[shadow] if len(r[5]) <= params[0]]
            self.long_removed = len(self.tables[shadow]) - len(kept) if shadow.startswith("_hist_save_mig_image_records") else 0
            self.rowcount = len(self.tables[shadow]) - len(kept)
            self.tables[shadow] = kept
            return
        if s.startswith("ALTER TABLE _hist_save_mig_") and "DROP INDEX" in s:
            self.migrated = True
            self.unique_prefix = None
            return
        if s.startswith("ALTER TABLE _hist_save_mig_") and "MODIFY COLUMN" in s:
            if "image_url" in s:
                self.image_url_length = BASE.IMAGE_URL_MAX_LENGTH
                self.migrated = True
            else:
                self.chat_nullable = True
            return
        if s.startswith("ALTER TABLE _hist_save_mig_") and "DROP INDEX" in s:
            return
        if s.startswith("DELETE d FROM _hist_save_mig_"):
            shadow = s.split()[3]
            is_chat = "chat_history" in shadow
            key_idx = 7 if is_chat else 5
            seen = {}
            for row in self.tables[shadow]:
                key = (row[2], row[key_idx])
                if key[1] in (None, ""):
                    continue
                if key in seen:
                    seen[key] = min(seen[key], row[0])
                else:
                    seen[key] = row[0]
            kept = [
                row
                for row in self.tables[shadow]
                if (row[2], row[key_idx])[1] in (None, "")
                or row[0] == seen[(row[2], row[key_idx])]
            ]
            self.rowcount = len(self.tables[shadow]) - len(kept)
            self.tables[shadow] = kept
            return
        if s.startswith("ALTER TABLE _hist_save_mig_") and "ADD UNIQUE INDEX" in s:
            shadow = s.split()[2]
            is_chat = "chat_history" in shadow
            key_idx = 7 if is_chat else 5
            keys = set()
            for row in self.tables[shadow]:
                key = (row[2], row[key_idx])
                if key[1] in (None, ""):
                    continue
                if key in keys:
                    raise RuntimeError(f"duplicate key {key} in {shadow}")
                keys.add(key)
            self._unique[shadow] = keys
            return
        if s.startswith("SELECT COUNT(*) FROM _hist_save_mig_image_records"):
            self._pending = [(len(self.tables.get("_hist_save_mig_image_records", [])),)]
            return
        if s.startswith("SELECT COUNT(*) FROM "):
            table = s.split()[3]
            self._pending = [(len(self.tables.get(table, [])),)]
            return
        if s.startswith("RENAME TABLE "):
            parts = s[len("RENAME TABLE ") :].split(",")
            src, old = parts[0].split()[0], parts[0].split()[2]
            shadow, new = parts[1].split()[0], parts[1].split()[2]
            assert src == new and shadow.startswith("_hist_save_mig_")
            self.tables[old] = self.tables.pop(src)
            self.tables[new] = self.tables.pop(shadow)
            self._unique[new] = self._unique.pop(shadow, set())
            if new == "image_records":
                self.unique_prefix = None
            return
        if s.startswith("DROP TABLE "):
            table = s.split()[-1]
            self.tables.pop(table, None)
            return

    async def fetchone(self):
        return self._pending[0] if self._pending else None

    async def fetchall(self):
        return self._pending or []


class _FakeAcquire:
    def __init__(self, cur):
        self.cur = cur

    async def __aenter__(self):
        return self.cur

    async def __aexit__(self, *args):
        return False


class _FakePool:
    def __init__(self, cur):
        self.cur = cur

    def acquire(self):
        return _FakeAcquire(self.cur)


def _make_db_mixin(cls, cur):
    """Build a core.db_mysql mixin instance with a fake pool."""
    instance = cls.__new__(cls)
    instance.pool = _FakePool(cur)
    instance._op_err_state = {}
    instance._log_op_error = BASE.MySQLManagerBase._log_op_error.__get__(instance)
    instance._execute = BASE.MySQLManagerBase._execute.__get__(instance)
    return instance


def test_backfill_disabled_by_setting():
    config = _FakeConfig({"backfill_enabled": "false"}, enabled_groups={12345})
    bf = _make_backfill(config)
    asyncio.run(bf.maybe_trigger(_FakeEvent()))
    assert bf.saver.backfill_started == []
    assert config.queries == []
    assert bf._backfilled_groups == set()


def test_backfill_enabled_but_group_not_whitelisted():
    config = _FakeConfig({"backfill_enabled": "true"}, enabled_groups={999})
    bf = _make_backfill(config)
    asyncio.run(bf.maybe_trigger(_FakeEvent(group_id="12345")))
    assert bf.saver.backfill_started == []
    assert config.queries == [12345]
    assert bf._backfilled_groups == set()


def test_backfill_enabled_and_whitelisted_starts():
    config = _FakeConfig({"backfill_enabled": "true"}, enabled_groups={12345})
    bf = _make_backfill(config)
    started = []

    async def fake_read_int(key, default, lo, hi):
        return default

    async def fake_window(group_id=None, hours=None):
        return __import__("datetime").datetime(2026, 1, 1)

    async def fake_backfill_group(group_id, seq, window_start, round_cap, max_rounds):
        started.append((group_id, seq))

    bf._read_int_setting = fake_read_int
    bf._compute_window_start = fake_window
    bf._backfill_group = fake_backfill_group
    asyncio.run(bf.maybe_trigger(_FakeEvent(group_id="12345", seq=77)))
    assert bf.saver.backfill_started == ["12345"]
    assert started == [("12345", 77)]
    assert "12345" in bf._backfilled_groups


def test_numeric_string_seq_does_not_permanently_skip_group():
    config = _FakeConfig({"backfill_enabled": "true"}, enabled_groups={12345})
    bf = _make_backfill(config)
    started = []

    async def fake_read_int(key, default, lo, hi):
        return default

    async def fake_window(group_id=None, hours=None):
        return __import__("datetime").datetime(2026, 1, 1)

    async def fake_backfill_group(group_id, seq, window_start, round_cap, max_rounds):
        started.append((group_id, seq))

    bf._read_int_setting = fake_read_int
    bf._compute_window_start = fake_window
    bf._backfill_group = fake_backfill_group
    asyncio.run(bf.maybe_trigger(_FakeEvent(group_id="12345", seq="77")))
    assert started == []
    assert bf._backfilled_groups == set()

    asyncio.run(bf.maybe_trigger(_FakeEvent(group_id="12345", seq=78)))
    assert started == [("12345", 78)]


def test_create_tables_declares_unique_constraints():
    cur = _FakeCursor()
    base = BASE.MySQLManagerBase.__new__(BASE.MySQLManagerBase)
    base.pool = _FakePool(cur)
    asyncio.run(base._create_tables())
    ddl = "\n".join(sql for sql, _ in cur.statements)
    assert "UNIQUE INDEX uq_group_message_id (group_id, message_id)" in ddl
    assert "UNIQUE INDEX uq_group_image_url (group_id, image_url)" in ddl
    assert f"image_url VARCHAR({BASE.IMAGE_URL_MAX_LENGTH}) NOT NULL" in ddl
    # utf8mb4: group_id VARCHAR(32) = 128B + image_url VARCHAR(700) = 2800B
    # -> 2928B total, within InnoDB's 3072B key limit.
    key_bytes = 32 * BASE.UTF8MB4_MAX_BYTES_PER_CHAR + (
        BASE.IMAGE_URL_MAX_LENGTH * BASE.UTF8MB4_MAX_BYTES_PER_CHAR
    )
    assert key_bytes <= BASE.INNODB_MAX_KEY_BYTES
    assert "message_id VARCHAR(64) NULL DEFAULT NULL" in ddl


def test_migrate_schema_unique_index_failure_keeps_original_tables():
    cur = _MigrationCursor(
        chat_rows=[(1, "2026-01-01", "100", "100", "u", "text", "c1", "m1", "", "", None)],
        image_rows=[(1, "2026-01-01", "100", "100", "n", "https://img/1")],
        fail_on="ALTER TABLE _hist_save_mig_image_records ADD UNIQUE INDEX",
    )
    base = BASE.MySQLManagerBase.__new__(BASE.MySQLManagerBase)
    base.pool = _FakePool(cur)
    try:
        asyncio.run(base._migrate_schema())
    except RuntimeError as exc:
        assert "ALTER TABLE _hist_save_mig_image_records ADD UNIQUE INDEX" in str(exc)
    else:
        raise AssertionError("migration DDL failure must propagate")
    sqls = [sql for sql, _ in cur.statements]
    # chat_history migration succeeded and swapped already; the image_records
    # failure happened before its RENAME, so its original table is untouched.
    assert (
        "RENAME TABLE image_records TO _hist_save_old_image_records,"
        " _hist_save_mig_image_records TO image_records" not in sqls
    )
    # All destructive work happens on a shadow table; original tables are only
    # touched by atomic RENAME after the shadow unique index succeeds.
    assert "CREATE TABLE _hist_save_mig_chat_history LIKE chat_history" in sqls
    assert "CREATE TABLE _hist_save_mig_image_records LIKE image_records" in sqls
    assert not any("DELETE d FROM image_records" in sql for sql in sqls)
    assert not any("UPDATE chat_history SET message_id = NULL" in sql for sql in sqls)
    assert "DROP TABLE IF EXISTS _hist_save_mig_image_records" in sqls
    assert len(cur.tables["image_records"]) == 1
    assert cur.tables["image_records"][0][5] == "https://img/1"
    assert "_hist_save_mig_image_records" not in cur.tables


def test_migrate_schema_copies_rows_and_preserves_survivors():
    """P0 regression: shadow table must be populated; RENAME must not wipe history."""
    cur = _MigrationCursor(
        chat_rows=[
            (1, "2026-01-01", "100", "100", "u", "text", "first", "", "", "", None),
            (2, "2026-01-02", "100", "100", "u", "text", "second", "", "", "", None),
            (3, "2026-01-03", "100", "100", "u", "text", "dup", "m1", "", "", None),
            (4, "2026-01-04", "100", "100", "u", "text", "dup-again", "m1", "", "", None),
        ],
        image_rows=[
            (1, "2026-01-01", "100", "100", "n", "https://img/1"),
            (2, "2026-01-02", "100", "100", "n", "https://img/1"),
            (3, "2026-01-03", "100", "100", "n", "https://img/2"),
        ],
    )
    base = BASE.MySQLManagerBase.__new__(BASE.MySQLManagerBase)
    base.pool = _FakePool(cur)
    asyncio.run(base._migrate_schema())
    sqls = [sql for sql, _ in cur.statements]
    assert "INSERT INTO _hist_save_mig_chat_history SELECT * FROM chat_history" in sqls
    assert "INSERT INTO _hist_save_mig_image_records SELECT * FROM image_records" in sqls
    assert "SELECT COUNT(*) FROM chat_history" in sqls
    assert "SELECT COUNT(*) FROM _hist_save_mig_chat_history" in sqls
    assert [r[6] for r in cur.tables["chat_history"]] == ["first", "second", "dup"]
    assert [r[7] for r in cur.tables["chat_history"]] == [None, None, "m1"]
    assert [r[5] for r in cur.tables["image_records"]] == [
        "https://img/1",
        "https://img/2",
    ]


def test_migrate_schema_copy_mismatch_aborts_before_rename():
    cur = _MigrationCursor(
        chat_rows=[(1, "2026-01-01", "100", "100", "u", "text", "keep", "m1", "", "", None)],
        image_rows=[(1, "2026-01-01", "100", "100", "n", "https://img/1")],
        shadow_copy_loss=True,
    )
    base = BASE.MySQLManagerBase.__new__(BASE.MySQLManagerBase)
    base.pool = _FakePool(cur)
    try:
        asyncio.run(base._migrate_schema())
    except RuntimeError as exc:
        assert "影子表复制行数不符" in str(exc)
    else:
        raise AssertionError("shadow copy mismatch must fail closed")
    sqls = [sql for sql, _ in cur.statements]
    assert not any("RENAME TABLE" in sql for sql in sqls)
    assert len(cur.tables["chat_history"]) == 1
    assert cur.tables["chat_history"][0][6] == "keep"


def test_migrate_schema_migrates_legacy_prefix_index_and_long_urls():
    long_url = "https://img/" + "x" * BASE.IMAGE_URL_MAX_LENGTH
    cur = _MigrationCursor(
        image_rows=[
            (1, "2026-01-01", "100", "100", "n", "https://img/1"),
            (2, "2026-01-02", "100", "100", "n", long_url),
            (3, "2026-01-03", "100", "100", "n", long_url),
        ],
        unique_prefix=700,
    )
    base = BASE.MySQLManagerBase.__new__(BASE.MySQLManagerBase)
    base.pool = _FakePool(cur)
    asyncio.run(base._migrate_schema())
    sqls = [sql for sql, _ in cur.statements]
    assert any("WHERE CHAR_LENGTH(image_url) > %s" in sql for sql in sqls)
    assert any(
        "ALTER TABLE _hist_save_mig_image_records DROP INDEX uq_group_image_url" in sql
        for sql in sqls
    )
    assert [r[5] for r in cur.tables["image_records"]] == ["https://img/1"]
    assert cur.unique_prefix is None


def test_migrate_schema_normalizes_empty_message_id_to_null():
    cur = _FakeCursor(rows=[])
    base = BASE.MySQLManagerBase.__new__(BASE.MySQLManagerBase)
    base.pool = _FakePool(cur)
    asyncio.run(base._migrate_schema())
    sqls = [sql for sql, _ in cur.statements]
    assert (
        "UPDATE _hist_save_mig_chat_history SET message_id = NULL WHERE message_id = ''"
        in sqls
    )
    assert (
        "ALTER TABLE _hist_save_mig_image_records MODIFY COLUMN"
        " image_url VARCHAR(700) NOT NULL" in sqls
    )
    assert any(
        "SELECT group_id, image_url AS dedup_key" in sql
        and "DELETE d FROM _hist_save_mig_image_records" in sql
        for sql in sqls
    )
    assert not any("LEFT(image_url" in sql for sql in sqls)


def test_migrate_schema_shadow_table_dedup_and_atomic_swap():
    cur = _FakeCursor(rows=[])
    base = BASE.MySQLManagerBase.__new__(BASE.MySQLManagerBase)
    base.pool = _FakePool(cur)
    asyncio.run(base._migrate_schema())
    sqls = [sql for sql, _ in cur.statements]
    assert any(
        "DELETE d FROM _hist_save_mig_chat_history d" in sql and "MIN(id)" in sql
        for sql in sqls
    )
    assert any(
        "DELETE d FROM _hist_save_mig_image_records d" in sql and "MIN(id)" in sql
        for sql in sqls
    )
    assert any(
        "ALTER TABLE _hist_save_mig_chat_history ADD UNIQUE INDEX uq_group_message_id"
        in sql
        for sql in sqls
    )
    assert any(
        "ALTER TABLE _hist_save_mig_image_records ADD UNIQUE INDEX uq_group_image_url"
        in sql
        for sql in sqls
    )
    assert (
        "RENAME TABLE chat_history TO _hist_save_old_chat_history,"
        " _hist_save_mig_chat_history TO chat_history" in sqls
    )
    assert (
        "RENAME TABLE image_records TO _hist_save_old_image_records,"
        " _hist_save_mig_image_records TO image_records" in sqls
    )
    for table, index_name in (
        ("chat_history", "uq_group_message_id"),
        ("image_records", "uq_group_image_url"),
    ):
        shadow = f"_hist_save_mig_{table}"
        assert (
            sqls.index(next(s for s in sqls if f"DELETE d FROM {shadow}" in s))
            < sqls.index(
                next(
                    s
                    for s in sqls
                    if f"ALTER TABLE {shadow} ADD UNIQUE INDEX {index_name}" in s
                )
            )
            < sqls.index(
                next(
                    s
                    for s in sqls
                    if f"RENAME TABLE {table} TO _hist_save_old_{table}" in s
                )
            )
        )


def test_migrate_schema_skips_alter_when_message_id_already_nullable():
    cur = _FakeCursor(
        row_map={
            "SELECT IS_NULLABLE": ("YES",),
            "SELECT DATA_TYPE": [("varchar",)] * 7 + [("YES",), ("YES",)],
            "INFORMATION_SCHEMA.STATISTICS": (
                lambda sql, params: (
                    (params[1],)
                    if params[1] in ("uq_group_message_id", "uq_group_image_url")
                    else None
                )
            ),
        }
    )
    base = BASE.MySQLManagerBase.__new__(BASE.MySQLManagerBase)
    base.pool = _FakePool(cur)
    asyncio.run(base._migrate_schema())
    sqls = [sql for sql, _ in cur.statements]
    assert not any("MODIFY COLUMN message_id" in sql for sql in sqls)
    assert not any("RENAME TABLE" in sql for sql in sqls)


def test_migrate_schema_alters_message_id_only_when_not_nullable():
    cur = _FakeCursor(
        row_map={
            "SELECT IS_NULLABLE": ("NO",),
            "SELECT DATA_TYPE": [("varchar",)] * 7 + [("YES",), ("YES",)],
            "INFORMATION_SCHEMA.STATISTICS": lambda sql, params: None,
        }
    )
    base = BASE.MySQLManagerBase.__new__(BASE.MySQLManagerBase)
    base.pool = _FakePool(cur)
    asyncio.run(base._migrate_schema())
    sqls = [sql for sql, _ in cur.statements]
    assert (
        "ALTER TABLE _hist_save_mig_chat_history MODIFY COLUMN"
        " message_id VARCHAR(64) NULL DEFAULT NULL" in sqls
    )


def test_migrate_schema_skips_existing_unique_indexes():
    cur = _FakeCursor(rows=[("uq_group_message_id",), ("uq_group_image_url",)])
    base = BASE.MySQLManagerBase.__new__(BASE.MySQLManagerBase)
    base.pool = _FakePool(cur)
    asyncio.run(base._migrate_schema())
    sqls = [sql for sql, _ in cur.statements]
    assert not any("DELETE d FROM" in sql for sql in sqls)
    assert not any("ADD UNIQUE INDEX" in sql for sql in sqls)


def test_insert_chat_message_is_idempotent():
    cur = _FakeCursor()
    db = _make_db_mixin(CHAT_HISTORY.ChatHistoryMixin, cur)
    ok = asyncio.run(
        db.insert_chat_message(
            group_id="12345",
            sender_id="999",
            sender_name="tester",
            message_type="text",
            content="hello",
            message_id="mid-1",
        )
    )
    assert ok is True
    assert "INSERT IGNORE INTO chat_history" in cur.statements[0][0]
    assert cur.statements[0][1][6] == "mid-1"
    assert any(sql.startswith("SHOW WARNINGS") for sql, _ in cur.statements)


def test_insert_chat_message_empty_id_stores_null():
    cur = _FakeCursor()
    db = _make_db_mixin(CHAT_HISTORY.ChatHistoryMixin, cur)
    assert asyncio.run(
        db.insert_chat_message(
            group_id="12345",
            sender_id="999",
            sender_name="tester",
            message_type="text",
            content="hello",
            message_id="",
        )
    )
    assert cur.statements[0][1][6] is None


def test_insert_chat_message_truncation_warning_is_not_silent():
    cur = _FakeCursor(warnings=[(0, 1406, "Data too long for column 'content'")])
    db = _make_db_mixin(CHAT_HISTORY.ChatHistoryMixin, cur)
    assert (
        asyncio.run(
            db.insert_chat_message(
                group_id="12345",
                sender_id="999",
                sender_name="tester",
                message_type="text",
                content="x" * 99999,
                message_id="mid-1",
            )
        )
        is False
    )


def test_insert_duplicate_warning_stays_idempotent():
    cur = _FakeCursor(warnings=[(0, 1062, "Duplicate entry")])
    db = _make_db_mixin(CHAT_HISTORY.ChatHistoryMixin, cur)
    assert asyncio.run(
        db.insert_chat_message(
            group_id="12345",
            sender_id="999",
            sender_name="tester",
            message_type="text",
            content="hello",
            message_id="mid-1",
        )
    )


def test_backfill_existing_id_query_failure_does_not_stamp_group():
    """Dedup query failures must be isolated without stamping the group."""
    config = _FakeConfig({"backfill_enabled": "true"}, enabled_groups={12345})
    bf = _make_backfill(config)

    async def fake_read_int(key, default, lo, hi):
        return default

    async def fake_window(group_id=None, hours=None):
        return datetime(2026, 1, 1)

    client = types.SimpleNamespace(api=types.SimpleNamespace())
    bf.context = types.SimpleNamespace(
        platform_manager=types.SimpleNamespace(
            get_insts=lambda: [
                types.SimpleNamespace(
                    meta=lambda: types.SimpleNamespace(name="aiocqhttp"),
                    get_client=lambda: client,
                )
            ]
        )
    )

    async def recent(group_id, limit):
        return []

    async def call_action(action, **kwargs):
        return {
            "messages": [
                {
                    "message_id": 101,
                    "time": 1767225600,
                    "sender": {"user_id": 999, "nickname": "tester"},
                    "message": [{"type": "text", "data": {"text": "hello"}}],
                }
            ]
        }

    client.api.call_action = call_action
    bf.mysql_mgr = types.SimpleNamespace(
        get_recent_messages=recent,
    )

    async def fail_ids(group_id, ids):
        raise RuntimeError("dedup query outage")

    bf.mysql_mgr.get_existing_message_ids = fail_ids
    bf._read_int_setting = fake_read_int
    bf._compute_window_start = fake_window
    bf._backfill_group = BACKFILL.ReloadBackfill._backfill_group.__get__(bf)

    async def end_backfill(gid):
        return None

    bf.saver.end_backfill = end_backfill

    async def run_then_wait():
        await bf.maybe_trigger(_FakeEvent(group_id="12345", seq=77))
        tasks = list(bf._tasks)
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(run_then_wait())
    assert "12345" not in bf._backfilled_groups


def test_backfill_task_creation_failure_does_not_stamp_group():
    config = _FakeConfig({"backfill_enabled": "true"}, enabled_groups={12345})
    bf = _make_backfill(config)

    async def fake_read_int(key, default, lo, hi):
        return default

    async def fake_window(group_id=None, hours=None):
        return datetime(2026, 1, 1)

    def fail_create(coro):
        coro.close()
        raise RuntimeError("event loop closed")

    bf._read_int_setting = fake_read_int
    bf._compute_window_start = fake_window
    with patch.object(BACKFILL.asyncio, "create_task", side_effect=fail_create):
        asyncio.run(bf.maybe_trigger(_FakeEvent(group_id="12345", seq=77)))
    assert "12345" not in bf._backfilled_groups
    assert bf._active_groups == set()
    assert bf.saver.backfill_started == ["12345"]
    assert bf.saver.backfill_ended == ["12345"]


def test_backfill_startup_failures_do_not_leak_gate():
    """Config/window failures must never leave the group gated (buffered-only)."""
    config = _FakeConfig({"backfill_enabled": "true"}, enabled_groups={12345})
    bf = _make_backfill(config)

    async def fail_read_int(key, default, lo, hi):
        raise RuntimeError("config outage")

    async def fail_window(group_id=None, hours=None):
        raise RuntimeError("window outage")

    def fail_create(coro):
        coro.close()
        raise RuntimeError("event loop closed")

    async def fake_read_int(key, default, lo, hi):
        return default

    async def fake_window(group_id=None, hours=None):
        return datetime(2026, 1, 1)

    bf._read_int_setting = fail_read_int
    asyncio.run(bf.maybe_trigger(_FakeEvent(group_id="12345", seq=77)))
    assert bf.saver.backfill_started == []
    assert bf.saver.backfill_ended == []
    assert "12345" not in bf._backfilled_groups
    assert "12345" not in bf._active_groups

    assert asyncio.run(bf.force_backfill("12345")) is False
    assert bf.saver.backfill_started == []
    assert bf.saver.backfill_ended == []

    bf._read_int_setting = fake_read_int
    bf._compute_window_start = fail_window
    asyncio.run(bf.maybe_trigger(_FakeEvent(group_id="12345", seq=77)))
    assert bf.saver.backfill_started == []
    assert bf.saver.backfill_ended == []
    assert asyncio.run(bf.force_backfill("12345")) is False
    assert bf.saver.backfill_started == []
    assert bf.saver.backfill_ended == []

    bf._compute_window_start = fake_window
    with patch.object(BACKFILL.asyncio, "create_task", side_effect=fail_create):
        asyncio.run(bf.maybe_trigger(_FakeEvent(group_id="12345", seq=77)))
        assert asyncio.run(bf.force_backfill("12345")) is False
    assert bf.saver.backfill_started == ["12345", "12345"]
    assert bf.saver.backfill_ended == ["12345", "12345"]
    assert "12345" not in bf._backfilled_groups
    assert bf._active_groups == set()


def test_backfill_gate_release_allows_subsequent_messages_to_be_saved():
    """After a cancelled/failed trigger, the group must not stay buffered-only."""
    config = _FakeConfig({"backfill_enabled": "true"}, enabled_groups={12345})
    bf = _make_backfill(config)

    async def fail_read_int(key, default, lo, hi):
        raise RuntimeError("config outage")

    bf._read_int_setting = fail_read_int
    asyncio.run(bf.maybe_trigger(_FakeEvent(group_id="12345", seq=77)))
    assert "12345" not in bf.saver.backfill_started
    assert "12345" not in bf._backfilled_groups
    assert "12345" not in bf.saver.gated

    # A later message can retry backfill and is not silently buffered forever.
    async def fake_read_int(key, default, lo, hi):
        return default

    async def fake_window(group_id=None, hours=None):
        return datetime(2026, 1, 1)

    bf._read_int_setting = fake_read_int
    bf._compute_window_start = fake_window

    async def fake_backfill_group(group_id, *args, **kwargs):
        return {"pulled": 0, "inserted_text": 0, "inserted_images": 0, "skipped": 0}

    bf._backfill_group = fake_backfill_group

    async def run_then_wait():
        await bf.maybe_trigger(_FakeEvent(group_id="12345", seq=78))
        assert "12345" in bf.saver.gated
        await asyncio.gather(*list(bf._tasks), return_exceptions=True)

    asyncio.run(run_then_wait())
    assert bf.saver.backfill_started == ["12345"]
    assert bf.saver.backfill_ended == ["12345"]
    assert "12345" not in bf.saver.gated
    assert "12345" in bf._backfilled_groups


def test_backfill_gate_leak_regression_on_read_int_setting_failure():
    """Reported P1 repro: _read_int_setting raising must leave gate closed."""
    config = _FakeConfig({"backfill_enabled": "true"}, enabled_groups={12345})
    bf = _make_backfill(config)

    async def fail_read_int(key, default, lo, hi):
        raise RuntimeError("config outage")

    bf._read_int_setting = fail_read_int
    asyncio.run(bf.maybe_trigger(_FakeEvent(group_id="12345", seq=77)))
    assert bf.saver.backfill_started == []
    assert bf.saver.backfill_ended == []
    assert bf.saver.gated == set()
    assert bf._backfilled_groups == set()
    assert bf._active_groups == set()
    assert list(bf._tasks) == []


def _raise_now(msg):
    raise RuntimeError(msg)


def test_backfill_message_id_isolation_keeps_group_retryable():
    """A failing get_existing_message_ids must be isolated by _backfill_group."""
    bf = _make_backfill(_FakeConfig())
    client = types.SimpleNamespace(api=types.SimpleNamespace())
    bf.context = types.SimpleNamespace(
        platform_manager=types.SimpleNamespace(
            get_insts=lambda: [
                types.SimpleNamespace(
                    meta=lambda: types.SimpleNamespace(name="aiocqhttp"),
                    get_client=lambda: client,
                )
            ]
        )
    )

    async def recent(group_id, limit):
        return []

    async def fail_ids(group_id, ids):
        raise RuntimeError("dedup query outage")

    async def fetch(**kwargs):
        return {
            "messages": [
                {
                    "message_id": 101,
                    "time": 1767225600,
                    "sender": {"user_id": 999, "nickname": "tester"},
                    "message": [{"type": "text", "data": {"text": "hello"}}],
                }
            ]
        }

    bf.mysql_mgr = types.SimpleNamespace(
        get_recent_messages=recent, get_existing_message_ids=fail_ids
    )
    client.api.get_group_msg_history = fetch
    ended = []

    async def end_backfill(group_id):
        ended.append(group_id)

    bf.saver = types.SimpleNamespace(
        begin_backfill=lambda gid: None, end_backfill=end_backfill
    )
    result = asyncio.run(
        bf._backfill_group(
            "12345", window_start=datetime(2026, 1, 1), round_cap=10, max_rounds=1
        )
    )
    assert result == dict(BACKFILL._ZERO_COUNTS)
    assert ended == ["12345"]


def test_insert_image_record_is_idempotent():
    cur = _FakeCursor()
    db = _make_db_mixin(IMAGES.ImagesMixin, cur)
    ok = asyncio.run(
        db.insert_image_record(
            group_id="12345",
            sender_id="999",
            image_url="https://example.test/a.png",
            sender_name="tester",
        )
    )
    assert ok is True
    assert "INSERT IGNORE INTO image_records" in cur.statements[0][0]


def test_insert_image_record_skips_overlong_url():
    cur = _FakeCursor()
    db = _make_db_mixin(IMAGES.ImagesMixin, cur)
    ok = asyncio.run(
        db.insert_image_record(
            group_id="12345",
            sender_id="999",
            image_url="https://example.test/" + "a" * 700,
        )
    )
    assert ok is False
    assert cur.statements == []


def test_dedup_queries_fail_closed():
    chat_cur = _FakeCursor(fail_on="SELECT message_id FROM chat_history")
    chat_db = _make_db_mixin(CHAT_HISTORY.ChatHistoryMixin, chat_cur)
    try:
        asyncio.run(chat_db.get_existing_message_ids("12345", ["mid-1"]))
    except RuntimeError as exc:
        assert "simulated failure" in str(exc)
    else:
        raise AssertionError("get_existing_message_ids must raise on DB failure")

    img_cur = _FakeCursor(fail_on="SELECT image_url FROM image_records")
    img_db = _make_db_mixin(IMAGES.ImagesMixin, img_cur)
    try:
        asyncio.run(
            img_db.get_existing_image_urls("12345", ["https://example.test/a.png"])
        )
    except RuntimeError as exc:
        assert "simulated failure" in str(exc)
    else:
        raise AssertionError("get_existing_image_urls must raise on DB failure")


def test_flush_backfill_dedup_fails_closed_without_writing():
    """A dedup lookup failure must rebuffer records, never insert them."""
    saver = SAVER.MessageSaver(mysql_mgr=None, config_mgr=None)
    saver.set_initialized()
    saver._buffer_message(
        "12345", "999", "tester", ["hello"], ["https://example.test/a.png"], "mid-dup"
    )

    async def fail_ids(gid, ids):
        raise RuntimeError("transient MySQL outage")

    async def fail_write(**kwargs):
        raise AssertionError("must not write when dedup lookup failed")

    saver.mysql_mgr = types.SimpleNamespace(
        get_existing_message_ids=fail_ids,
        get_existing_image_urls=fail_write,
        insert_chat_message=fail_write,
        insert_image_record=fail_write,
    )
    flushed = asyncio.run(saver.flush_backfill_dedup("12345"))
    assert flushed == 0
    assert len(saver._pending_records) == 1
    assert saver._pending_records[0]["message_id"] == "mid-dup"


def test_flush_backfill_dedup_skips_existing_and_writes_remaining():
    saver = SAVER.MessageSaver(mysql_mgr=None, config_mgr=None)
    saver.set_initialized()
    saver._buffer_message(
        "12345", "999", "tester", ["already there"], [], "mid-existing"
    )
    saver._buffer_message("12345", "999", "tester", ["fresh"], [], "mid-fresh")

    inserted = []

    async def existing_ids(gid, ids):
        return {"mid-existing"}

    async def existing_urls(gid, urls):
        return set()

    async def insert_chat(**kwargs):
        inserted.append(kwargs["message_id"])
        return True

    saver.mysql_mgr = types.SimpleNamespace(
        get_existing_message_ids=existing_ids,
        get_existing_image_urls=existing_urls,
        insert_chat_message=insert_chat,
        insert_image_record=None,
    )
    flushed = asyncio.run(saver.flush_backfill_dedup("12345"))
    assert flushed == 1
    assert inserted == ["mid-fresh"]
    assert len(saver._pending_records) == 0


def test_live_image_insert_uses_message_timestamp():
    """Live image rows must use the message arrival timestamp, not insert time."""
    arrived_at = datetime(2026, 3, 1, 8, 30, 0)
    saver = SAVER.MessageSaver(mysql_mgr=None, config_mgr=None)
    saver.set_initialized()
    seen = []

    async def insert_image(**kwargs):
        seen.append(kwargs)
        return True

    async def insert_chat(**kwargs):
        return True

    saver.mysql_mgr = types.SimpleNamespace(
        insert_image_record=insert_image, insert_chat_message=insert_chat
    )
    ok = asyncio.run(
        saver._persist_message(
            "12345",
            "999",
            "tester",
            ["[图片]"],
            ["https://example.test/live.png"],
            "mid-live",
            timestamp=arrived_at,
            rebuffer_on_fail=False,
        )
    )
    assert ok is True
    assert len(seen) == 1
    assert seen[0]["timestamp"] == arrived_at


async def _fake_raise(kind, now):
    raise RuntimeError("unexpected boom")


def test_push_report_propagates_unexpected_exception():
    svc = STATS_SERVICE.StatsService.__new__(STATS_SERVICE.StatsService)
    svc._push_report = _fake_raise
    try:
        asyncio.run(svc.push_report("daily"))
    except RuntimeError as exc:
        assert "unexpected boom" in str(exc)
    else:
        raise AssertionError("push_report must propagate unexpected exceptions")


def test_push_report_all_groups_fail_raises_stats_push_error():
    svc = STATS_SERVICE.StatsService.__new__(STATS_SERVICE.StatsService)

    async def resolve():
        return [{"group_id": "101", "enabled": True}]

    async def int_setting(key, default):
        return default

    svc.resolve_push_groups = resolve
    svc._int_setting = int_setting
    svc._clamp_top_n = lambda value: value
    svc._push_one_group = _fake_raise
    try:
        asyncio.run(svc.push_report("daily"))
    except STATS_SERVICE.StatsPushError as exc:
        assert "全部失败" in str(exc)
    else:
        raise AssertionError(
            "push_report must raise StatsPushError when all groups fail"
        )


def test_push_report_partial_failure_does_not_raise():
    svc = STATS_SERVICE.StatsService.__new__(STATS_SERVICE.StatsService)

    async def resolve():
        return [
            {"group_id": "101", "enabled": True},
            {"group_id": "102", "enabled": True},
        ]

    async def int_setting(key, default):
        return default

    svc.resolve_push_groups = resolve
    svc._int_setting = int_setting
    svc._clamp_top_n = lambda value: value
    results = []

    async def push_one(kind, gid, time_range, top_n):
        results.append(gid)
        return gid == "102"

    svc._push_one_group = push_one
    orig_sleep = STATS_SERVICE.asyncio.sleep
    with patch.object(
        STATS_SERVICE.asyncio, "sleep", side_effect=lambda _: orig_sleep(0)
    ):
        asyncio.run(svc.push_report("daily"))
    assert results == ["101", "102"]
    # The patched sleep coroutine between groups was never awaited by the fake;
    # close it explicitly so no RuntimeWarning leaks into other tests.


def test_push_report_resolve_groups_failure_raises():
    svc = STATS_SERVICE.StatsService.__new__(STATS_SERVICE.StatsService)

    async def fail_resolve():
        raise RuntimeError("db unavailable")

    svc.resolve_push_groups = fail_resolve
    try:
        asyncio.run(svc.push_report("daily"))
    except STATS_SERVICE.StatsPushError as exc:
        assert "读取群推送开关失败" in str(exc)
    else:
        raise AssertionError("push_report must raise StatsPushError on resolve failure")


def test_scheduler_push_backoff_no_stamp_on_report_failure():
    """push_report failure must not stamp dedup and must trigger backoff sleep."""
    sched = STATS_SCHEDULER.StatsScheduler.__new__(STATS_SCHEDULER.StatsScheduler)
    sched.service = types.SimpleNamespace(push_report=_fake_raise)
    sched.config_mgr = None
    sched._push_last_fired = {}
    sched._push_fail_count = 0
    sched._now_fn = lambda: datetime(2026, 8, 4, 21, 0)
    sched.PUSH_CHECK_INTERVAL = 0
    settings = types.SimpleNamespace(
        stats_daily_push=True,
        stats_daily_push_time="21:00",
        stats_weekly_push=False,
        stats_weekly_push_time="09:00",
        stats_weekly_push_day="monday",
    )

    async def read_settings():
        return settings

    sched._read_push_settings = read_settings
    sleeps = []

    orig_sleep = STATS_SCHEDULER.asyncio.sleep

    async def patched_sleep(seconds):
        sleeps.append(seconds)
        if seconds == 60:
            raise RuntimeError("stop loop")
        await orig_sleep(0)

    with patch.object(STATS_SCHEDULER.asyncio, "sleep", side_effect=patched_sleep):
        try:
            asyncio.run(sched._push_loop())
        except RuntimeError as exc:
            assert "stop loop" in str(exc)
    assert sched._push_last_fired == {}
    assert sleeps[0] == 60
    assert sched._push_fail_count == 1
