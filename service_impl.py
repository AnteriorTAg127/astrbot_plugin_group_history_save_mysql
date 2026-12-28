"""Implementation of the v4.30.4+ ``history-query`` plugin service.

Delegates to ``core.public_api`` so the standard service and the legacy
module-import API share one validation, query, and audit-log path.
"""

from typing import Any

from .core.public_api import count_messages as _count_messages
from .core.public_api import query_records as _query_records
from .service_protocol import HistoryQueryService

_SERVICE_CALLER = "service:history-query"


class HistoryQueryServiceImpl(HistoryQueryService):
    """Publish ``core.public_api`` query helpers as an async plugin service."""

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
        """Delegate to ``core.public_api.query_records`` with a service caller tag."""
        return await _query_records(
            caller=_SERVICE_CALLER,
            group_id=group_id,
            sender_id=sender_id,
            time_start=time_start,
            time_end=time_end,
            keyword=keyword,
            page=page,
            page_size=page_size,
        )

    async def count_messages(
        self,
        group_id: str | None = None,
        sender_ids: str | list[str] | None = None,
        time_start: str | None = None,
        time_end: str | None = None,
    ) -> dict[str, Any]:
        """Delegate to ``core.public_api.count_messages`` with a service caller tag."""
        return await _count_messages(
            caller=_SERVICE_CALLER,
            group_id=group_id,
            sender_ids=sender_ids,
            time_start=time_start,
            time_end=time_end,
        )


__all__ = ["HistoryQueryServiceImpl"]
