"""Regression tests for supplement-block stripping and historical rewrite."""

import importlib.util
import logging
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.message_cleanup import strip_supplement_blocks  # noqa: E402


def _load_maintenance_module():
    """Load maintenance.py without the plugin's aiomysql dependency."""
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    logger = logging.getLogger("test_supplement_cleanup")
    logger.addHandler(logging.NullHandler())
    api.logger = logger
    astrbot.api = api
    sys.modules.setdefault("astrbot", astrbot)
    sys.modules.setdefault("astrbot.api", api)

    db_pkg = types.ModuleType("core.db_mysql")
    db_pkg.__path__ = [str(ROOT / "core" / "db_mysql")]
    sys.modules["core.db_mysql"] = db_pkg
    base = types.ModuleType("core.db_mysql.base")
    base.DDL_TIMEOUT_SECONDS = 300.0
    sys.modules["core.db_mysql.base"] = base

    spec = importlib.util.spec_from_file_location(
        "core.db_mysql.maintenance", ROOT / "core" / "db_mysql" / "maintenance.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


MAINTENANCE = _load_maintenance_module()


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self._result = []
        self.rowcount = 0
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, sql, params=None):
        self.calls.append((sql, params))
        normalized = " ".join(sql.split())
        params = list(params or [])
        if normalized.startswith("SELECT id, content"):
            markers = params[:2]
            rows = [
                row
                for row in self.rows
                if any(marker.strip("%") in row["content"] for marker in markers)
            ]
            index = 2
            if "group_id = %s" in normalized:
                group_id = params[index]
                rows = [row for row in rows if row["group_id"] == group_id]
                index += 1
            if "timestamp >= %s" in normalized:
                start = params[index]
                rows = [row for row in rows if row["timestamp"] >= start]
                index += 1
            if "timestamp <= %s" in normalized:
                end = params[index]
                rows = [row for row in rows if row["timestamp"] <= end]
            rows = [row for row in rows if row["id"] > params[-2]]
            self._result = [(row["id"], row["content"]) for row in rows[: params[-1]]]
            self.rowcount = len(self._result)
        elif normalized.startswith("UPDATE chat_history"):
            cleaned, row_id, old = params
            self.rowcount = 0
            for row in self.rows:
                if row["id"] == row_id and row["content"] == old:
                    row["content"] = cleaned
                    self.rowcount = 1
                    break
            self._result = []
        elif normalized.startswith("DELETE FROM chat_history"):
            row_id, old = params
            self.rowcount = 0
            for index, row in enumerate(self.rows):
                if row["id"] == row_id and row["content"] == old:
                    del self.rows[index]
                    self.rowcount = 1
                    break
            self._result = []
        else:
            raise AssertionError(normalized)

    async def fetchall(self):
        return self._result


class FakeConnection:
    def __init__(self, rows):
        self.rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def cursor(self):
        return FakeCursor(self.rows)


class FakePool:
    def __init__(self, rows):
        self.rows = rows

    def acquire(self):
        return FakeConnection(self.rows)


class FakeManager(MAINTENANCE.MaintenanceMixin):
    def __init__(self, rows):
        self.pool = FakePool(rows)

    async def _execute(self, cur, sql, params=None, timeout=None):
        return await cur.execute(sql, params)


class StripTests(unittest.TestCase):
    def test_strips_direct_block_and_keeps_preserved_suffix(self):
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
            strip_supplement_blocks(raw),
            "hello\n[引用目标]\n[回复消息ID:123]",
        )

    def test_strips_quote_block(self):
        raw = (
            "hello\n[引用消息自带内容补充]\n[图片]\n资源链接：https://example.com/a.png"
        )
        self.assertEqual(strip_supplement_blocks(raw), "hello")

    def test_preserves_voice_transcripts_and_unmarked_text(self):
        text = "hello\n[语音转写（已成功识别）]\n这是一段语音"
        self.assertEqual(strip_supplement_blocks(text), text)
        self.assertEqual(strip_supplement_blocks("普通文本\n"), "普通文本\n")

    def test_removes_whole_message_without_leaving_blank_lines(self):
        raw = "[消息自带内容补充]\n[图片]\n资源链接：https://example.com/a.png"
        self.assertEqual(strip_supplement_blocks(raw), "")


class RewriteTests(unittest.IsolatedAsyncioTestCase):
    def _rows(self):
        return [
            {
                "id": 1,
                "content": "hello\n[消息自带内容补充]\n[图片]\n[引用目标]\nID:1",
                "group_id": "100",
                "timestamp": "2026-01-01 10:00:00",
            },
            {
                "id": 2,
                "content": "[引用消息自带内容补充]\n[图片]\n资源链接：url",
                "group_id": "100",
                "timestamp": "2026-01-01 10:01:00",
            },
            {
                "id": 3,
                "content": "plain",
                "group_id": "100",
                "timestamp": "2026-01-01 10:02:00",
            },
            {
                "id": 4,
                "content": "other\n[消息自带内容补充]\n[图片]",
                "group_id": "200",
                "timestamp": "2026-01-02 10:00:00",
            },
        ]

    async def test_dry_run_reports_without_modifying(self):
        rows = self._rows()
        result = await FakeManager(rows).sanitize_supplement_blocks(dry_run=True)
        self.assertEqual(
            result,
            {
                "success": True,
                "scanned": 3,
                "matched": 3,
                "updated": 0,
                "deleted": 0,
                "empty": 1,
            },
        )
        self.assertEqual(len(rows), 4)

    async def test_rewrites_and_deletes_within_time_and_group_filter(self):
        rows = self._rows()
        manager = FakeManager(rows)
        result = await manager.sanitize_supplement_blocks(
            time_start="2026-01-01 00:00:00",
            time_end="2026-01-01 23:59:59",
            group_id="100",
        )
        self.assertEqual(
            result,
            {
                "success": True,
                "scanned": 2,
                "matched": 2,
                "updated": 1,
                "deleted": 1,
                "empty": 1,
            },
        )
        self.assertEqual(rows[0]["content"], "hello\n[引用目标]\nID:1")
        self.assertEqual([row["id"] for row in rows], [1, 3, 4])

    async def test_running_second_time_leaves_unrelated_row_only(self):
        rows = self._rows()
        manager = FakeManager(rows)
        await manager.sanitize_supplement_blocks()
        result = await manager.sanitize_supplement_blocks()
        self.assertTrue(result["success"])
        self.assertEqual(result["matched"], 0)
        self.assertEqual([row["id"] for row in rows], [1, 3, 4])
        self.assertEqual(rows[2]["content"], "other")


if __name__ == "__main__":
    unittest.main()
