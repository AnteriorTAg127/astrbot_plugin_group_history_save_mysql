"""Regression test for periodic retry of failed live-path buffered records."""

import asyncio
import sys
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

import data.plugins  # noqa: E402

data.plugins.__path__._path.insert(0, str(PLUGIN_ROOT.parent))
PACKAGE = f"data.plugins.{PLUGIN_ROOT.name}"
from importlib import import_module  # noqa: E402

MessageSaver = import_module(f"{PACKAGE}.core.saver").MessageSaver
_saver_file = sys.modules[MessageSaver.__module__].__file__
assert _saver_file and Path(_saver_file).resolve().is_relative_to(PLUGIN_ROOT)


class _FakeConfig:
    pass


class _FakeMySQLMgr:
    def __init__(self) -> None:
        self.chat_calls: list[dict] = []
        self.fail_next = False

    async def insert_chat_message(self, **kwargs):
        if self.fail_next:
            self.fail_next = False
            return False
        self.chat_calls.append(kwargs)
        return True

    async def get_existing_message_ids(self, *args, **kwargs):
        return set()

    async def get_existing_image_urls(self, *args, **kwargs):
        return set()


class TestPendingRetry(unittest.TestCase):
    """Failed live writes are re-flushed by start_pending_retry(), not stranded."""

    def test_periodic_retry_flushes_rebuffered_record(self) -> None:
        async def run() -> None:
            mysql = _FakeMySQLMgr()
            saver = MessageSaver(mysql, _FakeConfig())
            saver.set_initialized()
            saver._pending_records.append(
                {
                    "group_id": "111",
                    "sender_id": "222",
                    "sender_name": "N",
                    "text_parts": ["hello"],
                    "message_type": "text",
                    "message_id": "m1",
                    "at_list": "",
                    "reply_id": "",
                    "timestamp": None,
                    "image_urls": [],
                }
            )
            saver.start_pending_retry(interval=0.01)
            try:
                for _ in range(50):
                    await asyncio.sleep(0.01)
                    if not saver.has_pending:
                        break
                self.assertFalse(saver.has_pending, "buffered record was never retried")
                self.assertEqual([c["message_id"] for c in mysql.chat_calls], ["m1"])
            finally:
                await saver.stop_pending_retry()

        asyncio.run(run())

    def test_retry_respects_backfill_gate(self) -> None:
        """Periodic retry must not write records of backfill-gated groups."""

        async def run() -> None:
            mysql = _FakeMySQLMgr()
            saver = MessageSaver(mysql, _FakeConfig())
            saver.set_initialized()
            saver.begin_backfill("gated")
            saver._pending_records.append(
                {
                    "group_id": "gated",
                    "sender_id": "222",
                    "sender_name": "N",
                    "text_parts": ["gated message"],
                    "image_urls": [],
                    "message_id": "m_gated",
                    "at_list": "",
                    "reply_id": "",
                    "timestamp": None,
                }
            )
            saver._pending_records.append(
                {
                    "group_id": "live",
                    "sender_id": "222",
                    "sender_name": "N",
                    "text_parts": ["live message"],
                    "image_urls": [],
                    "message_id": "m_live",
                    "at_list": "",
                    "reply_id": "",
                    "timestamp": None,
                }
            )
            saver.start_pending_retry(interval=0.01)
            try:
                for _ in range(50):
                    await asyncio.sleep(0.01)
                    if not any(r["group_id"] == "live" for r in saver._pending_records):
                        break
                self.assertEqual(
                    [c["message_id"] for c in mysql.chat_calls], ["m_live"]
                )
                self.assertEqual(
                    [r["message_id"] for r in saver._pending_records], ["m_gated"]
                )
                # end_backfill flushes the gated group with dedup.
                await saver.end_backfill("gated")
                self.assertEqual(
                    [c["message_id"] for c in mysql.chat_calls], ["m_live", "m_gated"]
                )
                self.assertFalse(saver.has_pending)
            finally:
                await saver.stop_pending_retry()

        asyncio.run(run())
