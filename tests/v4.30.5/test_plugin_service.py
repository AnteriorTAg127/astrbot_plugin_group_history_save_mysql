"""Regression tests for the AstrBot v4.30.5 cross-plugin history-query service.

Runs with the real host ``astrbot.core.star.plugin_service`` registry and
mocked MySQL/SQLite managers; no MySQL instance is required.
"""

import asyncio
import importlib
import json
import logging
import sys
import unittest
from logging import Handler
from pathlib import Path
from unittest.mock import patch

from astrbot.api.star import ServiceRequirement, requires_services
from astrbot.core.star.plugin_service import (
    PluginServiceRegistry,
    ServiceUnavailableError,
    _ServiceHandle,
)
from astrbot.core.star.service_contract import (
    declared_service_id,
    discover_service_names,
)
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import plugin_scope

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
WORKTREES_DIR = PLUGIN_ROOT.parent
PLUGINS_DIR = WORKTREES_DIR.parent
# Ensure the PEP 420 namespace package for data.plugins includes this worktree
# before the shared plugin checkout, without modifying the shared checkout.
import data.plugins  # noqa: E402

data.plugins.__path__._path.insert(0, str(WORKTREES_DIR))
if str(WORKTREES_DIR) not in sys.path:
    sys.path.insert(0, str(WORKTREES_DIR))

from data.plugins.astrbot_plugin_group_history_save_mysql import (  # noqa: E402
    service_impl,
    service_protocol,
)
from data.plugins.astrbot_plugin_group_history_save_mysql.core import (  # noqa: E402
    public_api as namespaced_public_api,
)

PLUGIN_ID = "anteriortag127/astrbot_plugin_group_history_save_mysql"
public_api = namespaced_public_api
PLUGIN_PACKAGE = "data.plugins.astrbot_plugin_group_history_save_mysql"


class _BlockNewHostAPIs:
    """Meta-path finder blocking all AstrBot v4.30.5+ service symbols."""

    BLOCKED = (
        "service_contract",
        "plugin_service",
        "ServiceUnavailableError",
        "ServiceRequirement",
        "requires_services",
    )

    def find_spec(self, fullname, path=None, target=None):
        """Raise ImportError for host service modules to emulate older AstrBot."""
        leaf = fullname.rsplit(".", 1)[-1]
        if fullname.startswith("astrbot.") and any(
            leaf == name or leaf.endswith("." + name) for name in self.BLOCKED
        ):
            raise ImportError(f"simulated old AstrBot: no {fullname}")
        return None


class _FakeMySQLManager:
    """Minimal MySQL manager stand-in recording query arguments."""

    def __init__(self, fail: bool = False) -> None:
        """Configure whether queries raise a database error."""
        self.fail = fail
        self.query_calls: list[dict] = []
        self.count_calls: list[dict] = []

    async def query_messages(self, **kwargs):
        """Return one enriched-ready record or raise on simulated failure."""
        self.query_calls.append(kwargs)
        if self.fail:
            raise RuntimeError("mysql down")
        return {
            "total": 1,
            "records": [
                {
                    "id": 1,
                    "timestamp": "2026-08-11 10:00:00",
                    "group_id": kwargs.get("group_id") or "123456789",
                    "sender_id": "10001",
                    "sender_name": "Alice",
                    "message_type": "text",
                    "content": "hello",
                    "message_id": "m1",
                    "at_list": "",
                    "reply_id": "m0",
                    "reply_message": None,
                }
            ],
        }

    async def get_messages_by_ids(self, message_ids):
        """Return an empty lookup map for reply enrichment."""
        return {}

    async def count_messages(self, **kwargs):
        """Return canned counts or raise on simulated failure."""
        self.count_calls.append(kwargs)
        if self.fail:
            raise RuntimeError("mysql down")
        return {"group_total": 7, "senders": {"10001": {"in_group": 3, "total": 5}}}


class _FakeLogManager:
    """Query log stand-in storing inserted rows in memory."""

    def __init__(self) -> None:
        """Initialize an empty log list."""
        self.rows: list[dict] = []

    async def insert_query_log(self, **kwargs):
        """Record one query log entry."""
        self.rows.append(kwargs)
        return True


