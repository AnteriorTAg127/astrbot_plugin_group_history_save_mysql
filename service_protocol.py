"""AstrBot v4.30.4+ plugin service contract for chat history queries.

Consumer plugin ID: ``anteriortag127/astrbot_plugin_group_history_save_mysql``
Service ID: ``history-query``

The contract exposes only JSON-serializable data, matching the legacy
``core.public_api`` functions. Import ``PublicAPIError`` from here or from
``core.public_api`` to handle controlled errors raised by both interfaces.

``@service_contract`` only exists on AstrBot >= 4.30.4 (as declared by the
official plugin-services guide). Older hosts follow ``metadata.yaml``'s
``astrbot_version: ">=4.16"`` and load this module without it: the Protocol
is defined normally, and on newer hosts the host decorator is applied once
so ``declared_service_id()`` and ``provide()`` behave exactly as documented.
"""

from typing import Any, Protocol

from .core.public_api import PublicAPIError

SERVICE_ID = "history-query"
_SERVICE_ID_ATTR = "__astrbot_service_id__"


class HistoryQueryService(Protocol):
    """Query stored group chat history and message counts from another plugin."""

    async def query_records(
        self,
        group_id: str | None = None,
        sender_id: str | None = None,
        time_start: str | None = None,
        time_end: str | None = None,
        keyword: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        """Query chat history records with optional filters and pagination.

        Args:
            group_id: Group number filter; empty string is treated as omitted.
            sender_id: Sender QQ number filter; empty string is treated as omitted.
            time_start: Inclusive start time in ``YYYY-MM-DD HH:MM:SS`` format.
            time_end: Inclusive end time in ``YYYY-MM-DD HH:MM:SS`` format.
            keyword: Case-insensitive fuzzy match over content and sender name.
            page: 1-based page number; values below 1 are clamped to 1.
            page_size: Records per page; clamped to ``[1, 200]``.

        Returns:
            A JSON-serializable dict ``{"total": int, "records": list[dict]}``.
            On database failure it also contains ``"_error"`` instead of raising.

        Raises:
            PublicAPIError: Equivalent to ``core.public_api.PublicAPIError``;
                raised when MySQL is not initialized or a time parameter has
                an invalid format. Import ``PublicAPIError`` from
                ``core.public_api`` to catch it.
        """
        ...

    async def count_messages(
        self,
        group_id: str | None = None,
        sender_ids: str | list[str] | None = None,
        time_start: str | None = None,
        time_end: str | None = None,
    ) -> dict[str, Any]:
        """Count text messages by group and by one or more senders.

        Args:
            group_id: Limit counts to a single group. At least one of
                ``group_id`` or ``sender_ids`` must be provided.
            sender_ids: One sender as a string or up to 500 senders as a list.
            time_start: Inclusive start time in ``YYYY-MM-DD HH:MM:SS`` format.
            time_end: Inclusive end time in ``YYYY-MM-DD HH:MM:SS`` format.

        Returns:
            A JSON-serializable dict ``{"group_total": int, "senders": dict}``.
            ``senders`` maps sender IDs to ``{"in_group": int, "total": int}``.
            On database failure it also contains ``"_error"`` instead of raising.

        Raises:
            PublicAPIError: Equivalent to ``core.public_api.PublicAPIError``;
                raised when MySQL is not initialized, a time parameter has an
                invalid format, neither filter is provided, or ``sender_ids``
                exceeds 500 entries. Import ``PublicAPIError`` from
                ``core.public_api`` to catch it.
        """
        ...


try:
    from astrbot.api.star import service_contract as _service_contract
except ImportError:
    pass
else:
    # Apply the host's exact validation and set __astrbot_service_id__ on
    # HistoryQueryService; no shadow attribute is defined on older hosts.
    _service_contract(SERVICE_ID)(HistoryQueryService)


__all__ = ["HistoryQueryService", "PublicAPIError", "SERVICE_ID"]
