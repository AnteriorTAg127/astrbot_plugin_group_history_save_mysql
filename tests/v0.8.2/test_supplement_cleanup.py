"""Regression tests for image-summary cleanup and historical rewrite."""

import importlib.util
import logging
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.message_cleanup import (  # noqa: E402
    clean_live_plain_text,
    extract_supplement_image_urls,
    strip_supplement_blocks,
)


def _load_maintenance_module():
    """Load maintenance.py without the plugin's aiomysql dependency."""
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    logger = logging.getLogger("test_supplement_cleanup")
    logger.addHandler(logging.NullHandler())
    api.logger = logger
    astrbot.api = api

    db_pkg = types.ModuleType("core.db_mysql")
    db_pkg.__path__ = [str(ROOT / "core" / "db_mysql")]
    base = types.ModuleType("core.db_mysql.base")
    base.DDL_TIMEOUT_SECONDS = 300.0

    with patch.dict(
        sys.modules,
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "core.db_mysql": db_pkg,
            "core.db_mysql.base": base,
        },
    ):
        spec = importlib.util.spec_from_file_location(
            "core.db_mysql.maintenance", ROOT / "core" / "db_mysql" / "maintenance.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return module


MAINTENANCE = _load_maintenance_module()


class FakeCursor:
    def __init__(self, rows, images, fail_after_mutations=None):
        self.rows = rows
        self.images = images
        self.fail_after_mutations = fail_after_mutations
        self.mutations = 0
        self._result = []
        self.rowcount = 0
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def _maybe_fail(self):
        if (
            self.fail_after_mutations is not None
            and self.mutations >= self.fail_after_mutations
        ):
            raise RuntimeError("simulated database timeout")

    async def execute(self, sql, params=None):
        self.calls.append((sql, params))
        normalized = " ".join(sql.split())
        params = list(params or [])
        if normalized.startswith(
            "SELECT id, content, group_id, sender_id, timestamp FROM chat_history"
        ):
            where = normalized.split(" WHERE ", 1)[1].split(" ORDER BY ", 1)[0]
            index = 0
            rows = list(self.rows)
            if "group_id = %s" in where:
                group_id = params[index]
                index += 1
                rows = [row for row in rows if row["group_id"] == group_id]
            if "timestamp >= %s" in where:
                start = params[index]
                index += 1
                rows = [row for row in rows if row["timestamp"] >= start]
            if "timestamp <= %s" in where:
                end = params[index]
                index += 1
                rows = [row for row in rows if row["timestamp"] <= end]
            last_id = params[index]
            limit = params[index + 1]
            rows = sorted(
                (row for row in rows if row["id"] > last_id),
                key=lambda row: row["id"],
            )[:limit]
            self._result = [
                (
                    row["id"],
                    row["content"],
                    row["group_id"],
                    row["sender_id"],
                    row["timestamp"],
                )
                for row in rows
            ]
            self.rowcount = len(self._result)
        elif normalized.startswith("SELECT DISTINCT image_url FROM image_records"):
            group_id, *urls = params
            wanted = set(urls)
            found = {
                image["image_url"]
                for image in self.images
                if image["group_id"] == group_id and image["image_url"] in wanted
            }
            self._result = [(url,) for url in sorted(found)]
            self.rowcount = len(self._result)
        elif normalized.startswith("UPDATE chat_history"):
            self._maybe_fail()
            cleaned, row_id, old = params
            self.rowcount = 0
            for row in self.rows:
                if row["id"] == row_id and row["content"] == old:
                    row["content"] = cleaned
                    self.rowcount = 1
                    self.mutations += 1
                    break
            self._result = []
        elif normalized.startswith("DELETE FROM chat_history"):
            self._maybe_fail()
            row_id, old = params
            self.rowcount = 0
            for index, row in enumerate(self.rows):
                if row["id"] == row_id and row["content"] == old:
                    del self.rows[index]
                    self.rowcount = 1
                    self.mutations += 1
                    break
            self._result = []
        else:
            raise AssertionError(normalized)

    async def fetchall(self):
        return self._result


class FakeConnection:
    def __init__(self, rows, images, fail_after_mutations=None):
        self.rows = rows
        self.images = images
        self.fail_after_mutations = fail_after_mutations

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def cursor(self):
        return FakeCursor(self.rows, self.images, self.fail_after_mutations)


class FakePool:
    def __init__(self, rows, images, fail_after_mutations=None):
        self.rows = rows
        self.images = images
        self.fail_after_mutations = fail_after_mutations

    def acquire(self):
        return FakeConnection(self.rows, self.images, self.fail_after_mutations)


class FakeManager(MAINTENANCE.MaintenanceMixin):
    def __init__(self, rows, images=None, fail_after_mutations=None):
        self.pool = FakePool(rows, images or [], fail_after_mutations)
        self.calls = []
        self.timeouts = []

    async def _execute(self, cur, sql, params=None, timeout=None):
        self.timeouts.append(timeout)
        self.calls.append((sql, params, timeout))
        return await cur.execute(sql, params)


class StripTests(unittest.TestCase):
    def test_live_cleanup_only_handles_standalone_supplement_components(self):
        generated = "[消息自带内容补充]\n[图片]\n资源链接：https://example.com/a.png"
        self.assertEqual(
            clean_live_plain_text(generated, {"https://example.com/a.png"}), ""
        )
        user_text = (
            "用户文本\n[消息自带内容补充]\n[图片]\n资源链接：https://example.com/a.png"
        )
        self.assertEqual(
            clean_live_plain_text(user_text, {"https://example.com/a.png"}),
            user_text,
        )
        card = "[消息自带内容补充]\n[JSON卡片：以下为消息自带内容]\n标题：keep"
        self.assertEqual(
            clean_live_plain_text(card, {"https://example.com/a.png"}), card
        )

    def test_strips_direct_image_block_and_keeps_preserved_suffix(self):
        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[图片]\n"
            "摘要：[惬意]\n"
            "资源链接：https://example.com/a.png\n"
            "[引用目标]\n"
            "[回复消息ID:123]"
        )
        self.assertEqual(
            strip_supplement_blocks(raw, {"https://example.com/a.png"}),
            "hello\n[引用目标]\n[回复消息ID:123]",
        )

    def test_strips_quote_image_block(self):
        raw = (
            "hello\n[引用消息自带内容补充]\n[图片]\n资源链接：https://example.com/a.png"
        )
        self.assertEqual(
            strip_supplement_blocks(raw, {"https://example.com/a.png"}),
            "hello",
        )

    def test_preserves_voice_transcripts_and_unmarked_text(self):
        text = "hello\n[语音转写（已成功识别）]\n这是一段语音"
        self.assertEqual(
            strip_supplement_blocks(text, {"https://example.com/a.png"}), text
        )
        self.assertEqual(strip_supplement_blocks("普通文本\n"), "普通文本\n")

    def test_removes_whole_message_without_leaving_blank_lines(self):
        raw = "[消息自带内容补充]\n[图片]\n资源链接：https://example.com/a.png"
        self.assertEqual(
            strip_supplement_blocks(raw, {"https://example.com/a.png"}), ""
        )

    def test_keeps_image_when_url_is_not_known_to_be_stored(self):
        raw = "hello\n[消息自带内容补充]\n[图片]\n资源链接：https://example.com/a.png"
        self.assertEqual(strip_supplement_blocks(raw, set()), raw)
        self.assertEqual(
            strip_supplement_blocks(raw, {"https://example.com/other.png"}), raw
        )

    def test_keeps_non_image_rich_blocks(self):
        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[JSON卡片：以下为消息自带内容]\n"
            "标题：重要卡片\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf"
        )
        self.assertEqual(
            strip_supplement_blocks(raw, {"https://example.com/a.png"}), raw
        )

    def test_removes_only_image_segment_from_mixed_block(self):
        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[图片]\n"
            "摘要：[惬意]\n"
            "资源链接：https://example.com/a.png\n"
            "[JSON卡片：以下为消息自带内容]\n"
            "标题：保留卡片"
        )
        self.assertEqual(
            strip_supplement_blocks(raw, {"https://example.com/a.png"}),
            "hello\n[消息自带内容补充]\n[JSON卡片：以下为消息自带内容]\n标题：保留卡片",
        )

    def test_extracts_urls_only_from_supplement_blocks(self):
        text = (
            "用户文本\n"
            "[图片]\n"
            "资源链接：https://user.example/user.png\n"
            "[消息自带内容补充]\n"
            "[图片]\n"
            "资源链接：https://supplement.example/a.png\n"
            "[引用目标]\n"
            "[回复消息ID:1]"
        )
        self.assertEqual(
            extract_supplement_image_urls(text),
            ["https://supplement.example/a.png"],
        )

    def test_user_image_line_outside_supplement_block_is_preserved(self):
        raw = (
            "用户文本\n"
            "[图片]\n"
            "资源链接：https://user.example/user.png\n"
            "[消息自带内容补充]\n"
            "[图片]\n"
            "资源链接：https://supplement.example/a.png"
        )
        self.assertEqual(
            strip_supplement_blocks(raw, {"https://supplement.example/a.png"}),
            "用户文本\n[图片]\n资源链接：https://user.example/user.png",
        )


