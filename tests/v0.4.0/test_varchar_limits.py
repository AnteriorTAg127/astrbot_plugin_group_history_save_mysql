"""Regression tests for MySQL VARCHAR column length protection."""

import asyncio
import sys
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))


class _FakeCursor:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def execute(self, sql, params=None):
        self.executed.append((sql, tuple(params or ())))


class _FakeConnection:
    def __init__(self, cur: _FakeCursor) -> None:
        self.cur = cur

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    def cursor(self):
        return self.cur


class _FakePool:
    def __init__(self, conn: _FakeConnection) -> None:
        self.conn = conn

    def acquire(self):
        return self.conn


class _FakeManager:
    """Min MySQLManager with only the mixin's pool/_execute dependency."""

    def __init__(self, pool: _FakePool) -> None:
        import astrbot_plugin_group_history_save_mysql.core.db_mysql as DB

        MySQLManager = DB.MySQLManager
        self.pool = pool
        self._execute = MySQLManager._execute.__get__(self, MySQLManager)
        self.insert_chat_message = MySQLManager.insert_chat_message.__get__(
            self, MySQLManager
        )
        self.insert_image_record = MySQLManager.insert_image_record.__get__(
            self, MySQLManager
        )


class TestVarcharLengthProtection(unittest.TestCase):
    """Over-long VARCHAR metadata is truncated before INSERT (strict sql_mode)."""

    def test_chat_message_clips_all_varchar_columns(self) -> None:
        cur = _FakeCursor()
        mgr = _FakeManager(_FakePool(_FakeConnection(cur)))
        ok = asyncio.run(
            mgr.insert_chat_message(
                group_id="g" * 100,
                sender_id="s" * 100,
                sender_name="n" * 300,
                message_type="t" * 50,
                content="hello",
                message_id="m" * 100,
                at_list="a" * 900,
                reply_id="r" * 100,
            )
        )
        self.assertTrue(ok)
        sql, params = cur.executed[0]
        self.assertIn("INSERT INTO chat_history", sql)
        self.assertEqual(
            params[1:],
            (
                "g" * 32,
                "s" * 32,
                "n" * 128,
                "t" * 16,
                "hello",
                "m" * 64,
                "a" * 512,
                "r" * 64,
            ),
        )

    def test_image_record_clips_metadata_columns(self) -> None:
        cur = _FakeCursor()
        mgr = _FakeManager(_FakePool(_FakeConnection(cur)))
        ok = asyncio.run(
            mgr.insert_image_record(
                group_id="g" * 100,
                sender_id="s" * 100,
                sender_name="n" * 300,
                image_url="https://example.com/img.png",
            )
        )
        self.assertTrue(ok)
        sql, params = cur.executed[0]
        self.assertIn("INSERT INTO image_records", sql)
        self.assertEqual(
            params[1:],
            ("g" * 32, "s" * 32, "n" * 128, "https://example.com/img.png"),
        )