class _LogCapture(Handler):
    """Collect emitted log records for audit assertions."""

    def __init__(self) -> None:
        """Initialize the captured record list."""
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record):
        """Store the formatted message."""
        self.messages.append(record.getMessage())


def _make_metadata() -> StarMetadata:
    """Build host metadata matching the provider's metadata.yaml."""
    return StarMetadata(
        name="astrbot_plugin_group_history_save_mysql",
        author="AnteriorTAg127",
        star_cls=None,
        star_handler_full_names=[],
        root_dir_name=PLUGIN_ROOT.name,
    )


class _Consumer:
    """Component declaring a service requirement for attach() tests."""

    def __init__(self) -> None:
        """Initialize the injected service field and lifecycle flags."""
        self._history = None
        self.ready_count = 0
        self.lost_count = 0

    async def on_services_ready(self) -> None:
        """Count ready notifications."""
        self.ready_count += 1

    async def on_services_lost(self) -> None:
        """Count lost notifications."""
        self.lost_count += 1


@requires_services([ServiceRequirement("_history", PLUGIN_ID, "history-query")])
class _RequiresHistoryConsumer(_Consumer):
    """Decorated consumer class used by the registry."""


class TestPluginService(unittest.TestCase):
    """Contract, registration, delegation, and compatibility checks."""

    def setUp(self) -> None:
        """Save legacy module globals and install mock managers."""
        self._orig_mysql = public_api._mysql_mgr
        self._orig_log = public_api._config_mgr
        self.mysql = _FakeMySQLManager()
        self.log = _FakeLogManager()
        public_api.register_mysql_manager(self.mysql)
        public_api.register_config_manager(self.log)
        self.capture = _LogCapture()
        root_logger = logging.getLogger("astrbot")
        self._orig_level = root_logger.level
        root_logger.setLevel(logging.INFO)
        root_logger.addHandler(self.capture)

    def tearDown(self) -> None:
        """Restore legacy module globals and remove the log handler."""
        public_api.register_mysql_manager(self._orig_mysql)
        public_api.register_config_manager(self._orig_log)
        root_logger = logging.getLogger("astrbot")
        root_logger.removeHandler(self.capture)
        root_logger.setLevel(self._orig_level)

    def test_contract_validation_and_stub_discovery(self) -> None:
        """Contract ID, docstrings, and type stub are host-compliant."""
        self.assertEqual(service_impl._SERVICE_CALLER, "service:history-query")
        self.assertEqual(
            declared_service_id(service_protocol.HistoryQueryService),
            "history-query",
        )
        self.assertIn("history-query", discover_service_names(PLUGIN_ROOT))
        self.assertTrue((PLUGIN_ROOT / "contract/history-query/__init__.pyi").is_file())
        for name in ("query_records", "count_messages"):
            method = getattr(service_protocol.HistoryQueryService, name)
            self.assertTrue(asyncio.iscoroutinefunction(method))
            self.assertTrue(method.__doc__)
        self.assertTrue(service_protocol.HistoryQueryService.__doc__)

    def test_provide_and_require_delegation(self) -> None:
        """Registry publishes the service; calls delegate and log distinctly."""

        async def run() -> None:
            registry = PluginServiceRegistry()
            metadata = _make_metadata()
            impl = service_impl.HistoryQueryServiceImpl()
            with plugin_scope(PLUGIN_ID), registry._lifecycle(metadata):
                registry.provide((service_protocol.HistoryQueryService, impl))

            self.assertEqual(metadata.services, ["history-query"])
            self.assertEqual(metadata.plugin_id, PLUGIN_ID)
            self.assertTrue(registry.probe(PLUGIN_ID, "history-query"))
            self.assertFalse(registry.probe(PLUGIN_ID, "unknown-service"))

            handle = await registry.require(PLUGIN_ID, "history-query", timeout=0)
            self.assertIsInstance(handle, _ServiceHandle)

            # JSON-serializable query result, logged as a service call
            result = await handle.query_records(
                group_id="123456789", keyword="hello", page=0, page_size=999
            )
            json.dumps(result, ensure_ascii=False)
            self.assertEqual(result["total"], 1)
            self.assertEqual(self.mysql.query_calls[-1]["page"], 1)
            self.assertEqual(self.mysql.query_calls[-1]["page_size"], 200)
            self.assertEqual(self.log.rows[-1]["caller"], "service:history-query")
            self.assertEqual(self.log.rows[-1]["method"], "query_records")
            self.assertTrue(self.log.rows[-1]["success"])
            service_logs = [
                m
                for m in self.capture.messages
                if "plugin service call: service=history-query" in m
            ]
            self.assertTrue(service_logs, self.capture.messages)

            count_result = await handle.count_messages(
                group_id="123456789", sender_ids=["10001"]
            )
            json.dumps(count_result, ensure_ascii=False)
            self.assertEqual(count_result["group_total"], 7)
            self.assertEqual(self.log.rows[-1]["caller"], "service:history-query")
            self.assertEqual(self.log.rows[-1]["method"], "count_messages")

            # Invalid time format raises PublicAPIError without writing a log
            before = len(self.log.rows)
            with self.assertRaises(public_api.PublicAPIError):
                await handle.query_records(time_start="bad-time")
            self.assertEqual(len(self.log.rows), before)

            # DB failure returns _error and logs a failed service call
            self.mysql.fail = True
            failed = await handle.query_records(group_id="123456789")
            self.assertIn("_error", failed)
            self.assertFalse(self.log.rows[-1]["success"])
            self.assertEqual(self.log.rows[-1]["caller"], "service:history-query")

            # Legacy public_api import still works and logs its own caller
            self.mysql.fail = False
            legacy_result = await public_api.query_records(caller="legacy_plugin")
            self.assertEqual(legacy_result["total"], 1)
            self.assertEqual(self.log.rows[-1]["caller"], "legacy_plugin")

            # Provider removal revokes handles without terminating legacy API
            registry._remove(metadata)
            with self.assertRaises(ServiceUnavailableError):
                await handle.query_records(group_id="123456789")
            self.assertFalse(registry.probe(PLUGIN_ID, "history-query"))
            legacy_after = await public_api.count_messages(group_id="123456789")
            self.assertEqual(legacy_after["group_total"], 7)

        asyncio.run(run())

    def test_attach_requires_services(self) -> None:
        """Attached components receive and lose the service handle."""

        async def run() -> None:
            registry = PluginServiceRegistry()
            metadata = _make_metadata()
            consumer = _RequiresHistoryConsumer()
            with plugin_scope(PLUGIN_ID), registry._lifecycle(metadata):
                registry.provide(
                    (
                        service_protocol.HistoryQueryService,
                        service_impl.HistoryQueryServiceImpl(),
                    )
                )
                registry.attach(consumer)
            await asyncio.sleep(0)
            self.assertIsInstance(consumer._history, _ServiceHandle)
            self.assertEqual(consumer.ready_count, 1)
            result = await consumer._history.query_records(group_id="123456789")
            self.assertEqual(result["total"], 1)
            registry._remove(metadata)
            await asyncio.sleep(0)
            self.assertFalse(hasattr(consumer, "_history"))
            self.assertEqual(consumer.lost_count, 1)

        asyncio.run(run())

    def test_initialize_provides_service_without_io(self) -> None:
        """Star.initialize() publishes the service via the host lifecycle."""
        from data.plugins.astrbot_plugin_group_history_save_mysql import main

        async def run() -> None:
            registry = PluginServiceRegistry()
            metadata = _make_metadata()
            context = type("FakeContext", (), {"service": registry})()
            plugin = object.__new__(main.GroupHistoryPlugin)
            plugin.context = context
            plugin.config = {}

            class _FakeBootstrap:
                def __init__(self) -> None:
                    self._init_task = None

                async def initialize(self) -> None:
                    return None

            plugin.bootstrap = _FakeBootstrap()
            with plugin_scope(PLUGIN_ID), registry._lifecycle(metadata):
                await main.GroupHistoryPlugin.initialize(plugin)
            self.assertTrue(registry.probe(PLUGIN_ID, "history-query"))
            handle = await registry.require(PLUGIN_ID, "history-query", timeout=0)
            result = await handle.query_records(group_id="123456789")
            self.assertEqual(result["total"], 1)
            self.assertEqual(self.log.rows[-1]["caller"], "service:history-query")

        asyncio.run(run())

    def test_legacy_module_import_path(self) -> None:
        """PEP 420 namespace import continues to expose the legacy functions."""
        self.assertIs(namespaced_public_api.query_records, public_api.query_records)
        self.assertIs(namespaced_public_api.count_messages, public_api.count_messages)
        self.assertIs(namespaced_public_api.PublicAPIError, public_api.PublicAPIError)
        self.assertIs(
            namespaced_public_api.register_mysql_manager,
            public_api.register_mysql_manager,
        )

    def test_legacy_host_without_service_api(self) -> None:
        """AstrBot < 4.30.5 loads main.py, initializes, and runs legacy queries."""
        from data.plugins.astrbot_plugin_group_history_save_mysql import main

        protocol_name = f"{PLUGIN_PACKAGE}.service_protocol"
        impl_name = f"{PLUGIN_PACKAGE}.service_impl"
        blocker = _BlockNewHostAPIs()

        async def run() -> None:
            snapshot = dict(sys.modules)
            try:
                # Import from scratch with the host service API unavailable.
                for name in list(sys.modules):
                    if name == PLUGIN_PACKAGE or name.startswith(PLUGIN_PACKAGE + "."):
                        del sys.modules[name]

                with patch.object(sys, "meta_path", [blocker, *sys.meta_path]):
                    protocol = importlib.import_module(protocol_name)
                    self.assertNotIn(
                        "_SERVICE_ID_ATTR", vars(protocol.HistoryQueryService)
                    )
                    self.assertEqual(protocol.SERVICE_ID, "history-query")
                    self.assertTrue(
                        asyncio.iscoroutinefunction(
                            protocol.HistoryQueryService.query_records
                        )
                    )
                    self.assertTrue(
                        asyncio.iscoroutinefunction(
                            protocol.HistoryQueryService.count_messages
                        )
                    )
                    legacy_main = importlib.import_module(f"{PLUGIN_PACKAGE}.main")
                    self.assertIsNot(legacy_main, main)
                    context = type("LegacyContext", (), {})()
                    plugin = object.__new__(legacy_main.GroupHistoryPlugin)
                    plugin.context = context
                    plugin.config = {}

                    class _FakeBootstrap:
                        def __init__(self) -> None:
                            self._init_task = None

                        async def initialize(self) -> None:
                            return None

                    plugin.bootstrap = _FakeBootstrap()
                    await legacy_main.GroupHistoryPlugin.initialize(plugin)
                    self.assertFalse(hasattr(plugin, "_history_query_service"))

                    # Legacy PEP 420 import and query path still work on the old host.
                    legacy_public_api = importlib.import_module(
                        f"{PLUGIN_PACKAGE}.core.public_api"
                    )
                    legacy_public_api.register_mysql_manager(self.mysql)
                    legacy_public_api.register_config_manager(self.log)
                    result = await legacy_public_api.query_records(
                        caller="legacy_host_plugin", group_id="123456789"
                    )
                    self.assertEqual(result["total"], 1)
                    self.assertEqual(self.log.rows[-1]["caller"], "legacy_host_plugin")
                    service_logs = [
                        m
                        for m in self.capture.messages
                        if "plugin service call: service=history-query" in m
                    ]
                    self.assertFalse(service_logs, service_logs)
                    self.assertNotIn(impl_name, sys.modules)
                    legacy_public_api.register_mysql_manager(None)
                    legacy_public_api.register_config_manager(None)
            finally:
                sys.modules.clear()
                sys.modules.update(snapshot)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
