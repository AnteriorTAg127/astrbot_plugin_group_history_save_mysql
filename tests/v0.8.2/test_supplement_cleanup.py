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
    image_url_base,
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


def _load_saver_module():
    """Load saver.py without requiring an installed AstrBot runtime."""
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    logger = logging.getLogger("test_supplement_cleanup_saver")
    logger.addHandler(logging.NullHandler())
    api.logger = logger
    components = types.ModuleType("astrbot.api.message_components")
    components.Plain = type("Plain", (), {})
    components.Image = type("Image", (), {})

    class _Reply:
        def __init__(self, id=None):
            self.id = id

    class _At:
        def __init__(self, qq=None):
            self.qq = qq

    components.Reply = _Reply
    components.At = _At
    api.message_components = components
    events = types.ModuleType("astrbot.api.event")
    events.AstrMessageEvent = type("AstrMessageEvent", (), {})
    astrbot.api = api

    with patch.dict(
        sys.modules,
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.message_components": components,
            "astrbot.api.event": events,
        },
    ):
        import core.saver as saver_module
    return saver_module


SAVER = _load_saver_module()


def _load_storage_module():
    """Load the sanitize endpoint without booting the full Web API."""
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    logger = logging.getLogger("test_supplement_cleanup_storage")
    logger.addHandler(logging.NullHandler())
    api.logger = logger
    astrbot.api = api

    web = types.ModuleType("astrbot.api.web")

    class _Request:
        payload = {}

        async def json(self, default=None):
            return self.payload if self.payload is not None else default

    web.request = _Request()
    web.json_response = lambda data: {"ok": True, "data": data}
    web.error_response = lambda message, status_code=500, data=None: {
        "ok": False,
        "status_code": status_code,
        "message": message,
        "data": data,
    }
    api.web = web

    webapi_pkg = types.ModuleType("core.webapi")
    webapi_pkg.__path__ = [str(ROOT / "core" / "webapi")]
    base = types.ModuleType("core.webapi.base")
    base.CHALLENGE_MAX = 100
    base.CHALLENGE_TTL = 300
    base.make_challenge = lambda: ("id", "question", 0)

    with patch.dict(
        sys.modules,
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.web": web,
            "core.webapi": webapi_pkg,
            "core.webapi.base": base,
        },
    ):
        spec = importlib.util.spec_from_file_location(
            "core.webapi.storage", ROOT / "core" / "webapi" / "storage.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return module, web.request


STORAGE, STORAGE_REQUEST = _load_storage_module()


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
            "SELECT id, content, group_id, sender_id, timestamp, reply_id "
            "FROM chat_history"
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
                    row.get("reply_id", ""),
                )
                for row in rows
            ]
            self.rowcount = len(self._result)
        elif normalized.startswith("SELECT DISTINCT image_url FROM image_records"):
            group_id, *bases = params
            wanted = set(bases)
            found = {
                image["image_url"]
                for image in self.images
                if image["group_id"] == group_id
                and image_url_base(image["image_url"]) in wanted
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
        self.assertEqual(clean_live_plain_text(card, {"https://example.com/a.png"}), "")

    def test_strips_direct_image_and_reply_target_blocks(self):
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
            strip_supplement_blocks(raw, {"https://example.com/a.png"}, reply_id="123"),
            "hello",
        )

    def test_strips_quote_image_block(self):
        raw = (
            "hello\n[引用消息自带内容补充]\n[图片]\n资源链接：https://example.com/a.png"
        )
        self.assertEqual(
            strip_supplement_blocks(raw, {"https://example.com/a.png"}, reply_id="123"),
            "hello",
        )

    def test_preserves_voice_transcripts_and_unmarked_text(self):
        text = "hello\n[语音转写（已成功识别）]\n这是一段语音"
        self.assertEqual(
            strip_supplement_blocks(text, {"https://example.com/a.png"}), text
        )
        self.assertEqual(strip_supplement_blocks("普通文本\n"), "普通文本\n")

    def test_removes_poke_placeholder_blocks_without_image_lookup(self):
        for placeholder in (
            "[poke: 未提供可读内容]",
            "[poke：未提供可读内容]",
            "[dice: 未提供可读内容]",
            "[nodes: 未提供可读内容]",
            "[未知消息类型：未提供可读内容]",
        ):
            raw = f"hello\n[消息自带内容补充]\n{placeholder}"
            self.assertEqual(strip_supplement_blocks(raw), "hello")
            only = f"[消息自带内容补充]\n{placeholder}"
            self.assertEqual(strip_supplement_blocks(only), "")

    def test_removes_actual_component_type_placeholders(self):
        # angel_eye lowercases AstrBot ComponentType values, so CamelCase
        # names such as ButtonInteraction become buttoninteraction.
        for kind in (
            "actionrow",
            "button",
            "buttoninteraction",
            "contact",
            "dice",
            "interactiveview",
            "location",
            "music",
            "nodes",
            "poke",
            "rps",
            "shake",
            "share",
            "uiinteraction",
            "unknown",
        ):
            raw = f"hello\n[消息自带内容补充]\n[{kind}：未提供可读内容]"
            self.assertEqual(strip_supplement_blocks(raw), "hello")
            only = f"[消息自带内容补充]\n[{kind}：未提供可读内容]"
            self.assertEqual(strip_supplement_blocks(only), "")

    def test_preserves_unknown_placeholder_like_user_text(self):
        raw = "hello\n[消息自带内容补充]\n[自定义：未提供可读内容]"
        self.assertEqual(strip_supplement_blocks(raw), raw)
        face = "hello\n[消息自带内容补充]\n[face：未提供可读内容]"
        self.assertEqual(strip_supplement_blocks(face), face)

    def test_preserved_blocks_keep_nested_reply_targets(self):
        for marker in (
            "[语音转写（已成功识别）]",
            "[引用消息正文]",
        ):
            raw = f"{marker}\n[引用目标]\n[回复消息ID:123]\nquoted text"
            self.assertEqual(strip_supplement_blocks(raw, set(), "123"), raw)

    def test_removes_only_reply_id_lines_matching_saved_reply_id(self):
        raw = "hello\n[引用目标]\n[回复消息ID:1]\n[回复消息ID:-2]\nworld"
        self.assertEqual(
            strip_supplement_blocks(raw, reply_id="1"),
            "hello\n[引用目标]\n[回复消息ID:-2]\nworld",
        )
        only = "[引用目标]\n[回复消息ID:1]\n[回复消息ID:2]"
        self.assertEqual(
            strip_supplement_blocks(only, reply_id="1"),
            "[引用目标]\n[回复消息ID:2]",
        )
        self.assertEqual(strip_supplement_blocks(raw), raw)
        self.assertEqual(strip_supplement_blocks(raw, reply_id="999"), raw)
        self.assertEqual(
            strip_supplement_blocks("hello\n[引用目标]\n用户文本"),
            "hello\n[引用目标]\n用户文本",
        )
        self.assertEqual(
            strip_supplement_blocks("hello\n[引用目标]"),
            "hello\n[引用目标]",
        )

    def test_mixed_supplement_removes_poke_and_card_content(self):
        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[poke: 未提供可读内容]\n"
            "[JSON卡片：以下为消息自带内容]\n"
            "标题：keep"
        )
        self.assertEqual(strip_supplement_blocks(raw), "hello")

    def test_live_cleanup_drops_poke_and_reply_target_components(self):
        self.assertEqual(
            clean_live_plain_text("[消息自带内容补充]\n[poke: 未提供可读内容]"),
            "",
        )
        self.assertEqual(
            clean_live_plain_text("[引用目标]\n[回复消息ID:123]", reply_id="123"),
            "",
        )
        self.assertEqual(
            clean_live_plain_text("[引用目标]\n[回复消息ID:123]"),
            "[引用目标]\n[回复消息ID:123]",
        )
        user_text = "[引用目标]\n用户自己写的"
        self.assertEqual(clean_live_plain_text(user_text), user_text)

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

    def test_removes_cards_but_keeps_other_rich_blocks(self):
        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[JSON卡片：以下为消息自带内容]\n"
            "应用：com.tencent.miniapp_01\n"
            "提示：[QQ小程序]刷大红了\n"
            "标题：重要卡片\n"
            "文字：刷大红了\n"
            "来源：哔哩哔哩\n"
            "类别：小程序\n"
            "链接：https://b23.tv/VUF2FRK\n"
            "预览图：https://example.com/preview.png\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf"
        )
        self.assertEqual(
            strip_supplement_blocks(raw, {"https://example.com/a.png"}),
            "hello\n"
            "[消息自带内容补充]\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf",
        )

    def test_removes_image_and_card_from_mixed_block(self):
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
            strip_supplement_blocks(raw, {"https://example.com/a.png"}), "hello"
        )

    def test_card_cleanup_keeps_unlabelled_lines(self):
        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[JSON卡片：以下为消息自带内容]\n"
            "标题：line1\n"
            "line2\n"
            "文字：desc\n"
            "[内容较长，余下部分未展开]\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf"
        )
        self.assertEqual(
            strip_supplement_blocks(raw),
            "hello\n"
            "[消息自带内容补充]\n"
            "line2\n"
            "文字：desc\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf",
        )

        raw_xml = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[XML卡片：以下为消息自带内容]\n"
            "标题内容\n"
            "line2\n"
            "[内容较长，余下部分未展开]\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf"
        )
        self.assertEqual(
            strip_supplement_blocks(raw_xml),
            "hello\n"
            "[消息自带内容补充]\n"
            "标题内容\n"
            "line2\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf",
        )

        self.assertEqual(
            clean_live_plain_text(
                "[消息自带内容补充]\n[JSON卡片：以下为消息自带内容]\n标题：line1\nline2"
            ),
            "[消息自带内容补充]\nline2",
        )

    def test_removes_bare_card_blocks_outside_supplement(self):
        raw = (
            "hello\n"
            "[JSON卡片：以下为消息自带内容]\n"
            "应用：com.tencent.miniapp_01\n"
            "标题：line1\n"
            "line2\n"
            "[引用目标]\n"
            "[回复消息ID:123]"
        )
        self.assertEqual(
            strip_supplement_blocks(raw, reply_id="123"),
            "hello\nline2",
        )

    def test_card_does_not_consume_following_markdown_segment(self):
        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[JSON卡片：以下为消息自带内容]\n"
            "标题：card\n"
            "用户文本（Markdown段落）\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf"
        )
        self.assertEqual(
            strip_supplement_blocks(raw),
            "hello\n"
            "[消息自带内容补充]\n"
            "用户文本（Markdown段落）\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf",
        )

    def test_card_does_not_consume_generic_rich_block(self):
        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[JSON卡片：以下为消息自带内容]\n"
            "标题：card\n"
            "[share]\n"
            "标题：分享\n"
            "资源链接：https://example.com"
        )
        self.assertEqual(
            strip_supplement_blocks(raw),
            "hello\n"
            "[消息自带内容补充]\n"
            "[share]\n"
            "标题：分享\n"
            "资源链接：https://example.com",
        )

    def test_card_does_not_consume_trailing_user_text(self):
        raw = "hello\n[JSON卡片：以下为消息自带内容]\n标题：card\n这是普通用户文本"
        self.assertEqual(
            strip_supplement_blocks(raw),
            "hello\n这是普通用户文本",
        )

        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[JSON卡片：以下为消息自带内容]\n"
            "标题：card\n"
            "这是普通用户文本"
        )
        self.assertEqual(
            strip_supplement_blocks(raw),
            "hello\n[消息自带内容补充]\n这是普通用户文本",
        )

    def test_card_does_not_consume_multiline_markdown_without_boundary(self):
        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[JSON卡片：以下为消息自带内容]\n"
            "标题：card\n"
            "md line 1\n"
            "md line 2\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf"
        )
        self.assertEqual(
            strip_supplement_blocks(raw),
            "hello\n"
            "[消息自带内容补充]\n"
            "md line 1\n"
            "md line 2\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf",
        )

    def test_card_stops_before_unlabelled_line_even_with_later_label(self):
        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[JSON卡片：以下为消息自带内容]\n"
            "标题：card\n"
            "md line\n"
            "标题：后续不是卡片"
        )
        self.assertEqual(
            strip_supplement_blocks(raw),
            "hello\n[消息自带内容补充]\nmd line\n标题：后续不是卡片",
        )

        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[JSON卡片：以下为消息自带内容]\n"
            "标题：card\n"
            "md line\n"
            "\n"
            "标题：后续不是卡片"
        )
        self.assertEqual(
            strip_supplement_blocks(raw),
            "hello\n[消息自带内容补充]\nmd line\n\n标题：后续不是卡片",
        )

        raw_end = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[JSON卡片：以下为消息自带内容]\n"
            "标题：card\n"
            "md line 1\n"
            "md line 2"
        )
        self.assertEqual(
            strip_supplement_blocks(raw_end),
            "hello\n[消息自带内容补充]\nmd line 1\nmd line 2",
        )

    def test_xml_card_does_not_consume_following_markdown(self):
        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[XML卡片：以下为消息自带内容]\n"
            "标题内容\n"
            "line2\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf"
        )
        self.assertEqual(
            strip_supplement_blocks(raw),
            "hello\n"
            "[消息自带内容补充]\n"
            "标题内容\n"
            "line2\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf",
        )

    def test_removes_invalid_cards_and_xml_card_headers(self):
        for header in (
            "[JSON卡片：原文格式无效或过长]",
            "[XML卡片：原文格式无效或过长]",
            "[XML卡片：未解析含实体声明的内容]",
            "[XML卡片：原文解析失败]",
        ):
            raw = f"hello\n[消息自带内容补充]\n{header}"
            self.assertEqual(strip_supplement_blocks(raw), "hello")

        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[XML卡片：以下为消息自带内容]\n"
            "标题内容\n"
            "链接：https://example.com/card\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf"
        )
        self.assertEqual(
            strip_supplement_blocks(raw),
            "hello\n"
            "[消息自带内容补充]\n"
            "标题内容\n"
            "链接：https://example.com/card\n"
            "[合并转发：以下为转发内容]\n"
            "[转发条目1]\n"
            "文件：report.pdf",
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

    def test_extracts_and_strips_multiline_image_metadata(self):
        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[图片]\n"
            "摘要：line1\n"
            "line2\n"
            "附带文本：text1\n"
            "text2\n"
            "资源链接：https://example.com/a.png\n"
            "[引用目标]\n"
            "[回复消息ID:123]"
        )
        self.assertEqual(
            extract_supplement_image_urls(raw),
            ["https://example.com/a.png"],
        )
        self.assertEqual(
            strip_supplement_blocks(raw, {"https://example.com/a.png"}, reply_id="123"),
            "hello",
        )

    def test_matches_credential_redacted_and_html_escaped_urls(self):
        raw = (
            "hello\n"
            "[消息自带内容补充]\n"
            "[图片]\n"
            "摘要：[惬意]\n"
            "资源链接：https://multimedia.nt.qq.com.cn/download"
            "?appid=1407&fileid=abc&spec=0"
        )
        stored = (
            "https://multimedia.nt.qq.com.cn/download"
            "?appid=1407&amp;fileid=abc&amp;rkey=secret&amp;spec=0"
        )
        self.assertEqual(strip_supplement_blocks(raw, {stored}), "hello")

    def test_dashboard_preview_uses_predicted_counts(self):
        js = (ROOT / "pages" / "dashboard" / "storage.js").read_text(encoding="utf-8")
        self.assertIn("predicted_updated", js)
        self.assertIn("predicted_deleted", js)
        self.assertIn("willUpdate + willDelete === 0", js)
        self.assertNotIn("data.updated + data.deleted === 0", js)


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
                "reply_id": "123",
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
                "matched": 5,
                "updated": 0,
                "deleted": 0,
                "empty": 1,
                "predicted_updated": 4,
                "predicted_deleted": 1,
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
                "matched": 4,
                "updated": 3,
                "deleted": 1,
                "empty": 1,
                "predicted_updated": 3,
                "predicted_deleted": 1,
            },
        )
        self.assertEqual(rows[0]["content"], "hello")
        self.assertEqual([row["id"] for row in rows], [1, 3, 4, 5, 6, 7])
        self.assertEqual(
            rows[2]["content"],
            "other\n[消息自带内容补充]\n[图片]\n资源链接：https://example.com/c.png",
        )
        self.assertEqual(rows[3]["content"], "card")
        self.assertEqual(rows[4]["content"], "mixed")
        self.assertIn("https://example.com/e.png", rows[5]["content"])

    async def test_running_twice_is_idempotent_and_keeps_unstored_images(self):
        rows = self._rows()
        manager = FakeManager(rows, self._images())
        first = await manager.sanitize_supplement_blocks()
        second = await manager.sanitize_supplement_blocks()
        self.assertEqual(first["updated"], 4)
        self.assertEqual(first["deleted"], 1)
        self.assertTrue(second["success"])
        self.assertEqual(second["matched"], 0)
        self.assertEqual([row["id"] for row in rows], [1, 3, 4, 5, 6, 7])
        self.assertEqual(rows[2]["content"], "other")
        self.assertEqual(rows[4]["content"], "mixed")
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
        self.assertEqual(result["predicted_updated"], 1)
        self.assertEqual(result["predicted_deleted"], 1)
        self.assertEqual(rows[0]["content"], "hello")
        self.assertEqual(
            rows[1]["content"],
            "[引用消息自带内容补充]\n[图片]\n资源链接：https://example.com/b.png",
        )

    async def test_historical_cleanup_matches_rkey_and_html_escaped_urls(self):
        rows = [
            {
                "id": 1,
                "content": (
                    "hello\n"
                    "[消息自带内容补充]\n"
                    "[图片]\n"
                    "资源链接：https://multimedia.nt.qq.com.cn/download"
                    "?appid=1407&amp;fileid=abc&amp;spec=0"
                ),
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:00:00",
            }
        ]
        images = [
            {
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:00:00",
                "image_url": (
                    "https://multimedia.nt.qq.com.cn/download"
                    "?appid=1407&fileid=abc&rkey=secret&spec=0"
                ),
            }
        ]
        result = await FakeManager(rows, images).sanitize_supplement_blocks()
        self.assertTrue(result["success"])
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["predicted_updated"], 1)
        self.assertEqual(rows[0]["content"], "hello")

    async def test_historical_cleanup_removes_poke_and_reply_target_without_images(
        self,
    ):
        rows = [
            {
                "id": 1,
                "content": "[消息自带内容补充]\n[poke: 未提供可读内容]",
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:00:00",
            },
            {
                "id": 2,
                "content": "hello\n[引用目标]\n[回复消息ID:123]",
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:01:00",
                "reply_id": "123",
            },
            {
                "id": 3,
                "content": "hello\n[引用目标]\n用户文本",
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:02:00",
            },
            {
                "id": 4,
                "content": (
                    "hello\n"
                    "[消息自带内容补充]\n"
                    "[poke: 未提供可读内容]\n"
                    "[JSON卡片：以下为消息自带内容]\n"
                    "标题：keep"
                ),
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:03:00",
            },
        ]
        manager = FakeManager(rows, [])
        result = await manager.sanitize_supplement_blocks(
            time_start="2026-01-01 00:00:00",
            time_end="2026-01-01 23:59:59",
            group_id="100",
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["scanned"], 4)
        self.assertEqual(result["matched"], 3)
        self.assertEqual(result["updated"], 2)
        self.assertEqual(result["deleted"], 1)
        self.assertEqual(result["empty"], 1)
        self.assertEqual([row["id"] for row in rows], [2, 3, 4])
        self.assertEqual(rows[0]["content"], "hello")
        self.assertEqual(rows[1]["content"], "hello\n[引用目标]\n用户文本")
        self.assertEqual(rows[2]["content"], "hello")
        self.assertFalse(any("image_records" in sql for sql, _, _ in manager.calls))

    async def test_historical_cleanup_preserves_unverified_reply_targets(self):
        rows = [
            {
                "id": 1,
                "content": "[引用目标]\n[回复消息ID:123]",
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:00:00",
                "reply_id": "",
            },
            {
                "id": 2,
                "content": "[引用目标]\n[回复消息ID:123]",
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:01:00",
                "reply_id": "999",
            },
            {
                "id": 3,
                "content": "[引用目标]\n[回复消息ID:123]",
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:02:00",
                "reply_id": "123",
            },
        ]
        manager = FakeManager(rows, [])
        result = await manager.sanitize_supplement_blocks()
        self.assertTrue(result["success"])
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(result["empty"], 1)
        self.assertEqual(result["predicted_updated"], 1)
        self.assertEqual(result["predicted_deleted"], 0)
        self.assertEqual([row["id"] for row in rows], [1, 2, 3])
        self.assertEqual(rows[0]["content"], "[引用目标]\n[回复消息ID:123]")
        self.assertEqual(rows[1]["content"], "[引用目标]\n[回复消息ID:123]")
        self.assertEqual(rows[2]["content"], "")

    async def test_historical_cleanup_keeps_empty_image_reply_row(self):
        rows = [
            {
                "id": 1,
                "content": (
                    "[消息自带内容补充]\n"
                    "[图片]\n"
                    "资源链接：https://example.com/a.png\n"
                    "[引用目标]\n"
                    "[回复消息ID:123]"
                ),
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:00:00",
                "reply_id": "123",
            }
        ]
        images = [
            {
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:00:00",
                "image_url": "https://example.com/a.png",
            }
        ]
        result = await FakeManager(rows, images).sanitize_supplement_blocks()
        self.assertTrue(result["success"])
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(result["empty"], 1)
        self.assertEqual(result["predicted_updated"], 1)
        self.assertEqual(result["predicted_deleted"], 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "")
        self.assertEqual(rows[0]["reply_id"], "123")

    async def test_historical_cleanup_keeps_empty_card_reply_row(self):
        rows = [
            {
                "id": 1,
                "content": (
                    "[消息自带内容补充]\n"
                    "[JSON卡片：以下为消息自带内容]\n"
                    "应用：com.tencent.miniapp_01\n"
                    "标题：哔哩哔哩"
                ),
                "group_id": "100",
                "sender_id": "s1",
                "timestamp": "2026-01-01 10:00:00",
                "reply_id": "123",
            }
        ]
        result = await FakeManager(rows, []).sanitize_supplement_blocks()
        self.assertTrue(result["success"])
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(result["empty"], 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "")
        self.assertEqual(rows[0]["reply_id"], "123")


