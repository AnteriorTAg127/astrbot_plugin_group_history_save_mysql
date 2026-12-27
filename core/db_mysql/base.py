"""MySQL 数据库操作层（基础部分）。

负责连接池（DynamicPool）组装、统一 SQL 执行入口、建表与索引创建、
表结构迁移与必需列校验等核心初始化；连接池行为常量定义于 pool.py，
本文件从其导入（供全库经 core/db_mysql/__init__.py 再导出使用）。
（v0.6.0 起，由根目录 db_mysql.py 拆分为 core/db_mysql/ 包。）
"""

import asyncio
import time

import aiomysql

from astrbot.api import logger

from .errors import is_duplicate_key_error
from .pool import (
    CREATE_RETRY_BACKOFF_SECONDS,
    RESET_PENDING_WAIT_SECONDS,
    DynamicPool,
)

# 公开导出面：DynamicPool 与两个连接池行为常量为从 pool.py 的再导出
# （core/db_mysql/__init__.py 经 `from .base import ...` 取用，保持既有导入路径不变）
__all__ = [
    "MySQLManagerBase",
    "DynamicPool",
    "QUERY_TIMEOUT_SECONDS",
    "DDL_TIMEOUT_SECONDS",
    "CREATE_RETRY_BACKOFF_SECONDS",
    "RESET_PENDING_WAIT_SECONDS",
]

# 单条 SQL 执行超时兜底（秒）：aiomysql 无可靠的客户端读写超时，
# 业务查询统一经 asyncio.wait_for 兜底；超时后连接视为协议状态不可信，
# 由归还路径销毁（连接上可能残留未读完的响应字节）
QUERY_TIMEOUT_SECONDS = 30.0

# 建表/迁移/清空等维护性 DDL 的执行超时（秒）：大表 ADD INDEX / DELETE
# 可能耗时数分钟，不能用业务查询超时兜住，否则 DDL 被中途砍断后反复重试
# 始终无法完成（与外层初始化超时的放宽相配合）
DDL_TIMEOUT_SECONDS = 300.0

# InnoDB 单索引键长上限；utf8mb4 每字符最多 4 字节。
# image_records 唯一索引键为 (group_id VARCHAR(32), image_url 前缀)：
# 32*4 + 700*4 = 2928 字节 < 3072，留足余量兼容旧表/不同行格式。
INNODB_MAX_KEY_BYTES = 3072
UTF8MB4_MAX_BYTES_PER_CHAR = 4
IMAGE_URL_UNIQUE_PREFIX = 700


