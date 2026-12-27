"""Regression tests for H1 backfill gating and H2 dedup/schema safeguards."""

import asyncio
import importlib.util
import logging
import sys
import types
from pathlib import Path
from unittest.mock import patch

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
    astrbot.api = api

    db_pkg = types.ModuleType("core.db_mysql")
    db_pkg.__path__ = [str(ROOT / "core" / "db_mysql")]
    base = types.ModuleType("core.db_mysql.base")
    base.DDL_TIMEOUT_SECONDS = 300.0
    base.QUERY_TIMEOUT_SECONDS = 30.0

    return {
        "astrbot": astrbot,
        "astrbot.api": api,
        "astrbot.api.message_components": components,
        "astrbot.api.event": events,
        "core.db_mysql": db_pkg,
        "core.db_mysql.base": base,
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

    def begin_backfill(self, group_id):
        self.backfill_started.append(group_id)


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
    def __init__(self, execute_result=0, rows=None, fail_on=None):
        self.execute_result = execute_result
        self.rows = rows if rows is not None else []
        self.fail_on = fail_on
        self.statements = []
        self.rowcount = 0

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
        return self.execute_result

    async def fetchone(self):
        return self.rows[0] if self.rows else None

    async def fetchall(self):
        return self.rows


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


def test_migrate_schema_deduplicates_before_unique_index():
    cur = _FakeCursor(rows=[])
    base = BASE.MySQLManagerBase.__new__(BASE.MySQLManagerBase)
    base.pool = _FakePool(cur)
    base._execute = BASE.MySQLManagerBase._execute.__get__(base)
    asyncio.run(base._migrate_schema())
    sqls = [sql for sql, _ in cur.statements]
    assert any(
        "DELETE d FROM chat_history d" in sql and "MIN(id)" in sql for sql in sqls
    )
    assert any(
        "DELETE d FROM image_records d" in sql and "MIN(id)" in sql for sql in sqls
    )
    assert any(
        "ALTER TABLE chat_history ADD UNIQUE INDEX uq_group_message_id" in sql
        for sql in sqls
    )
    assert any(
        "ALTER TABLE image_records ADD UNIQUE INDEX uq_group_image_url" in sql
        for sql in sqls
    )
    # Duplicate cleanup must precede the unique index creation for each table
    assert sqls.index(
        next(s for s in sqls if "DELETE d FROM chat_history" in s)
    ) < sqls.index(next(s for s in sqls if "ADD UNIQUE INDEX uq_group_message_id" in s))
    assert sqls.index(
        next(s for s in sqls if "DELETE d FROM image_records" in s)
    ) < sqls.index(next(s for s in sqls if "ADD UNIQUE INDEX uq_group_image_url" in s))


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