class FakePersistMysql:
    def __init__(self, image_ok, chat_ok=True):
        self.image_ok = image_ok
        self.chat_ok = chat_ok
        self.chat_content = None
        self.chat_kwargs = []
        self.images = []

    async def insert_image_record(self, **kwargs):
        self.images.append(kwargs["image_url"])
        return self.image_ok

    async def insert_chat_message(self, **kwargs):
        self.chat_kwargs.append(kwargs)
        self.chat_content = kwargs["content"]
        return self.chat_ok


class PersistCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_image_insert_failure_keeps_summary_in_text(self):
        mysql = FakePersistMysql(image_ok=False)
        saver = SAVER.MessageSaver(mysql, None)
        raw = (
            "[消息自带内容补充]\n"
            "[图片]\n"
            "摘要：[惬意]\n"
            "资源链接：https://example.com/a.png"
        )
        ok = await saver._persist_message(
            "100",
            "s1",
            "name",
            ["hello", raw],
            ["https://example.com/a.png"],
            "m1",
            rebuffer_on_fail=False,
        )
        self.assertFalse(ok)
        self.assertEqual(mysql.chat_content, "hello\n" + raw)

    async def test_image_insert_success_cleans_summary(self):
        mysql = FakePersistMysql(image_ok=True)
        saver = SAVER.MessageSaver(mysql, None)
        raw = "[消息自带内容补充]\n[图片]\n资源链接：https://example.com/a.png"
        ok = await saver._persist_message(
            "100",
            "s1",
            "name",
            ["hello", raw],
            ["https://example.com/a.png"],
            "m1",
            rebuffer_on_fail=False,
        )
        self.assertTrue(ok)
        self.assertEqual(mysql.chat_content, "hello")

    async def test_pre_stored_image_cleans_summary_without_reinsert(self):
        mysql = FakePersistMysql(image_ok=True)
        saver = SAVER.MessageSaver(mysql, None)
        raw = "[消息自带内容补充]\n[图片]\n资源链接：https://example.com/a.png"
        ok = await saver._persist_message(
            "100",
            "s1",
            "name",
            ["hello", raw],
            [],
            "m1",
            rebuffer_on_fail=False,
            pre_stored_urls={"https://example.com/a.png"},
        )
        self.assertTrue(ok)
        self.assertEqual(mysql.chat_content, "hello")
        self.assertEqual(mysql.images, [])

    async def test_live_saver_drops_poke_and_reply_target_blocks(self):
        mysql = FakePersistMysql(image_ok=True)
        saver = SAVER.MessageSaver(mysql, None)
        ok = await saver._persist_message(
            "100",
            "s1",
            "name",
            [
                "hello",
                "[消息自带内容补充]\n[poke: 未提供可读内容]",
                "[引用目标]\n[回复消息ID:123]",
            ],
            [],
            "m1",
            reply_id="123",
            rebuffer_on_fail=False,
        )
        self.assertTrue(ok)
        self.assertEqual(mysql.chat_content, "hello")

        poke_only = FakePersistMysql(image_ok=True)
        saver = SAVER.MessageSaver(poke_only, None)
        ok = await saver._persist_message(
            "100",
            "s1",
            "name",
            ["[消息自带内容补充]\n[poke: 未提供可读内容]"],
            [],
            "m2",
            rebuffer_on_fail=False,
        )
        self.assertTrue(ok)
        self.assertIsNone(poke_only.chat_content)

    async def test_pure_reply_message_keeps_chat_row(self):
        mysql = FakePersistMysql(image_ok=True)
        saver = SAVER.MessageSaver(mysql, None)
        ok = await saver._persist_message(
            "100",
            "s1",
            "name",
            ["[引用目标]\n[回复消息ID:123]"],
            [],
            "m1",
            reply_id="123",
            rebuffer_on_fail=False,
        )
        self.assertTrue(ok)
        self.assertEqual(mysql.chat_content, "")
        self.assertEqual(mysql.chat_kwargs[0]["reply_id"], "123")

    async def test_handle_pure_reply_does_not_return_early(self):
        mysql = FakePersistMysql(image_ok=True)

        class _Config:
            async def is_group_enabled(self, group_id):
                return True

        class _MessageObj:
            message_id = "m1"
            raw_message = {}

        class _Event:
            message_obj = _MessageObj()
            unified_msg_origin = "umo"

            def get_group_id(self):
                return "100"

            def get_sender_id(self):
                return "s1"

            def get_sender_name(self):
                return "name"

            def get_messages(self):
                return [SAVER.Comp.Reply(id="123")]

        saver = SAVER.MessageSaver(mysql, _Config())
        saver.set_initialized()
        await saver.handle_group_message(_Event())
        self.assertEqual(mysql.chat_content, "")
        self.assertEqual(mysql.chat_kwargs[0]["reply_id"], "123")

    async def test_handle_pure_at_does_not_return_early(self):
        mysql = FakePersistMysql(image_ok=True)

        class _Config:
            async def is_group_enabled(self, group_id):
                return True

        class _MessageObj:
            message_id = "m1"
            raw_message = {}

        class _Event:
            message_obj = _MessageObj()
            unified_msg_origin = "umo"

            def get_group_id(self):
                return "100"

            def get_sender_id(self):
                return "s1"

            def get_sender_name(self):
                return "name"

            def get_messages(self):
                return [SAVER.Comp.At(qq="123")]

        saver = SAVER.MessageSaver(mysql, _Config())
        saver.set_initialized()
        await saver.handle_group_message(_Event())
        self.assertEqual(mysql.chat_content, "")
        self.assertEqual(mysql.chat_kwargs[0]["at_list"], "123")

    async def test_image_plus_reply_keeps_chat_row_and_reply_id(self):
        mysql = FakePersistMysql(image_ok=True)
        saver = SAVER.MessageSaver(mysql, None)
        ok = await saver._persist_message(
            "100",
            "s1",
            "name",
            [
                "[引用目标]\n[回复消息ID:123]",
                "[消息自带内容补充]\n[图片]\n资源链接：https://example.com/a.png",
            ],
            ["https://example.com/a.png"],
            "m1",
            reply_id="123",
            rebuffer_on_fail=False,
        )
        self.assertTrue(ok)
        self.assertEqual(mysql.chat_content, "")
        self.assertEqual(mysql.chat_kwargs[0]["reply_id"], "123")
        self.assertEqual(mysql.images, ["https://example.com/a.png"])

    async def test_empty_reply_text_failure_rebuffers_reply_id(self):
        mysql = FakePersistMysql(image_ok=True, chat_ok=False)
        saver = SAVER.MessageSaver(mysql, None)
        ok = await saver._persist_message(
            "100",
            "s1",
            "name",
            ["[引用目标]\n[回复消息ID:123]"],
            [],
            "m1",
            reply_id="123",
            rebuffer_on_fail=True,
        )
        self.assertFalse(ok)
        self.assertEqual(len(saver._pending_records), 1)
        self.assertEqual(saver._pending_records[0]["reply_id"], "123")


class SanitizeApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_dry_run_response_includes_predicted_counts(self):
        class DummyStorage(STORAGE.StorageMixin):
            def __init__(self):
                self.mysql_mgr = self
                self.kwargs = None

            async def sanitize_supplement_blocks(self, **kwargs):
                self.kwargs = kwargs
                return {
                    "success": True,
                    "scanned": 7,
                    "matched": 4,
                    "updated": 0,
                    "deleted": 0,
                    "empty": 1,
                    "predicted_updated": 3,
                    "predicted_deleted": 1,
                }

        dummy = DummyStorage()
        STORAGE_REQUEST.payload = {
            "time_start": "2026-01-01 00:00:00",
            "dry_run": True,
        }
        response = await dummy.api_sanitize_messages()
        self.assertTrue(response["ok"])
        self.assertTrue(dummy.kwargs["dry_run"])
        self.assertEqual(response["data"]["predicted_updated"], 3)
        self.assertEqual(response["data"]["predicted_deleted"], 1)
        self.assertEqual(response["data"]["updated"], 0)
        self.assertEqual(response["data"]["deleted"], 0)

    async def test_non_object_json_body_returns_400(self):
        class DummyStorage(STORAGE.StorageMixin):
            mysql_mgr = None

        STORAGE_REQUEST.payload = [1]
        try:
            response = await DummyStorage().api_sanitize_messages()
        finally:
            STORAGE_REQUEST.payload = {}
        self.assertEqual(response["status_code"], 400)
        self.assertFalse(response["ok"])


if __name__ == "__main__":
    unittest.main()