class MySQLManagerBase:
    """MySQL 数据库管理器（基础部分），使用动态连接池管理所有数据库操作。

    连接池组装、统一执行入口、建表/迁移/必需列校验与 ping/close 等核心
    逻辑集中于此；子功能（聊天记录/图片/统计/维护）由各 Mixin 提供，
    最终经 core/db_mysql/__init__.py 多继承组装为 MySQLManager。
    """

    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        database: str,
        pool_min_size: int = 1,
        pool_max_size: int = 10,
        pool_idle_timeout: int = 120,
        pool_timeout: int = 30,
        pool_ping_cooldown: int = 5,
    ):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.database = database
        self.pool = DynamicPool(
            host=host,
            port=port,
            user=user,
            password=password,
            db=database,
            min_size=pool_min_size,
            max_size=pool_max_size,
            idle_timeout=pool_idle_timeout,
            acquire_timeout=pool_timeout,
            ping_cooldown=pool_ping_cooldown,
        )
        # 查询类操作错误日志节流状态：key -> (上次输出时间, 窗口内累计次数)
        self._op_err_state: dict[str, tuple[float, int]] = {}

    def _log_op_error(self, key: str, action: str, exc: Exception):
        """查询类操作的错误日志节流（60s 窗口，按 key 独立累计）。

        数据库不可用/连接池关闭后，Web 后台轮询会高频触发这些操作失败，
        逐条记录会刷屏。首次失败立即输出 ERROR，窗口内的后续次数累计后
        在下一条日志中一并汇报。写入类操作（insert/clean/purge）低频且
        每次失败都意味着真实数据丢失，不走此节流。
        """
        now = time.monotonic()
        last, count = self._op_err_state.get(key, (0.0, 0))
        count += 1
        if now - last < 60:
            self._op_err_state[key] = (last, count)
            return
        self._op_err_state[key] = (now, 0)
        logger.error(f"[HistorySave] {action}失败（近期累计 {count} 次）: {exc}")

    async def initialize(self) -> bool:
        """初始化连接池、创建表结构并迁移旧表结构。

        连接池已尝试预创建 1 个连接；若预创建失败，再用 2 秒短超时探测一次。
        探测失败立即返回 False，避免长时间阻塞。

        Returns:
            bool: 初始化是否成功
        """
        try:
            await self.pool.initialize()
            # 预创建成功则跳过探测；否则 2 秒短超时探测
            if self.pool.free_size == 0 and not await self._probe_connection(timeout=2):
                logger.warning("[HistorySave] MySQL 连接探测失败，数据库当前不可用")
                return False
            await self._create_tables()
            await self._migrate_schema()
            # F7/K2：迁移后校验 INSERT/SELECT 硬依赖的必需列确实存在；
            # 缺失（如 ALTER 权限不足）时显式返回 False，走既有重试/放弃流程
            if not await self._verify_required_columns():
                return False
            logger.info("[HistorySave] MySQL 动态连接池初始化成功")
            return True
        except Exception as e:
            logger.error(f"[HistorySave] MySQL 初始化失败: {e}")
            return False

    async def _probe_connection(self, timeout: int = 3) -> bool:
        """尝试在指定超时内创建一个临时连接，验证 MySQL 是否可达。

        这个临时连接不在池子的 _free/_used 中，用完即销毁。
        通过 _record_destroyed 更新计数器，保证 created - recycled = pool size。

        Args:
            timeout: 最大等待秒数

        Returns:
            bool: 是否连接成功
        """
        try:
            conn = await asyncio.wait_for(
                self.pool._create_connection(), timeout=timeout
            )
            try:
                await conn.ping(reconnect=False)
                return True
            finally:
                self.pool._record_destroyed(conn)
        except TimeoutError:
            logger.warning(f"[HistorySave] MySQL 连接探测超时 ({timeout}s)")
            return False
        except Exception as e:
            logger.warning(f"[HistorySave] MySQL 连接探测失败: {e}")
            return False

    async def _execute(
        self,
        cur,
        sql: str,
        params: tuple | list | None = None,
        timeout: float | None = None,
    ):
        """统一 SQL 执行入口：execute 外包 asyncio.wait_for 超时兜底（F9）。

        aiomysql 无可靠的客户端读写超时（各版本行为不一），查询长时间挂起
        会占死连接、拖垮连接池，故统一以 wait_for 兜底：
        - 超时抛 TimeoutError，经借用体上抛穿过 acquire——acquire 将
          CancelledError/TimeoutError 判定为「连接协议状态不可信」，归还时
          销毁该连接而非放回池（连接上可能残留未读完的响应字节）；
        - 普通 SQL 错误（语法/约束等）说明该语句协议交互已完整结束，
          连接归还与复用不受影响；
        - 默认（缓冲）游标下 fetch 只是读取 execute 已取回的结果，
          网络等待集中在 execute，兜底只需包这一层。

        Args:
            cur: 数据库游标
            sql: SQL 语句
            params: SQL 参数
            timeout: 超时秒数，缺省 QUERY_TIMEOUT_SECONDS；
                建表/迁移/清空等长耗时 DDL 应显式传 DDL_TIMEOUT_SECONDS
        """
        return await asyncio.wait_for(
            cur.execute(sql, params),
            timeout=QUERY_TIMEOUT_SECONDS if timeout is None else timeout,
        )

    async def _create_tables(self):
        """创建聊天记录表、图片记录表和查询日志表（含索引）。"""
        async with self.pool.acquire() as conn:
            async with conn.cursor() as cur:
                # 聊天记录表
                await self._execute(
                    cur,
                    """
                    CREATE TABLE IF NOT EXISTS chat_history (
                        id BIGINT AUTO_INCREMENT PRIMARY KEY,
                        timestamp DATETIME NOT NULL,
                        group_id VARCHAR(32) NOT NULL,
                        sender_id VARCHAR(32) NOT NULL,
                        sender_name VARCHAR(128) DEFAULT '',
                        message_type VARCHAR(16) DEFAULT 'text',
                        content TEXT,
                        message_id VARCHAR(64) NULL DEFAULT NULL,
                        at_list VARCHAR(512) DEFAULT '',
                        reply_id VARCHAR(64) DEFAULT '',
                        INDEX idx_group_time (group_id, timestamp),
                        INDEX idx_sender_time (sender_id, timestamp),
                        INDEX idx_group_sender_time (group_id, sender_id, timestamp),
                        UNIQUE INDEX uq_group_message_id (group_id, message_id),
                        INDEX idx_message_id (message_id),
                        INDEX idx_timestamp (timestamp)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """,
                    timeout=DDL_TIMEOUT_SECONDS,
                )
                # 图片记录表
                await self._execute(
                    cur,
                    """
                    CREATE TABLE IF NOT EXISTS image_records (
                        id BIGINT AUTO_INCREMENT PRIMARY KEY,
                        timestamp DATETIME NOT NULL,
                        group_id VARCHAR(32) NOT NULL,
                        sender_id VARCHAR(32) NOT NULL,
                        sender_name VARCHAR(128) NOT NULL DEFAULT '',
                        image_url VARCHAR(1024) NOT NULL,
                        INDEX idx_img_time (timestamp),
                        INDEX idx_img_group (group_id),
                         UNIQUE INDEX uq_group_image_url (group_id, image_url(700))
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """,
                    timeout=DDL_TIMEOUT_SECONDS,
                )
                # 查询日志表（v0.7.0 曾建于 MySQL，随后迁移至内置 SQLite
                # config.db——查询日志属插件自身审计数据，与聊天记录存储
                # 解耦，MySQL 不可用时审计仍可用；此表不再创建，旧库残留
                # 的 query_log 表无害，可手动 DROP）

    async def _migrate_schema(self):
        """将旧表结构迁移到当前版本。

        检测并迁移内容：
        - v0.2：chat_history / image_records 的 group_id、sender_id 列若不是字符串类型
          （varchar/char/text），MODIFY 为 VARCHAR(32) NOT NULL
          （MySQL 会自动把已有数字值转为字符串，不丢数据，列上索引自动重建）
        - v0.2：image_records 缺少 sender_name 列时自动 ADD COLUMN
        - v0.4.0：chat_history 缺少 at_list / reply_id 列时自动 ADD COLUMN
          （人物分析所需 @ 对象 / 回复目标标记；MySQL 无 ADD COLUMN IF NOT EXISTS
          语法，先查 INFORMATION_SCHEMA.COLUMNS 判定缺列再 ALTER，重复执行幂等）
        - v0.4.1/v0.5.2：chat_history 必需索引幂等补建（idx_group_time /
          idx_sender_time / idx_group_sender_time / idx_message_id / idx_timestamp；
          旧表由早期版本建出时 CREATE TABLE IF NOT EXISTS 为 no-op，复合索引缺失
          导致按群查询全表扫描，先查 INFORMATION_SCHEMA.STATISTICS 再 ALTER）
        - 去重唯一约束：chat_history.(group_id, message_id) 与
          image_records.(group_id, image_url(700)) 幂等补建；把旧库空 message_id
          归一为 NULL（MySQL 唯一索引允许多个 NULL），再在事务内先清理存量
          重复行、后 ADD UNIQUE INDEX；DDL 失败即整体回滚（数据不丢）并上抛，
          避免先删数据后失败

         列类型/普通索引等可降级步骤失败仅记录日志（warning/error）；
         唯一约束迁移必须成功，否则向上抛异常让 initialize() 走重试/放弃流程。
        """
        try:
            async with self.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    # 需要检测为字符串类型的列: (表名, 列名)
                    varchar_columns = [
                        ("chat_history", "group_id"),
                        ("chat_history", "sender_id"),
                        ("image_records", "group_id"),
                        ("image_records", "sender_id"),
                    ]
                    for table, column in varchar_columns:
                        try:
                            await self._execute(
                                cur,
                                "SELECT DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS"
                                " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
                                (table, column),
                                timeout=DDL_TIMEOUT_SECONDS,
                            )
                            row = await cur.fetchone()
                            if row and str(row[0]).lower() not in (
                                "varchar",
                                "char",
                                "text",
                            ):
                                await self._execute(
                                    cur,
                                    f"ALTER TABLE {table} MODIFY COLUMN {column} VARCHAR(32) NOT NULL",
                                    timeout=DDL_TIMEOUT_SECONDS,
                                )
                                logger.info(
                                    f"[HistorySave] 表结构迁移: {table}.{column} 已改为 VARCHAR(32)"
                                )
                        except Exception as e:
                            logger.error(
                                f"[HistorySave] 表结构迁移 {table}.{column} 失败: {e}"
                            )

                    # 检测 image_records 是否缺少 sender_name 列
                    try:
                        await self._execute(
                            cur,
                            "SELECT DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS"
                            " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
                            ("image_records", "sender_name"),
                            timeout=DDL_TIMEOUT_SECONDS,
                        )
                        row = await cur.fetchone()
                        if not row:
                            await self._execute(
                                cur,
                                "ALTER TABLE image_records ADD COLUMN sender_name VARCHAR(128) NOT NULL DEFAULT ''",
                                timeout=DDL_TIMEOUT_SECONDS,
                            )
                            logger.info(
                                "[HistorySave] 表结构迁移: image_records 已新增 sender_name 列"
                            )
                    except Exception as e:
                        logger.error(
                            f"[HistorySave] 表结构迁移 image_records.sender_name 失败: {e}"
                        )

                    # v0.4.0：chat_history 新增 at_list / reply_id 两列（人物分析
                    # 关系上下文数据源）。ADD COLUMN 无 IF NOT EXISTS 语法，
                    # 先查 INFORMATION_SCHEMA.COLUMNS 判定缺列再 ALTER，幂等可重入。
                    # 存量行该两列为 NULL，下游按 .get 兜底，summary 消费 content 不受影响。
                    new_columns = [
                        ("at_list", "VARCHAR(512) DEFAULT ''"),
                        ("reply_id", "VARCHAR(64) DEFAULT ''"),
                    ]
                    for column, column_def in new_columns:
                        try:
                            await self._execute(
                                cur,
                                "SELECT DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS"
                                " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
                                ("chat_history", column),
                                timeout=DDL_TIMEOUT_SECONDS,
                            )
                            row = await cur.fetchone()
                            if not row:
                                await self._execute(
                                    cur,
                                    f"ALTER TABLE chat_history ADD COLUMN {column} {column_def}",
                                    timeout=DDL_TIMEOUT_SECONDS,
                                )
                                logger.info(
                                    f"[HistorySave] 表结构迁移: chat_history 已新增 {column} 列"
                                )
                        except Exception as e:
                            logger.warning(
                                f"[HistorySave] 表结构迁移 chat_history.{column} 失败: {e}"
                            )

                    # v0.5.2：必需索引统一幂等补建。复合索引只存在于
                    # CREATE TABLE IF NOT EXISTS 的 DDL 中，早期版本已建出的旧表
                    # 该 DDL 为 no-op，索引永久缺失——按群查询（数据分析/查询页
                    # 的 WHERE group_id = … AND timestamp …、全表 GROUP BY）全部
                    # 退化为全表扫描，大表上吃满 CPU。ADD INDEX 无 IF NOT EXISTS
                    # 语法，先查 INFORMATION_SCHEMA.STATISTICS 判定索引存在与否
                    # 再 ALTER，幂等可重入；MySQL 8.0 ADD INDEX 为在线 DDL
                    # （INPLACE），几百万行也不阻塞持续写入。
                    required_indexes = [
                        ("chat_history", "idx_group_time", "group_id, timestamp"),
                        ("chat_history", "idx_sender_time", "sender_id, timestamp"),
                        (
                            "chat_history",
                            "idx_group_sender_time",
                            "group_id, sender_id, timestamp",
                        ),
                        ("chat_history", "idx_message_id", "message_id"),
                        # 时间窗聚合（概览每日趋势/群排行/快照）无群条件时
                        # 走 timestamp 前缀范围扫描，避免全表扫描
                        ("chat_history", "idx_timestamp", "timestamp"),
                    ]
                    for table, index_name, columns in required_indexes:
                        try:
                            await self._execute(
                                cur,
                                "SELECT INDEX_NAME FROM INFORMATION_SCHEMA.STATISTICS"
                                " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND INDEX_NAME = %s"
                                " LIMIT 1",
                                (table, index_name),
                                timeout=DDL_TIMEOUT_SECONDS,
                            )
                            row = await cur.fetchone()
                            if not row:
                                await self._execute(
                                    cur,
                                    f"ALTER TABLE {table} ADD INDEX {index_name} ({columns})",
                                    timeout=DDL_TIMEOUT_SECONDS,
                                )
                                logger.info(
                                    f"[HistorySave] 表结构迁移: {table} 已新增 {index_name} 索引"
                                )
                        except Exception as e:
                            logger.warning(
                                f"[HistorySave] 表结构迁移 {table}.{index_name} 失败: {e}"
                            )

                    # 去重唯一约束幂等补建：旧库只有普通索引，需先清理存量
                    # (group_id, 去重键) 重复行再 ADD UNIQUE INDEX，否则 ALTER
                    # 报 1062 失败；按 id 保留最早一条，避免破坏历史顺序。
                    # 旧库空串 message_id 先归一为 NULL（不同空 id 消息各自保留），
                    # 全部清理与 DDL 放在同一事务中：DDL 失败时 DELETE/UPDATE 一并
                    # 回滚，绝不「先删数据、后报 warning」。
                    # image_url 使用 700 字符前缀索引避免超出 InnoDB 3072B 键长
                    # 上限（32*4 + 700*4 = 2928B）；去重 SQL 使用同一前缀表达式。
                    await self._execute(
                        cur,
                        "ALTER TABLE chat_history MODIFY COLUMN message_id VARCHAR(64) NULL DEFAULT NULL",
                        timeout=DDL_TIMEOUT_SECONDS,
                    )
                    unique_indexes = [
                        ("chat_history", "uq_group_message_id", "group_id, message_id"),
                        (
                            "image_records",
                            "uq_group_image_url",
                            f"group_id, image_url({IMAGE_URL_UNIQUE_PREFIX})",
                        ),
                    ]
                    for table, index_name, columns in unique_indexes:
                        await self._execute(
                            cur,
                            "SELECT INDEX_NAME FROM INFORMATION_SCHEMA.STATISTICS"
                            " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND INDEX_NAME = %s"
                            " LIMIT 1",
                            (table, index_name),
                            timeout=DDL_TIMEOUT_SECONDS,
                        )
                        row = await cur.fetchone()
                        if row:
                            continue
                        dedup_expr = (
                            "message_id"
                            if table == "chat_history"
                            else f"LEFT(image_url, {IMAGE_URL_UNIQUE_PREFIX})"
                        )
                        # MySQL DDL 会隐式提交：事务内完成 UPDATE/DELETE 后执行
                        # ADD UNIQUE INDEX；DDL 失败则 ROLLBACK 数据变更并上抛，
                        # 保证不出现「重复行已被删、索引却没建成」。
                        await self._execute(cur, "START TRANSACTION")
                        try:
                            if table == "chat_history":
                                await self._execute(
                                    cur,
                                    "UPDATE chat_history SET message_id = NULL"
                                    " WHERE message_id = ''",
                                    timeout=DDL_TIMEOUT_SECONDS,
                                )
                            # 仅删除重复行（同 group_id + 非空去重键，id 更大的旧重复行）
                            await self._execute(
                                cur,
                                f"""DELETE d FROM {table} d
                                    JOIN (
                                        SELECT group_id, {dedup_expr} AS dedup_key,
                                               MIN(id) AS keep_id
                                        FROM {table}
                                        WHERE {dedup_expr} IS NOT NULL AND {dedup_expr} <> ''
                                        GROUP BY group_id, dedup_key
                                        HAVING COUNT(*) > 1
                                    ) dup
                                      ON d.group_id = dup.group_id
                                     AND {dedup_expr} = dup.dedup_key
                                      AND d.id > dup.keep_id""",
                                timeout=DDL_TIMEOUT_SECONDS,
                            )
                            removed = cur.rowcount
                            if removed:
                                logger.warning(
                                    f"[HistorySave] 表结构迁移: {table} 清理 {removed} 条"
                                    f"存量重复行（保留每组最早一条）"
                                )
                            await self._execute(
                                cur,
                                f"ALTER TABLE {table} ADD UNIQUE INDEX {index_name} ({columns})",
                                timeout=DDL_TIMEOUT_SECONDS,
                            )
                        except Exception:
                            try:
                                await self._execute(cur, "ROLLBACK")
                            except Exception as rollback_err:
                                logger.error(
                                    f"[HistorySave] 表结构迁移 {table}.{index_name}"
                                    f" 回滚失败: {rollback_err}"
                                )
                            raise
                        logger.info(
                            f"[HistorySave] 表结构迁移: {table} 已新增唯一索引 {index_name}"
                        )
        except (aiomysql.MySQLError, TimeoutError, OSError) as e:
            logger.error(f"[HistorySave] 关键表结构迁移失败: {e}")
            raise
        except Exception as e:
            # 除纯连接池获取失败外，迁移 SQL/DDL 异常一律上抛，
            # 不允许「先删重复行、DDL 失败却只记 warning」。
            if "表结构迁移" in str(e) or is_duplicate_key_error(e):
                logger.error(f"[HistorySave] 关键表结构迁移失败: {e}")
                raise
            logger.error(f"[HistorySave] 表结构迁移失败（无法获取连接）: {e}")
            raise

    async def _verify_required_columns(self) -> bool:
        """校验 chat_history 必需列（at_list / reply_id）确实存在（F7）。

        这两列是 INSERT/SELECT 的硬依赖：迁移 ADD COLUMN 失败（常见原因：
        MySQL 账号无 ALTER 权限）后若照常启动，后续所有读写都会报错。
        缺失时记 ERROR 并返回 False，让 initialize() 走既有的重试/放弃流程。

        探测自身容错：取连接或查询异常同样返回 False（按缺失处理），
        探测 SQL 不会再抛出异常影响初始化链路。

        Returns:
            bool: 必需列全部存在返回 True
        """
        # 与 _migrate_schema 中的列定义保持一致，供授权提示引用
        required_columns = {
            "at_list": "VARCHAR(512) DEFAULT ''",
            "reply_id": "VARCHAR(64) DEFAULT ''",
        }
        try:
            async with self.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    for column, column_def in required_columns.items():
                        await self._execute(
                            cur,
                            "SELECT DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS"
                            " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
                            ("chat_history", column),
                        )
                        row = await cur.fetchone()
                        if not row:
                            logger.error(
                                f"[HistorySave] chat_history 缺少必需列 {column}，"
                                f"消息入库与查询将全部失败。请检查 MySQL 账号是否具备 "
                                f"ALTER TABLE 权限，授权后手动执行: "
                                f"ALTER TABLE chat_history ADD COLUMN {column} {column_def}，"
                                f"然后重启重试"
                            )
                            return False
            return True
        except Exception as e:
            logger.error(
                f"[HistorySave] 校验 chat_history 必需列失败（按缺失处理）: {e}"
            )
            return False

    async def ping(self) -> dict:
        """检测数据库连接状态。

        Returns:
            dict: {"connected": bool, "latency_ms": float, "pool": dict}
        """
        try:
            start = time.time()
            async with self.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await self._execute(cur, "SELECT 1")
            latency = (time.time() - start) * 1000
            return {
                "connected": True,
                "latency_ms": round(latency, 2),
                "pool": self.pool.get_pool_info(),
            }
        except Exception:
            return {
                "connected": False,
                "latency_ms": -1,
                "pool": self.pool.get_pool_info(),
            }

    async def close(self):
        """关闭连接池。"""
        await self.pool.close()
        logger.info("[HistorySave] MySQL 动态连接池已关闭")
