"""数据维护操作（MaintenanceMixin）。

自根目录 db_mysql.py 拆分：purge_all / _purge_table / _truncate_table /
_reset_auto_increment 逐字迁移。
"""

from astrbot.api import logger

from ..message_cleanup import (
    extract_supplement_image_urls,
    has_generated_blocks,
    image_url_base,
    image_url_match_key,
    strip_supplement_blocks,
)

# DDL 超时常量（DDL_TIMEOUT_SECONDS）定义于 base.py
from .base import DDL_TIMEOUT_SECONDS


class MaintenanceMixin:
    """数据维护 Mixin：清空全部数据（TRUNCATE 优先，DELETE 回退）。"""

    async def _existing_image_urls(
        self,
        cur,
        group_id: str,
        image_urls: list[str],
    ) -> set[str]:
        """Return candidate URLs that already exist in ``image_records``.

        Stored URLs keep credential query parameters that angel_eye removes
        from rendered summaries, so SQL narrows by the URL's scheme/host/path
        prefix and Python compares canonical URL keys.  Quoted images belong
        to another sender/message, and backfilled images are inserted with
        their storage time rather than the original message timestamp.
        """
        items = list(dict.fromkeys(url for url in image_urls if url))
        candidate_keys = {key for url in items if (key := image_url_match_key(url))}
        bases = sorted({base for url in items if (base := image_url_base(url))})
        existing: set[str] = set()
        chunk_size = 500
        for i in range(0, len(bases), chunk_size):
            chunk = bases[i : i + chunk_size]
            placeholders = ", ".join(["%s"] * len(chunk))
            await self._execute(
                cur,
                f"""SELECT DISTINCT image_url FROM image_records
                    WHERE group_id = %s
                      AND SUBSTRING_INDEX(
                          SUBSTRING_INDEX(image_url, '#', 1), '?', 1
                      ) IN ({placeholders})""",
                [group_id, *chunk],
                timeout=DDL_TIMEOUT_SECONDS,
            )
            rows = await cur.fetchall()
            for row in rows:
                if row and row[0] and image_url_match_key(row[0]) in candidate_keys:
                    existing.add(row[0])
        return existing

    async def sanitize_supplement_blocks(
        self,
        time_start: str | None = None,
        time_end: str | None = None,
        group_id: str | None = None,
        dry_run: bool = False,
    ) -> dict:
        """扫描并清理历史消息中的重复图片摘要和生成块。

        按主键顺序分块读取 ``chat_history``，在 Python 侧筛选补充块，避免
        ``content LIKE`` 全表/大范围扫描。只有确认图片链接已存在于同群
        ``image_records`` 时才移除对应 ``[图片]`` 摘要；仅移除与已保存
        ``reply_id`` 匹配的 ``[回复消息ID:...]`` 行，未匹配的引用目标保留；
        已知的未提供可读内容占位块直接移除。JSON/XML 卡片补充块一律移除，
        因为主库只保存原始消息；合并转发、视频、文件等无独立存储的富内容
        保持原样。清理后仍有文本则更新该行；清理后为空
        且存在 ``reply_id`` 时保留空正文记录（避免丢失回复关系），无
        ``reply_id`` 时才删除该行。

        Args:
            time_start: 起始时间（``YYYY-MM-DD HH:MM:SS``），None 不限制。
            time_end: 结束时间（``YYYY-MM-DD HH:MM:SS``），None 不限制。
            group_id: 群号过滤，None 不限制。
            dry_run: 为 True 时只统计不改库，便于预检。

        Returns:
            dict: 包含 ``success``、``scanned``（读取的总行数）、
            ``matched``（确认可清理生成块的行数）、``updated``（成功改写）、
            ``deleted``（清理后为空且无 ``reply_id`` 并成功删除）、``empty``
            （matched 中清理后为空的行数）、``predicted_updated`` /
            ``predicted_deleted``（预检预测值；带 ``reply_id`` 的空正文
            记录计入改写）。异常时 ``success`` 为 False，已完成的改动不会
            回滚（逐行自动提交），计数保留以便审计。
        """
        result = {
            "success": False,
            "scanned": 0,
            "matched": 0,
            "updated": 0,
            "deleted": 0,
            "empty": 0,
            "predicted_updated": 0,
            "predicted_deleted": 0,
        }
        conditions: list[str] = []
        params: list = []
        if group_id:
            conditions.append("group_id = %s")
            params.append(group_id)
        if time_start:
            conditions.append("timestamp >= %s")
            params.append(time_start)
        if time_end:
            conditions.append("timestamp <= %s")
            params.append(time_end)
        conditions.append("id > %s")
        where = " AND ".join(conditions)
        batch_size = 500

        try:
            async with self.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    last_id = 0
                    while True:
                        await self._execute(
                            cur,
                            f"""SELECT id, content, group_id, sender_id, timestamp, reply_id
                                FROM chat_history FORCE INDEX (PRIMARY)
                                WHERE {where}
                                ORDER BY id ASC
                                LIMIT %s""",
                            params + [last_id, batch_size],
                            timeout=DDL_TIMEOUT_SECONDS,
                        )
                        rows = await cur.fetchall()
                        if not rows:
                            break
                        last_id = int(rows[-1][0])
                        result["scanned"] += len(rows)

                        candidates: list[tuple[int, str, str, list[str], str]] = []
                        candidates_by_group: dict[str, set[str]] = {}
                        for (
                            row_id,
                            content,
                            row_group,
                            _sender_id,
                            _timestamp,
                            row_reply_id,
                        ) in rows:
                            if not isinstance(content, str):
                                continue
                            candidate_urls = extract_supplement_image_urls(content)
                            if not candidate_urls and not has_generated_blocks(content):
                                continue
                            candidate_reply_id = str(row_reply_id or "").strip()
                            candidates.append(
                                (
                                    row_id,
                                    content,
                                    row_group,
                                    candidate_urls,
                                    candidate_reply_id,
                                )
                            )
                            if candidate_urls:
                                candidates_by_group.setdefault(row_group, set()).update(
                                    candidate_urls
                                )

                        known_by_group: dict[str, set[str]] = {}
                        for row_group, urls in candidates_by_group.items():
                            known_by_group[row_group] = await self._existing_image_urls(
                                cur, row_group, list(urls)
                            )

                        for (
                            row_id,
                            content,
                            row_group,
                            candidate_urls,
                            row_reply_id,
                        ) in candidates:
                            known_urls = known_by_group.get(row_group, set())
                            cleaned = strip_supplement_blocks(
                                content, known_urls, row_reply_id
                            )
                            if cleaned == content:
                                continue
                            result["matched"] += 1
                            if not cleaned:
                                result["empty"] += 1
                            if cleaned or row_reply_id:
                                result["predicted_updated"] += 1
                            else:
                                result["predicted_deleted"] += 1
                            if dry_run:
                                continue

                            if cleaned or row_reply_id:
                                await self._execute(
                                    cur,
                                    """UPDATE chat_history
                                       SET content = %s
                                       WHERE id = %s AND content = %s""",
                                    (cleaned, row_id, content),
                                    timeout=DDL_TIMEOUT_SECONDS,
                                )
                                if cur.rowcount > 0:
                                    result["updated"] += 1
                            else:
                                await self._execute(
                                    cur,
                                    """DELETE FROM chat_history
                                       WHERE id = %s AND content = %s""",
                                    (row_id, content),
                                    timeout=DDL_TIMEOUT_SECONDS,
                                )
                                if cur.rowcount > 0:
                                    result["deleted"] += 1

                        if len(rows) < batch_size:
                            break
            result["success"] = True
        except Exception as e:
            logger.error(f"[HistorySave] 扫描改写历史消息失败: {e}")

        outcome = "完成" if result["success"] else "部分完成/失败"
        logger.info(
            f"[HistorySave] 历史消息补充块清理{outcome}"
            f"{'（预检）' if dry_run else ''}: "
            f"扫描 {result['scanned']} 条, 匹配 {result['matched']} 条, "
            f"改写 {result['updated']} 条, 删除 {result['deleted']} 条"
        )
        return result

    async def purge_all(self) -> dict:
        """清空所有聊天记录和图片记录（不可恢复），并复位自增 ID。

        优先使用 TRUNCATE TABLE（DDL，自动复位自增 ID，性能远优于 DELETE）。
        若 MySQL 用户无 DROP 权限（TRUNCATE 需要），回退到 DELETE + ALTER 方式。

        Returns:
            dict: {"success": bool, "deleted_messages": int, "deleted_images": int, "truncated": bool}
        """
        result: dict = {
            "success": False,
            "deleted_messages": 0,
            "deleted_images": 0,
            "truncated": False,
        }
        try:
            async with self.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    # 两表独立清空：一张表失败不影响另一张，
                    # 成功状态由各自的返回值汇总
                    messages_ok = await self._purge_table(
                        cur, "chat_history", result, "deleted_messages"
                    )
                    images_ok = await self._purge_table(
                        cur, "image_records", result, "deleted_images"
                    )
            result["success"] = messages_ok and images_ok
        except Exception as e:
            logger.error(f"[HistorySave] 清空所有数据失败: {e}")
        # 所有路径都输出审计日志（含部分失败情形）；
        # TRUNCATE 无 rowcount，计数取自操作前的 SELECT COUNT(*)
        if result["success"]:
            logger.warning(
                f"[HistorySave] 已清空所有数据"
                f"{' (TRUNCATE)' if result['truncated'] else ' (DELETE)'}: "
                f"聊天记录 {result['deleted_messages']} 条, "
                f"图片记录 {result['deleted_images']} 条"
            )
        else:
            logger.error(
                f"[HistorySave] 清空所有数据未完全成功: "
                f"聊天记录 {result['deleted_messages']} 条, "
                f"图片记录 {result['deleted_images']} 条"
            )
        return result

    async def _purge_table(self, cur, table: str, result: dict, count_key: str) -> bool:
        """清空单张表并把删除条数写入 result。

        TRUNCATE 是 DDL，没有 rowcount，因此操作前先 SELECT COUNT(*)
        取得条数用于审计日志。表名来自本类硬编码，无注入风险。

        Args:
            cur: 数据库游标
            table: 表名
            result: 用于写入删除条数的结果字典
            count_key: result 中删除条数的键名

        Returns:
            bool: 该表是否清空成功
        """
        try:
            # 大表 COUNT(*) 为全表扫描，可能耗时较长，用 DDL 超时档兜底
            await self._execute(
                cur,
                f"SELECT COUNT(*) FROM {table}",
                timeout=DDL_TIMEOUT_SECONDS,
            )
            row = await cur.fetchone()
            pre_count = int(row[0]) if row else 0
        except Exception as e:
            logger.error(f"[HistorySave] 预统计 {table} 行数失败: {e}")
            return False

        if await self._truncate_table(cur, table):
            result["truncated"] = True
            result[count_key] = pre_count
            return True

        try:
            await self._execute(
                cur,
                f"DELETE FROM {table}",
                timeout=DDL_TIMEOUT_SECONDS,
            )
            deleted = cur.rowcount
            # rowcount 异常（如 -1）时回退到预统计值，保证审计计数合理
            result[count_key] = deleted if deleted >= 0 else pre_count
            await self._reset_auto_increment(cur, table)
            return True
        except Exception as e:
            logger.error(f"[HistorySave] DELETE FROM {table} 失败: {e}")
            return False

    async def _truncate_table(self, cur, table: str) -> bool:
        """尝试用 TRUNCATE TABLE 清空表。

        TRUNCATE 是 DDL，自动复位自增 ID，性能远优于 DELETE。
        需要 DROP 权限，权限不足或其他异常时返回 False 供调用方回退到 DELETE。

        Args:
            cur: 数据库游标
            table: 表名（本类硬编码，无注入风险）

        Returns:
            bool: True 表示 TRUNCATE 成功，False 表示需回退到 DELETE
        """
        try:
            await self._execute(
                cur,
                f"TRUNCATE TABLE {table}",
                timeout=DDL_TIMEOUT_SECONDS,
            )
            return True
        except Exception as e:
            logger.warning(
                f"[HistorySave] TRUNCATE {table} 失败（可能无 DROP 权限），"
                f"回退到 DELETE: {e}"
            )
            return False

    async def _reset_auto_increment(self, cur, table: str) -> None:
        """表清空后将自增 ID 复位到 1。

        DELETE 不会复位 InnoDB 自增计数，需显式 ALTER。表名来自本类硬编码，无注入风险。
        权限不足等异常仅记 warning，不向上抛（清空已成功，只是 ID 未复位）。
        """
        try:
            await self._execute(
                cur,
                f"ALTER TABLE {table} AUTO_INCREMENT = 1",
                timeout=DDL_TIMEOUT_SECONDS,
            )
        except Exception as e:
            logger.warning(
                f"[HistorySave] 复位 {table} 自增 ID 失败（不影响清空）: {e}"
            )