class RewriteTests(unittest.IsolatedAsyncioTestCase):
    def _rows(self):
        return [
            {
                "id": 1,
                "content": (
                    "hello\n"
                    "[消息自带内容补充]\n"
                    "[图片]\n"
                    "摘要：[惬意]\n"
                    "资源链接：https://example.com/a.png\n"
                    "[引用目标]\n"
                    "[回复消息ID:123]"
                ),
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:00:00",
            },
            {
                "id": 2,
                "content": "[引用消息自带内容补充]\n[图片]\n资源链接：https://example.com/b.png",
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:01:00",
            },
            {
                "id": 3,
                "content": "plain",
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:02:00",
            },
            {
                "id": 4,
                "content": (
                    "other\n[消息自带内容补充]\n[图片]\n"
                    "资源链接：https://example.com/c.png"
                ),
                "group_id": "200",
                "sender_id": "s2",
                "timestamp": "2026-01-02 10:00:00",
            },
            {
                "id": 5,
                "content": (
                    "card\n[消息自带内容补充]\n"
                    "[JSON卡片：以下为消息自带内容]\n标题：important"
                ),
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:03:00",
            },
            {
                "id": 6,
                "content": (
                    "mixed\n[消息自带内容补充]\n[图片]\n"
                    "资源链接：https://example.com/d.png\n"
                    "[JSON卡片：以下为消息自带内容]\n标题：keep"
                ),
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:04:00",
            },
            {
                "id": 7,
                "content": (
                    "stale\n[消息自带内容补充]\n[图片]\n"
                    "资源链接：https://example.com/e.png"
                ),
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:05:00",
            },
        ]

    def _images(self):
        return [
            {
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:00:00",
                "image_url": "https://example.com/a.png",
            },
            {
                "group_id": "100",
                "sender_id": "quoted-user",
                "timestamp": "2026-01-01 09:00:00",
                "image_url": "https://example.com/b.png",
            },
            {
                "group_id": "200",
                "sender_id": "s2",
                "timestamp": "2026-01-02 10:00:00",
                "image_url": "https://example.com/c.png",
            },
            {
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:04:00",
                "image_url": "https://example.com/d.png",
            },
        ]

    async def test_dry_run_reports_without_modifying(self):
        rows = self._rows()
        result = await FakeManager(rows, self._images()).sanitize_supplement_blocks(
            dry_run=True
        )
        self.assertEqual(
            result,
            {
                "success": True,
                "scanned": 7,
                "matched": 4,
                "updated": 0,
                "deleted": 0,
                "empty": 1,
            },
        )
        self.assertEqual(len(rows), 7)
        self.assertIn("https://example.com/a.png", rows[0]["content"])
        self.assertIn("important", rows[4]["content"])
        self.assertIn("keep", rows[5]["content"])
        self.assertIn("https://example.com/e.png", rows[6]["content"])

    async def test_rewrites_and_deletes_within_time_and_group_filter(self):
        rows = self._rows()
        manager = FakeManager(rows, self._images())
        result = await manager.sanitize_supplement_blocks(
            time_start="2026-01-01 00:00:00",
            time_end="2026-01-01 23:59:59",
            group_id="100",
        )
        self.assertEqual(
            result,
            {
                "success": True,
                "scanned": 6,
                "matched": 3,
                "updated": 2,
                "deleted": 1,
                "empty": 1,
            },
        )
        self.assertEqual(rows[0]["content"], "hello\n[引用目标]\n[回复消息ID:123]")
        self.assertEqual([row["id"] for row in rows], [1, 3, 4, 5, 6, 7])
        self.assertEqual(
            rows[2]["content"],
            "other\n[消息自带内容补充]\n[图片]\n资源链接：https://example.com/c.png",
        )
        self.assertIn("important", rows[3]["content"])
        self.assertIn("keep", rows[4]["content"])
        self.assertIn("https://example.com/e.png", rows[5]["content"])

    async def test_running_twice_is_idempotent_and_keeps_unstored_images(self):
        rows = self._rows()
        manager = FakeManager(rows, self._images())
        first = await manager.sanitize_supplement_blocks()
        second = await manager.sanitize_supplement_blocks()
        self.assertEqual(first["updated"], 3)
        self.assertEqual(first["deleted"], 1)
        self.assertTrue(second["success"])
        self.assertEqual(second["matched"], 0)
        self.assertEqual([row["id"] for row in rows], [1, 3, 4, 5, 6, 7])
        self.assertEqual(rows[2]["content"], "other")
        self.assertIn("keep", rows[4]["content"])
        self.assertIn("https://example.com/e.png", rows[5]["content"])

    async def test_scan_uses_primary_key_ranges_and_maintenance_timeout(self):
        manager = FakeManager(self._rows(), self._images())
        await manager.sanitize_supplement_blocks(dry_run=True)
        self.assertTrue(manager.calls)
        self.assertTrue(all(" LIKE " not in sql.upper() for sql, _, _ in manager.calls))
        self.assertTrue(manager.timeouts)
        self.assertTrue(all(timeout == 300.0 for timeout in manager.timeouts))
        first_sql = " ".join(manager.calls[0][0].split())
        self.assertIn("FORCE INDEX (PRIMARY)", first_sql)
        self.assertIn("ORDER BY id ASC", first_sql)
        self.assertNotIn("LIKE", first_sql)

    async def test_partial_failure_preserves_completed_counts(self):
        rows = self._rows()
        manager = FakeManager(rows, self._images(), fail_after_mutations=1)
        result = await manager.sanitize_supplement_blocks()
        self.assertFalse(result["success"])
        self.assertEqual(result["scanned"], 7)
        self.assertEqual(result["matched"], 2)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(result["empty"], 1)
        self.assertEqual(rows[0]["content"], "hello\n[引用目标]\n[回复消息ID:123]")
        self.assertEqual(
            rows[1]["content"],
            "[引用消息自带内容补充]\n[图片]\n资源链接：https://example.com/b.png",
        )


if __name__ == "__main__":
    unittest.main()
