# Changelog

## [Unreleased]

### Breaking Migration Notes

- **MySQL 唯一索引与迁移行为变更**：`image_records.image_url` 由 `VARCHAR(1024)` 收窄为
  `VARCHAR(700)`，使 `UNIQUE INDEX uq_group_image_url (group_id, image_url)` 的 utf8mb4
  键长为 2928B（< InnoDB 3072B 上限）且按完整 URL 精确判重；超过 700 字符的图片链接
  将跳过入库并告警。`chat_history.message_id` 改为 `VARCHAR(64) NULL DEFAULT NULL`，
  空 `message_id` 存 `NULL`，避免同群多条空 id 消息被唯一索引静默丢弃。旧库缺少唯一
  索引时通过影子表预建去重并在单条 `RENAME TABLE` 中原子切换，迁移失败只清理影子表、
  不删除原表数据并向上报错；切换后同群重复 URL 仅保留最早一条，按 `message_id` 去重
  时空串会归一为 `NULL`。插件 metadata 版本不变，重启后自动执行该迁移

### Added

- **历史消息补充块清理（Web 后台）**：设置页新增“预览影响范围 / 执行清理”，可手动
  扫描 `chat_history` 中由 angel_eye 等插件注入的 `[图片]` 摘要、JSON/XML 卡片
  头及紧邻的已确认元数据字段（`标题：`、`文字：`、`链接：` 等）、重复的 `[引用目标]`/`[回复消息ID:...]` 块和已知类型的“未提供可读内容”
  占位块；支持限定
  起止时间，图片摘要仅在 URL 已确认存在于同群 `image_records` 时移除；引用目标仅
  删除与已保存 `reply_id` 匹配的 ID 行，未匹配的行和块保留。清理后为空但带
  `reply_id` 的记录保留空正文，避免丢失回复关系；仅无 `reply_id` 的空记录删除
- **历史清理预检**：执行前必须先运行 dry-run 预览，展示扫描、可改写、可删除数量；
  时间范围变化后预检失效，需重新预览
- **非图片富内容保留**：主库只保存原始消息，JSON/XML 卡片头和已确认元数据字段会被移除，卡片后的无标签行保留（可能是 Markdown/用户正文，无法与多行卡片值可靠区分）；合并转发、
  视频、文件、语音转写、引用正文等没有独立存储路径的辅助块不会被删除；引用目标仅
  删除匹配 `reply_id` 的 ID 行，未知类型的占位样文本保留
- **历史清理分块扫描**：按主键区间顺序读取并在 Python 侧判断，不再使用无法走索引的
  `content LIKE`；扫描与改写统一使用维护超时，失败时返回已完成的部分统计

### Fixed

- **实时保存不再写入重复图片摘要、已匹配的引用目标和不可读占位块**：仅当消息中的独立
  `Comp.Plain` 组件以补充块/引用目标/卡片标记开头时，移除 `image_records` 已可重建的
  `[图片]` 摘要、与已保存 `reply_id` 匹配的 `[回复消息ID:...]` 行、已知类型的
  `[poke: 未提供可读内容]` 等占位块和 JSON/XML 卡片头及已确认元数据字段；未匹配的引用目标、用户
  普通文本和非卡片补充块保持原样。纯回复或图片+回复消息即使清理后正文为空，仍保留
  `chat_history` 记录与 `reply_id`
- **保存先于 angel_eye 改写**：群消息监听优先级提高到 `sys.maxsize + 2`，先保存
  OneBot 原始组件，再让 angel_eye 改写事件；主库不再记录卡片等插件生成的补充内容
- **卡片截断标记清理与无标签行保护**：`[内容较长，余下部分未展开]` 等截断标记会被移除；
  卡片后的首个无标签行即结束卡片清理，即使其后又出现 `标题：` 等标签也保留，避免把
  Markdown/用户正文或无法与多行卡片值区分的文本删除
- **OneBot 原始回填路径不再清洗文本**：原始历史消息不会包含 angel_eye 注入块，移除
  该路径的清洗调用，避免误删用户正常文本
- **补库路径保留回复关系**：纯回复消息不再被解析跳过；图片+回复消息也会写入带
  `reply_id` 的 `chat_history` 记录，即使正文为空
- **nodes 占位块纳入清理**：已知不可读占位类型补充 `nodes`，与 angel_eye 的兜底
  渲染格式保持一致
- **占位类型名称与真实组件对齐**：`ButtonInteraction`、`ActionRow`、
  `InteractiveView`、`UIInteraction` 等 AstrBot `ComponentType` 经 angel_eye
  小写化后的名称（`buttoninteraction` 等）现在会被正确识别并清理
- **保留块内部内容不再被清理**：`[语音转写（已成功识别）]` 与 `[引用消息正文]`
  整块原样保留，其中的 `[引用目标]`/`[回复消息ID:...]` 行不会被误删
- **纯 @ 消息保留关系数据**：实时保存与补库路径不再因无文本/图片/回复而丢弃
  纯 @ 消息，`at_list` 会随空正文记录落库；解析失败诊断也计入回复与 @ 目标

## [0.8.1] - 2026-08-20

main.py 职责下沉重构（版本号保持不变 0.8.0，注册性内容零改动）：

### Added

- **AstrBot v4.30.4+ 标准插件间服务 `history-query`**：通过 `ctx.service.provide()`
  发布查询服务（契约 `service_protocol.py`、实现 `service_impl.py`、存根
  `contract/history-query/__init__.pyi`）；提供方可在 `typings/history_query/__init__.pyi`
  放置消费方类型存根，按需调用 `ctx.service.require()` / `attach()`。
  旧版宿主（< 4.30.4）自动跳过服务发布，继续支持 `core.public_api` 模块导入方式
  - 幂等写入依赖 `astrbot_plugin_group_history_save_mysql` PR #5 先合入；合并顺序建议先 #5 后 #6 rebase

### Changed

- **实例装配 / 生命周期迁至 `core/bootstrap.py`**：服务构建（MySQL 管理器、配置管理器、
  清理器、总结/人物/统计三服务、Web API、消息保存器、补库器）、后台 MySQL 初始化
  重试循环（原 `_background_mysql_init`）与 `terminate` 函数体整体迁往新模块
  `PluginBootstrap`；`main.py` 的 `__init__`/`initialize`/`terminate` 变薄壳委托，
  `terminate` 仍直接定义于类体（满足加载器 `star_cls_type.__dict__` 查找约束）
- **指令体迁至 `core/commands.py`**：`history_start/stop/status/clean` 与 `force_backfill`
  五个 handler 的函数体迁往 `GroupCommands`，`main.py` 保留 `@filter.command` 装饰与签名，
  handler 统一 `yield event.plain_result(await self.commands.xxx(...))`
- **`_resolve_group_id` 迁至 `core/parsing.py`**：更名 `resolve_group_id`，`GroupCommands`
  与需解析群号的指令复用

> 说明：所有注册性内容（`@register` 类装饰、`@filter.*` 指令/事件装饰与签名、加载器读取的
> `main.py` 路径）保持原样，插件版本号不随本次纯结构重构变动。

## [0.8.0] - 2026-08-19

重载自动补库窗口规则重做版：修复「拉到了数据却只补回 1 条」——补库窗口起点不再参考
`last_terminate_time`（插件卸载时刻，快速重载会被写成 ≈now，把窗口压到近零、真实大
缺口补不上），改为**该群最后一条已记录消息时间 − 5 分钟重叠**；并新增 `/补库` 管理员
指令可随时对指定群强制补库。MySQL 零 schema 变更。

### Added

- **`/补库` 强制补库指令（管理员）**：`/补库 [群号] [小时数]`——不填群号默认当前群；
  不填小时数按「最后记录 − 5 分钟」窗口补，填小时数则强制回补最近 N 小时（夹取
  [1,168]）；绕过「每群本重启周期一次」限制，重复消息由 `message_id` 去重兜底
- **`db_mysql.get_last_message_time(group_id)`**：查询该群 `chat_history` 最大
  `timestamp`，补库窗口起点数据源（群无记录返回 None）
- **并发守卫**：`_active_groups` 防止自动触发与 `/补库` 指令对同一群并发重复补库
  （正在跑时第二个触发直接跳过）

### Changed

- **补库窗口起点重做**：`_compute_window_start` 优先级改为「`/补库` 显式 hours →
  `now - hours`；群有记录 → `最后记录时间 - BACKFILL_OVERLAP_MINUTES`（默认 5 分钟，
  兜住时间口径小偏差）；群无记录 → `now - backfill_hours`」。修复快速重载（终止时间被
  写成 ≈now）把窗口压到近零、导致真实断档（如 6~17 点数十小时）只补回触发消息 1 条的缺陷
- **废弃 `last_terminate_time`**：`terminate()` 不再写入该内部键，窗口计算不再读取；
  存量残留值无副作用可手动清除
- **`stop()` 加固**：取消补库任务前先 `await asyncio.sleep(0)` 让尚未被事件循环调度过
  的任务先启动（否则 cancel 会丢弃整条协程，`try/finally` 不执行 → 该群门控不解除、
  缓冲不 flush，数据丢失）
- 版本升至 0.8.0（@register 与 metadata.yaml 同步）

### Fixed

- 重载自动补库在快速重载场景只补回 1 条（窗口被 `last_terminate_time ≈ now` 压没）
- 批内**跨消息共用同一图片 URL** 只写了 1 行，与实时路径（逐消息各写一行）口径不一致、
  也偏离 v0.6.1 F10 说明——改为单消息内去重（`dict.fromkeys`）、跨消息各写一行，
  对齐实时统计口径

### Notes

- 存量数据与配置完全向后兼容；MySQL 零 schema 变更
- 回归保障：v0.6.1 测试套件更新窗口/强制补库用例（C-3/C-4），断言
  `BACKFILL_OVERLAP_MINUTES == 5` 与 0.8.0 版本接线

## [0.7.0] - 2026-08-11

对外能力扩展版：新增**对外查询接口**——其他 AstrBot 插件可经
`data.plugins.astrbot_plugin_group_history_save_mysql.core.public_api` 导入调用
`query_records()` 查询聊天记录（多条件分页 + 回复关联，纯数据返回）；每次对外查询
写入内置 SQLite `query_log` 表（调用方/方法/参数/结果条数/成败/耗时），保留天数
Web 可调，Web 管理后台存储库分区新增「查询日志」tab 审计。无新增用户配置、无新增
指令、无新增 pip 依赖。

### Added

- **对外查询接口**：`core/public_api.py` 提供 `query_records()`（group_id/sender_id/
  时间/关键词多条件分页 + 回复目标消息关联）、`PublicAPIError` 受控异常、调用方标识
  自动栈推断（也可显式传入）；导入无副作用、不暴露内部连接池等对象，参数化查询，
  返回纯数据（timestamp 已字符串化）
- **查询日志**：对外查询每次写入内置 SQLite `query_log` 表（caller/method/params JSON/
  result_count/success/error_msg/cost_ms/created_at），成功与失败都记录；**保留天数 Web 可调**
  （默认 30 天、范围 1–3650），写入时 5% 概率顺带清理过期行；`query_messages` 新增
  `raise_on_error` 参数（默认行为不变，供对外接口精确感知失败）
- **查询日志迁内置 SQLite**：查询日志与 MySQL 聊天记录存储解耦（`config.db` 的
  `query_log`/`query_log_settings` 表，由 `ConfigManager` 管理）——MySQL 不可用时审计
  仍可用；MySQL 侧旧 `query_log` 代码移除，残留表无害可手动 DROP
- **Web「查询日志」tab**：存储库分区新增第 6 个子 tab——默认最近 100 条 + 分页 +
  调用方模糊/方法精确/时间范围筛选，失败记录显示错误原因；仅记录对外接口发起的查询，
  Web 后台自身与内部模块（总结/统计/补库）的查询不写日志

### Added (v0.7.0 增量：消息统计接口)

- **`count_messages()` 消息统计接口**：其他插件可导入调用获取文本消息计数——群总计
  （`group_total`）+ 批量人统计（`senders[].{in_group, total}`，单群内发言数 + 跨群总数），
  实时聚合 `chat_history` 表；支持单人（str）或批量（list ≤500）查询，时间区间过滤
- **批量 + 高并发优化**：批量聚合为单条 `GROUP BY sender_id` SQL（无 N+1 循环查询），
  群总计/群内/跨群三组计数 `asyncio.gather` 并行，COUNT 走复合索引
  （idx_group_time / idx_group_sender_time / idx_sender_time）
- **统计接口约定**：`group_id` 与 `sender_ids` 至少提供其一（避免全表扫描）；不含图片
  统计；每次调用写查询日志（method=`count_messages`）；失败返回 `_error` 键与
  `query_records` 同口径

### Changed

- `query_messages` 新增可选参数 `raise_on_error`（默认 `False`，既有调用方零改动）
- MySQL 新增 `query_log` 表（幂等建表，无需迁移）

### Fixed

- 无（本版为功能新增）

## [0.6.1] - 2026-08-08

v0.6.0 重载自动补库的缺陷修复版：修复补库多轮翻页死代码、插入顺序破坏 id 单调性、
实时/补库并发竞态致重复行、文本拼接口径分叉、快照回填时序、窗口过滤效率等缺陷，并将
补库窗口收窄到停机缺口。MySQL 零 schema 变更，无新增用户配置。

### Fixed

- **补库门控缓冲（关键）**：补库进行期间实时消息先缓冲不落库，补库全部写完后再带去重
  flush（按群批量查已存在 message_id / 图片 URL），两条写路径由并发改串行，消除竞态
  重复行（不引入唯一索引）
- **多轮翻页真实生效（可配置）**：单轮上限 / 最大轮数改为插件设置（默认单轮 200 × 最多 5 轮，
  单群总上限 = 单轮 × 轮数），每轮请求量按剩余计算，短页判定对齐实际请求数——协议端单次硬限
  （约 200 条）时仍能多轮翻页累计
- **重叠边界停止**：翻页前预加载该群最近已记录消息的 ID / 文本内容，每轮拉取后与已记录消息
  **多数相同**即停止翻页（到达已记录边界），随后去重入库——快速重载 / 停机短时不空拉整窗
- **插入顺序最旧→最新**：补库不再按翻页序（最新→最旧）落库，保持 chat_history 自增 id
  与时间单调（stats 的 MAX(id)=最新消息 昵称查询假设不再被破坏）
- **空 message_id 消息补库侧跳过**：空 id 消息只来自实时缓冲单源路径，不再每次重载重复入库
- **文本拼接统一 `\n`**：补库解析与实时路径 `"\n".join` 口径一致，同一消息两条路径落库内容不再分叉
- **快照回填时序**：补库收尾（含缓冲 flush）后链式触发快照启动回填，回填历史纳入快照层
- **窗口过滤提前终止**：翻页循环内发现本轮最旧消息已在窗口外即停止拉取，安静群不再拉满
- **缺 time 键不再静默丢弃**：解析缺 time / 非数值记 warning（带 message_id），解析失败条数汇总 warning
- **NapCat 兼容（message_seq / 缓存空）**：首轮拉取不传 `message_seq`（标准 OneBot 省略
  即从最新开始；NapCat 源码确认省略与传 0 等效——都走「最新消息视图」，群缓存为空时返回
  空列表报「消息不存在」）。首轮失败由「整群作废」改为「降级跳过该群」（记 warning 保留
  traceback），群缓存空 / 无新消息不再刷「补库失败」（补库与总结 OneBot 拉取路径同步修复）
- **解析失败误报修复**：视频/表情/语音/转发等**无文本无 http 图片**的消息是正常历史内容，
  不再计入「解析失败」warning（原实现把这类消息误报为解析失败、导致群级「拉取 0 条」；
  图片 URL 为本地路径——NapCat 历史图片常见——的消息同样正常跳过）；仅含非空文本或
  http 图片链接但 time 缺失 / 结构异常才计数
- **backfill_hours 校验统一**：`int(str(value))` 拒绝浮点 / 布尔（不再静默截断）
- **批内图片 URL 去重收窄为单消息内**：不同消息共用同一 URL 各写一行，对齐实时统计口径

### Changed

- **补库改为按群消息触发**：插件重启后某群第一条新消息到达时触发该群补库，用该消息真实
  `message_seq` 作 `get_group_msg_history` 起点往前翻停机缺口（NapCat 走 `getMsgHistory`
  正式历史，不依赖 aio 最新视图，解决「消息不存在」缓存空误报）；每群在本重启周期内只补库
  一次，补库期间该群新消息门控缓冲、完成后带去重 flush；不再在加载时对所有群批量补库
- **补库窗口收窄为停机缺口**：插件卸载时持久化 `last_terminate_time`，加载时窗口起点取
  「上次卸载时间与 now-backfill_hours 的较新者」，拉取量收窄到停机缺口（无记录 / 非法
  回退 backfill_hours）
- **缓冲容量**：`MessageSaver` 缓冲 maxlen 2000 → 5000；terminate 取消补库任务时收尾链
  仍执行带去重 flush，保全缓冲数据
- **pool.py 循环导入消除**：连接池行为常量移至 pool.py，`core.db_mysql.pool` 可被直接导入
- **补库翻页参数可配置**：`plugin_settings` 新增 `backfill_round_cap`（默认 200，夹取 [1,5000]）/
  `backfill_max_rounds`（默认 5，夹取 [1,50]），Web「设置」页可改；`db_mysql` 新增
  `get_recent_messages`（按群取最近已记录消息的 ID/内容，供重叠边界比对）
- 版本升至 0.6.1，`@register` 与 metadata.yaml 同步

### Notes

- 存量数据与配置完全向后兼容；MySQL 零 schema 变更
- 回归保障：v0.6.1 新增 26 例离线测试覆盖（翻页 cap 分层 / 重叠边界停止 / 插入顺序 / 门控缓冲
  去重 flush / 空 id 跳过 / 窗口提前终止 / backfill_hours 校验 / 循环导入 / 版本号），详见
  `tests/v0.6.1/test_0.md`

## [0.6.0] - 2026-08-08

重构 + 新功能版本：全部代码迁入 `core/` 子包（数据库访问、配置管理、Web API 按子功能
拆分到独立文件，`main.py` 瘦身为纯框架交互），并新增「插件重载后自动从 OneBot 拉取
历史消息补库」功能，弥补重载窗口与协议端缓存期间的消息缺口。**无行为变化**：重构只
物理搬代码，方法签名/返回值/日志逐字保留；补库为唯一新增行为。MySQL 零 schema 变更。

### Added

- **重载自动补库（新功能）**：插件加载/重载、MySQL 初始化成功后，后台自动经
  OneBot 协议端 `get_group_msg_history` 拉取历史消息补库（文本 + 图片 URL）——
  **all_mode 感知**（跟进 v0.5.1/v0.5.6 群列表修复范式）：白名单模式取白名单
  enabled 群；all_mode 全群模式改以 `chat_history` 有数据的群为清单（新增
  `db_mysql.get_all_group_ids`，白名单空也补库，清单查询失败降级跳过）——
  按 `message_seq` 多轮翻页（单群上限 1000 条、轮间 0.3s、超时 15s，首轮失败
  整群跳过、后续轮失败用已拉到的部分）、窗口过滤、按 `message_id` 与图片 URL
  双重去重、文本/图片分别入库（真实时间戳透传、单条失败不中断），完成输出
  汇总日志（拉取/新增文本/新增图片/跳过计数）
- **补库配置**：config.db `plugin_settings` 表新增 `backfill_enabled`（默认
  `true`）/ `backfill_hours`（默认 `12`，夹取 [1,168]）两项，初始化自动播种；
  Web 管理后台「设置」页新增「🔄 重载自动补库」分组可改（保存接口新增
  `backfill_enabled` / `backfill_hours` 校验与写入，非法值拒绝）；补库任务
  启动/重载时读取，修改后重启生效
- **`MessageSaver` 生命周期接口**：`is_initialized` 只读属性（供后台初始化循环
  轮询，替代旧的自持标志位）

### Changed

- **全模块独立化重构**：`db_mysql.py` / `db_config.py` / `web_api.py` /
  `cleaner.py` 分别拆分为 `core/db_mysql/`（pool + base + chat_history + images +
  stats + maintenance 六文件）、`core/db_config/`（base + groups + 三功能配置 +
  snapshots 七文件）、`core/webapi/`（base + 五功能文件七文件）、`core/cleaner.py`；
  `summary/` / `profile/` / `stats/` 移入 `core/`；`main.py` 瘦身为纯框架交互
  （指令注册、事件委托、初始化/退出），消息解析/缓冲/落库逻辑迁入
  `core/parsing.py` + `core/saver.py`；各包以「base + Mixin」组装单一公开类名
  （`MySQLManager` / `ConfigManager` / `WebAPI`），类常量经 MRO 访问，对外零改动
- **消息入库路径收拢**：`on_group_message` 改为薄委托 `MessageSaver.handle_group_message`，
  缓冲/落库/重试放弃逻辑自 main.py 迁入 `core/saver.py`（行为不变）
- **`insert_image_record` 支持透传时间戳**：新增可选 `timestamp` 参数
  （默认 None = 当前时间，保持原行为），补库时写入消息真实时间
- **`db_mysql` 新增批量查重接口**：`get_existing_message_ids`（按群批量查已存在的
  message_id，IN 分块 ≤500）、`get_existing_image_urls`（按群批量查已存在的图片
  URL）与 `get_all_group_ids`（chat_history 有数据的群清单，all_mode 补库枚举用），
  供补库使用；`core/parsing.py` 新增 `parse_onebot_raw_message`（OneBot
  原始消息 → 结构化 dict，无文本无图片返 None，异常记 debug 不抛）
- 版本升至 0.6.0，`@register` 与 metadata.yaml 同步

### Notes

- 重构为纯物理搬移，**对外行为零变化**（指令、Web API、配置、数据表结构全部不变）；
  存量数据与配置完全向后兼容
- 回归保障：v0.6.0 新增 31 例测试（重构回归 6 例 + 补库功能 8 组含 all_mode 3 例）+
  全版本离线测试各目录单独运行全绿（v0.2 19 + v0.3 119 + v0.3.1 24 + v0.3.2 52 +
  v0.4.0 304 + v0.5.0 23 + v0.5.5 20 + v0.6.0 31）；多目录合跑失败为历史遗留的
  测试 stub 注入顺序冲突（不含 v0.6.0 的对照组同样失败 23 例），非本版引入

## [0.5.6] - 2026-08-07

修复 Web「人物分析 → 发起分析」群下拉在 all_mode 全局记录模式下只剩「全局」的问题
（与 v0.5.1 修复数据分析群列表同因）：`GET /profile/groups` 此前仅以 group_config
白名单为源，all_mode 下白名单为空 → 下拉无群可选。跟进 v0.5.1 模式感知范式——
ProfileFetcher 新增 `get_all_groups_summary`（chat_history 分组清单，口径同 stats
仓储）、ProfileService 新增 `is_all_mode`/`resolve_launch_groups`（白名单 ∪ 有数据的群，
去重、消息数降序），端点返回 `{groups, all_mode}`；前端下拉按群展示历史消息数
（同数据分析口径）。仅 Web 端修复，无 schema/依赖变更。

### Fixed

- **人物分析发起分析群下拉 all_mode 下无群可选**：`GET /profile/groups` 改为模式感知
  ——白名单 ∪ chat_history 有数据的群（去重、消息数降序），两种记录模式下均能列出
  可分析的群；前端下拉展示各群历史消息数（`群 xxx（N 条）`）
- 版本升至 0.5.6，静态引用 `?v=0.5.6`

## [0.5.5] - 2026-08-05

架构升级版本：落地 backlog「快照统计架构升级」——把 v0.5.0 的图片小时级快照泛化为
「消息 + 图片 × 小时/日/月」三段式预计算快照体系，数据分析**群级查询**迁移到快照读数
（发言人/个人维度保持实时 SQL），Web 概览「最近 7 天趋势」改用快照口径（消除
`image_records` 滚动清理导致的趋势抖动），并补齐快照优化三件套：启动历史回填、
宕机缺档补偿、强制刷新限流。不涉及 LLM，无新增 pip 依赖，MySQL 零 schema 变更。

### Added

- **分段快照体系**：SQLite config.db 新增 6 张快照表——`msg_stats_hourly`（每小时每群消息总数）/
  `msg_stats_hourly_top`（每小时每群发言人 Top K 含昵称）/ `msg_stats_daily`（每群每日消息总数，
  全量不受 Top K 截断）/ `msg_stats_monthly`（每群每月消息总数，month="YYYY-MM"）/
  `image_stats_daily`（每群每日图片总数）/ `image_stats_monthly`（每群每月图片总数）；
  全部沿用 UPSERT 覆盖写语义，快照行只增盖不删
- **小时快照任务双源化**：每小时第 5 分钟起同时聚合**上一个完整小时**的消息（`chat_history`）
  与图片（`image_records`），UPSERT 四张 hourly 表（消息群级 + Top K、图片群级 + Top K）；
  消息 Top K 与图片共用 `stats_image_top_k`
- **新增每日/每月快照任务**：每日 00:15 起聚合**上一完整自然日**的每群消息/图片总数写入两张
  daily 表（内存日期戳去重，成功后盖章，失败自动补跑）；每月分钟 ≥ 25 且上一自然月未盖章时
  聚合上一自然月写入两张 monthly 表；daily 表只存**完整日**、monthly 表只存**完整月**，
  「今日实时」永远由小时快照的强制刷新保证
- **快照淘汰机制**：每日日快照任务成功后顺带执行一次（启动回填后也执行一次）——小时层三张表
  （`msg_stats_hourly(_top)` / `image_stats_hourly`）保留 **7 天**；`image_stats_hourly_top`
  保留 **31 天**（保护近 30 天报告的个人图片口径）；日层两张表保留**上月 + 本月**；
  月层两张表**永不淘汰**；淘汰线与三层归并的地平线（上月 1 日）严格对齐
- **启动历史回填与宕机缺档补偿**：MySQL 初始化成功后后台执行一次，全部为**窗口批量重聚合**
  （每层一条 GROUP BY SQL、幂等 UPSERT，非逐小时循环）——小时层一次性聚合
  `[7 天前 00:00, 当前整点)`，同时完成「首次安装近 7 天历史回填」与「宕机错过的整点缺档补偿」；
  日层一次性聚合 `[上月 1 日, 今天 00:00)`；月层按**持久游标**增量补齐
  （plugin_settings 记录已覆盖到的月份，首次安装游标缺省 = 全历史，重启不重复聚合）；
  异常仅记日志不阻断启动，下次重启窗口层自动重跑（幂等）
- **强制刷新限流**：`refresh_current_hour` 泛化为消息 + 图片双源并增加节流——
  **60 秒内至多真正执行一次**，期间重复调用直接跳过；高频统计请求（Web 面板反复刷新、
  多群推送串行 build）不再反复触发 MySQL 聚合；刷新失败不阻断统计主流程（契约不变）

### Changed

- **数据分析群级查询迁快照**：`build_stats` 总消息数 / 每日趋势 / 群排行消息数改由预计算快照供数——
  **三层归并**（月层取范围内完整包含的月份，剩余日期逐日取数：该日有 hourly 行则用 hourly 求和、
  否则用 daily 行，存在性优先，无重叠无空洞），口径精确、无 Top K 截断误差；
  自定义区间切断旧月中间等**快照不可服务**条件或快照层异常时**自动整体回退现有实时 SQL 路径**，
  不报错、行为对用户透明；活跃成员数、首/末条消息时间、发言人排行、个人维度全部、
  24h/星期分布与派生量保持实时 SQL 不变
- **图片注入口径升级**：总图片数与群排行 `image_count` 改用图片三层归并（同消息算法）；
  发言人 `image_count` 仍取 `image_stats_hourly_top`（Top K 口径，保留期 31 天）
- **Web 概览「最近 7 天趋势」改快照口径**：`GET /stats/daily` 在 `days ≤ 31` 时由日快照供数
  （今天 = 小时快照求和），供数前触发一次限流强制刷新保证「今天」柱子实时；
  响应结构不变，前端零改动；`days > 31`（API 允许至 90）或快照不可用 → 现有 MySQL 实时路径不变
- **`stats_image_top_k` 语义扩展**为「快照 Top K（图片/消息共用）」：键名、取值范围（1–100，
  默认 20）、校验与存储均不变，仅 Web UI 标签文案微调
- 版本升至 0.5.5，静态引用 `?v=0.5.5`

### Fixed

- **概览趋势图片口径抖动**：Web 概览「最近 7 天趋势」每日合计 = `chat_history` 当日消息数 +
  `image_records` 当日图片数，而 `image_records` 按 `image_retention_days`（默认 3 天）滚动清理——
  最近几天的柱子清理前含图片、清理后图片部分消失，同一天数据在清理前后不一致，趋势「变来变去」。
  本版改由快照供数（快照行在清理前已固化、只增盖不删），趋势稳定

> **备注（个人图片数口径变化）**：`image_stats_hourly_top` 改为 31 天淘汰后，超 31 天范围的
> 发言人/个人图片数归 0（此前为永久保留，小时层 Top K 淘汰所致）；群级图片总数不受影响
> （日/月快照兜底）。上线前 `image_records` 已被清理的天数无法追溯回填历史图片数
> （旧月图片月快照自然为 0 行）。

## [0.5.2] - 2026-08-04

修复数据分析/查询页打开即吃满 CPU 的两个独立问题：

1. **旧表复合索引缺失**：复合索引（`idx_group_time` 等）只存在于
   `CREATE TABLE IF NOT EXISTS` 的 DDL 中，早期版本已建出的表该 DDL 为 no-op，
   而旧迁移逻辑只补 `idx_message_id`，导致按群过滤（`WHERE group_id = … AND
   timestamp …`）与全表 `GROUP BY` 退化为全表扫描。现 `_migrate_schema` 启动时
   幂等补建全部必需索引。
2. **相关子查询放大扫描**：发言人排行取最新昵称的 `_latest_sender_names` /
   `_latest_image_sender_names` 使用相关子查询（外层每行重跑一次内层，
   `ORDER BY timestamp DESC, id DESC LIMIT 1`），慢日志实测扫描行数放大到
   434 万、单条 27 秒。改写为派生表按窗口聚合 `MAX(id)` 再按主键等值回表，
   一条 SQL 批量取回全部昵称，5.7/8.0 兼容。
3. **/群统计 图片卡渲染必败**：`StatsService` 构造时把 AstrBot ``Context`` 当
   渲染器注入了 `StatsT2IRenderer`（Context 无 ``html_render`` 属性），指令
   报告卡与定时推送 T2I 首轮即报 ``'Context' object has no attribute
   'html_render'`` 双双失败。`StatsService` 补 `star` 构造参数（范式同
   summary/profile 服务），渲染器改注入 Star 实例，`_context` 仍专用于推送。

### Changed

- `_migrate_schema` 索引补建改为数据驱动循环：先查 `INFORMATION_SCHEMA.STATISTICS`
  判定缺失再 `ALTER TABLE ... ADD INDEX`（在线 DDL，不阻塞写入），覆盖
  `idx_group_time` / `idx_sender_time` / `idx_group_sender_time` /
  `idx_message_id` / 新增 `idx_timestamp`
- 新建表 DDL 同步增加 `idx_timestamp (timestamp)`：无群条件的时间窗聚合
  （概览每日趋势、群排行、快照任务）走 timestamp 前缀范围扫描
- `stats/repository` 最新昵称查询改派生表批量取回，消除相关子查询
- `stats/service.StatsService` 新增 `star` 构造参数，T2I 渲染器改注入 Star 实例
  （此前误传 Context 导致渲染必败）；`main.py` 构造处同步传入插件实例
- 版本升至 0.5.2，静态引用 `?v=0.5.2`

## [0.5.1] - 2026-08-04

修复 `all_mode`（全局记录模式）下数据分析模块群列表为空的问题：此前群下拉与
推送开关列表仅以白名单表为基准，而全局模式下白名单为空，导致下拉框只剩
「全部群」、推送设置区显示「暂无白名单群」。现列表源改为「有数据的群
（chat_history 去重）∪ 白名单」，两种记录模式下均可逐群查看统计、逐群开关推送。

### Added

- **GET `/stats/groups` 端点**：返回群下拉列表（白名单 ∪ 有数据的群，附历史消息数）
  与 all_mode 标志
- `stats/repository.get_all_groups_summary()`：全量有数据的群（消息数降序 + 最近活跃时刻）
- `db_config.get_push_flags()`：任意群号批量读取推送开关（无行默认关）

### Changed

- `GET /stats/settings` 的 `push_groups` 改为模式感知：all_mode 下以有数据的群为基准
  （附消息数），并新增 `all_mode` 键；定时推送 `push_report` 目标解析同口径
- 前端群下拉改列全部有数据的群（显示历史消息数）；推送设置区空态文案按模式区分
- 版本升至 0.5.1，静态引用 `?v=0.5.1`

### Fixed

- all_mode 下数据分析群下拉仅「全部群」、推送开关列表为空（列表源未考虑全局模式）

## [0.5.0] - 2026-08-04

新增「数据分析」能力版本：纯 SQL 聚合 + 确定性计算，不调用 LLM、无新增 pip 依赖。
Web 实时统计面板、群内 `/群统计` 指令图片报告卡、定时日报/周报推送与图片小时级快照统计。
离线集成测试 267/267 全绿。

### Added

- **Web「数据分析」tab（新功能）**：存储库分区第 5 个子 tab，全部数据实时 SQL 聚合（不缓存结果、
  不落盘分析产物）——过滤器栏（群选择器支持「全部群」汇总 + 时间范围今日/昨日/近7天/近30天/全部 +
  自定义日期区间，最长 366 天）、统计卡片（总消息数/活跃成员数/图片数/活跃时段峰值）、每日趋势、
  发言人排行（Top N 附图片数，点击成员进入个人 × 群交叉查询）、群排行（仅「全部群」视图）、
  24h·星期发言规律图表（群/选定个人双维度）与推送设置区；前端沿用插件页桥接封装与纯 textContent
  防 XSS 基线，图表经版本锁定 CDN 引入 ECharts，并以纯 CSS 兜底图表互为降级
- **`/群统计` 指令**：别名 `群数据` / `统计`；`[@某人 或 QQ号] [时间范围]` 均可省略、顺序自由——
  时间支持关键词 今日（默认）/ 昨日 / 7天 / 30天 / 全部、单日 `YYYY-MM-DD` 与区间
  `YYYY-MM-DD到YYYY-MM-DD`（分隔符支持 到/至/-/空格，最长 366 天）；@ 与 QQ 号同时出现时 @ 优先；
  所有人可用，仅群环境有效（私聊回用法提示）；每群 30s 冷却（`stats_cooldown` Web 可配，0 = 不限流），
  冷却期内重复触发静默忽略（不回复、不渲染）
- **统计报告卡**：T2I 图片输出，新增自研模板 `stats/templates/stats_report.html`（860px 双主题，
  与总结/人物报告同款设计令牌）——群数据卡片（总消息数/活跃成员数/Top N 发言人附图片数/活跃时段峰值/
  图片总数）与个人卡片（消息数/占群比例/活跃天数/日均 + 24h·星期分布图 + 图片数）；
  渲染复用 `summary_t2i_*` 共享配置，渲染失败自动降级纯文本摘要；无法解析的参数回用法提示不查库
- **定时推送（日报/周报）**：日报全局开关（默认开）+ 推送时间（默认 21:00）；周报可选（默认关，
  推送星期默认周一、时间默认 09:00）；群级开关每群独立（默认关），全局与群级同时开启才推送；
  推送内容为 T2I 图片报告卡（日报 = 当日群数据卡，周报 = 上一整周群数据卡）；经
  `context.send_message(umo)` 主动发送，群 → umo 映射内存缓存在群消息监听与指令路径实时更新，
  无缓存的群跳过并记 warning；逐群串行发送、群间间隔防限频，单群失败仅记日志不阻断整批
- **图片小时级快照统计**：解决 `image_records` 滚动清理（默认保留 3 天）后图片数无法回溯统计的问题——
  每小时整点后定时从 MySQL 聚合上一个完整小时写入 SQLite 快照表（群级全量 + 每小时每群个人 Top K，
  `stats_image_top_k` 默认 20）；任何手动统计（指令 / Web 接口）执行前强制刷新当前未完整小时，
  保证「今日」数据实时；排行与卡片图片数按日期范围对快照求和，个人图片数仅 Top K 内准确（页面注明口径）
- **stats/ 子包（新架构）**：新功能代码全部位于 `stats/` 子包（repository 聚合查询 / models + parser
  参数解析 / service 编排 / snapshot 图片快照 / scheduler 推送与快照调度 / t2i_render + templates
  报告卡渲染），指令在 `main.py` 注册并薄封装异步委托；日志统一 `[Stats]` 前缀
- **配置管理**：新增 8 项配置（stats_top_n / stats_cooldown / stats_image_top_k / push_daily_enabled /
  push_daily_time / push_weekly_enabled / push_weekly_weekday / push_weekly_time）存入 config.db
  **新增 `stats_settings` 表**，群级推送开关存入**新增 `push_group` 表**；由 `ConfigManager` 统一建表、
  播种默认值与类型化读写（范围与 HH:MM 格式校验，非法值拒绝写入）；**不进入 `_conf_schema.json`**，
  仅在 Web 后台「数据分析」tab 管理，改后即时生效无需重启插件
- **Web API**：新增 5 个数据分析端点——`stats/data`（实时统计数据）、`stats/settings`（配置读取）、
  `stats/settings/save`（先全量校验后写入）、`stats/settings/reset`（恢复全部默认）、
  `stats/push/toggle`（群级推送开关切换）

### Changed

- metadata.yaml 版本升至 v0.5.0，desc 更新为「…数据分析支持 Web 实时统计面板与 /群统计 指令报告卡
  （定时日报/周报推送 + 图片小时级快照统计）」
- Dashboard 静态资源缓存参数升级 `?v=0.5.0`
- **MySQL 无 schema 变更**：统计全部基于 `chat_history` / `image_records` 既有索引的聚合查询；
  存量数据与配置完全向后兼容，新配置由 `ConfigManager` 初始化自动播种默认值

### Fixed

- **「全部」时间预设跨度校验豁免**：Web 端「全部」预设（起点 2000-01-01）此前被无条件的 366 天
  跨度校验误杀，与指令侧解析器的「全部」口径不一致；现起点恰为哨兵值时豁免跨度校验并归一显示
  「全部」（自定义区间仍正常校验，超限照常报错）

## [0.4.6] - 2026-08-04

### Changed

- **Web 后台面板放宽**：整面板由 860px 放宽至 1200px（顶部标题/功能分区/子 tab
  与下方内容区同步拉伸），查询表格等内容获得更多横向空间
- 版本号同步：`@register` 与 `metadata.yaml` 统一为 0.4.6
- Dashboard 静态资源缓存参数升级 `?v=0.4.6`

## [0.4.5] - 2026-08-04

基于十角度系统性代码审查（V0.3/V0.4 全量变更）的修复版本：14 项确认问题修复，
不涉及新功能；效率优化与架构重构延后。测试基线 486/486 全绿。

### Fixed

**安全**

- 修复 Web 后台查询表格存储型 XSS：`sender_name`（QQ 昵称）现经 HTML 转义渲染
- 修复历史总结详情在 DOMPurify CDN 加载失败时的 XSS 降级分支：缺库时改为纯文本渲染
  （对齐人物分析页既有正确实现）
- Dashboard `marked` CDN 引用锁定 `@15` 主版本：marked v16+ 调整了包内文件路径，
  原未锁定地址解析到新版本时实际 404（部分环境总结详情 Markdown 渲染已静默失效）

**可靠性（消息不丢失）**

- MySQL 瞬时抖动不再静默丢消息：连接获取在超时窗口内退避重试；实时写入失败自动退回
  启动缓冲区等待补录（仅重放失败部分，不重复入库）
- 初始化重试放弃时明确记录被丢弃的缓冲消息条数（此前无任何日志）
- 初始化超时放宽至 120 秒：存量大数据表的索引迁移（DDL）不再被 10 秒超时中途砍断
  导致存储功能被永久停用
- 数据库迁移（新增列）失败时初始化显式失败并给出授权提示，不再「初始化成功但
  全部读写静默报错」
- 查询执行新增超时兜底（常规 30 秒 / 建表迁移 300 秒双档）；被取消或超时的连接
  直接销毁重建，杜绝协议脏连接复用造成数据错乱
- 连接池取消安全修复：插件卸载/停用不再卡死 30~60 秒；取消路径不再泄漏连接；
  池统计计数不变量逐路径修复

**数据正确性**

- 启动窗口补录的消息现使用真实到达时间（此前取补录时刻，导致故障窗口内的消息
  时间戳晚于后续消息，影响时间窗总结与人物分析统计）
- 素材去重不再误杀：同一用户 1 秒内连发相同短消息（复读）时两条均保留
  （退化去重键仅对缺失消息 ID 的数据生效）

**Web 后台**

- 设置保存失败时正确返回错误提示（此前数据库写入异常仍显示「保存成功」）
- 「恢复全部默认」按钮恢复可用（原生确认框在插件页沙箱中被静默禁用，
  改用自定义确认弹窗）
- 导出图片的下载文件名净化：不再包含路径分隔符与 `.json.png` 双后缀

### Changed

- 版本号同步：`@register` 与 `metadata.yaml` 统一为 0.4.5（v0.4.2 升版时装饰器漏改）
- Dashboard 静态资源缓存参数升级 `?v=0.4.5`

## [0.4.2] - 2026-08-03

### Changed

- **导出图片改为后端 T2I 流水线渲染**：v0.4.1 的前端截图方案（SVG foreignObject 逐元素内联样式）
  在复杂排版下错位失真，本版废弃并删除 `pages/dashboard/capture.js`，改为复用 AstrBot 原生
  `html_render` 文转图流水线——与聊天端发送的图片总结/人物报告**同模板、同主题、同超时配置**，
  排版 100% 一致
- **新增两个导出 Web API 端点**：`GET summary/history/export?group_id=&filename=` 与
  `GET profile/history/export?filename=`——读取已保存的存储 JSON，经 T2I 渲染器按存储数据结构
  直接重建报告（`render_from_dict`：`_to_attr_obj` 递归把存储 dict 转为属性对象适配既有模板数据组装，
  时间戳字符串与 `_fmt_time` 兼容解析），渲染产物字节经 `save_temp_img` 落盘后由 `file_response`
  返回下载；渲染失败（模板缺失 / 两轮渲染全败 / T2I 服务不可用）统一返回 502，前端 toast 明确报错，
  不降级
- **导出交互改版**：前端「🖼️ 导出图片」按钮改为 `bridge.download` 触发浏览器下载，渲染期间按钮
  禁用并提示「正在渲染图片，请稍候…（约 10~60 秒）」，完成/失败均有 toast 反馈

### Added

- 渲染器新增字典数据源入口：`summary/t2i_render.py` 与 `profile/t2i_render.py` 各新增
  `render_from_dict(data) -> bytes`（失败抛 ValueError 由端点转 502），与 `_render_two_rounds_bytes`
  图片字节输出、`_ret_to_bytes` 产物归一化；渲染器实例经 `SummaryService.renderer` /
  `ProfileService.renderer` 公开并注入 `WebAPI`
- 存储 JSON 适配：`_to_attr_obj` 递归 dict→属性对象（嵌套 `target`/`stats` 字段经 `getattr`
  命中），`sources` 键值字典经 `vars()` 还原取回，`_fmt_time` 兼容 `YYYY-MM-DD HH:MM:SS`
  字符串时间戳（导出图不再出现「未知用户 / 活动时间无发现 / 群数 0」）

### Removed

- 删除 `pages/dashboard/capture.js`（v0.4.1 前端截图方案，排版错位已废弃）

## [0.4.0] - 2026-08-03

### Added

- **人物分析（新功能）**：新增群指令 `/人物分析 [@成员 或 QQ号]`（别名 `/人物画像`、`/分析TA`），
  基于历史发言分析成员人物画像——发言习惯、活动时间（24 小时 / 星期分布图表）、性格、兴趣爱好、
  人物关系五大维度；聊天指令仅分析当前群
- **跨群分析**：按全部已保存群分析仅 Web 后台提供（「人物分析」分区「发起分析」tab），
  聊天指令不提供 all 范围；跨群走 MySQL 全量拉取、不做 OneBot 补齐
- **目标触发**：支持 @ 群成员（自动剔除 `all` 与 bot 自身）或直接输入纯数字 QQ 号触发；
  两者皆无时回复用法提示
- **权限与限流**：`profile_permission` 配置（默认 `admin` 仅管理员，可配 `all` 全员可用）+
  用户/群双冷却（`profile_user_cooldown` 默认 60s / `profile_group_cooldown` 默认 30s）；
  触发即时反馈（`profile_feedback_mode`：reaction 贴 👍 / text / none，reaction 失败自动降级文字）
- **数据获取**：单群分析 MySQL 分页拉取（DESC→升序），不足时经 OneBot 原始消息筛目标补齐；
  关系上下文双向识别（`profile_relation_context` 默认开，`profile_relation_max_partners` Top N）——
  聚合目标↔他人的 @ 互动、经 `reply_id` 反查回复对象、同群扫描池与 OneBot 实时补强；
  全程容错降级，数据源/是否完整写入结果元数据
- **确定性统计引擎**：`profile/stats.py` 无 AI 计算发言统计（24h/星期分布、峰值时段、发言长度、
  emoji 率、问号率、活跃天数、群分布、互动排行），统计不随 LLM 波动
- **AI 分析**：独立 provider 降级链（`profile_provider` → `profile_fallback_providers` 按序 →
  会话模型兜底，全失败返回「分析失败」兜底绝不抛异常）+ 长度预算截断
  （`profile_max_prompt_chars` 默认 60000）+ 五维度开关（关闭维度不进 prompt、不渲染）+
  四板块宽松切分；输出含免责声明「本报告基于公开群聊记录由 AI 生成，仅为推测，仅供参考」
- **输出形式**（`profile_output_mode`）：合并转发 `forward` / 图片 `image`（自研人物报告模板渲染）/
  纯文本 `text` 三模式，互斥可选
- **自研人物报告模板**：`profile/templates/profile_report.html`（860px 双主题，与总结/管理面板同款
  设计令牌）——报告头 + 四统计卡 + 小时/星期活动分布图表（ECharts 峰值高亮 + 纯 CSS 竖柱兜底）+ 
  互动排行横向条形图（ECharts + CSS 兜底）+ 板块 Markdown（marked GFM 客户端渲染 + Python 预转换
  兜底 HTML 含表格）+ 五节点 CDN 容灾加载器 + 免责声明页脚；渲染复用总结的 `summary_t2i_*` 共享配置
  （主题/时段/超时/CDN 节点顺序，不新增 profile 专用渲染键）
- **存储层增强**：`chat_history` 表新增 `at_list` / `reply_id` 两列（幂等 ALTER 自动迁移旧表），
  入库记录 @ 对象与回复目标；`db_mysql` 新增 `get_messages_by_ids`（关系上下文反查用）
- **配置管理**：全部 19 项新配置存入 config.db **新增 `profile_settings` 表**（key/value，列表值
  JSON 序列化），由 `ConfigManager` 统一建表、播种默认值与 CRUD；**不进入 `_conf_schema.json`**，
  仅在 dashboard「人物分析 → 分析设置」tab 修改，改后即时生效无需重启插件
- **Web 管理后台第三分区**：「人物分析」分区三个 tab——分析设置（19 项配置分组表单 + provider 下拉 +
  备用模型列表）/ 发起分析（范围选择 + 目标成员 + 群列表，跨群分析入口）/ 历史分析（按范围浏览
  已保存分析 JSON，详情与删除）；新增 9 个 profile Web API 端点（settings/providers/groups/analyze/history）
- **结果持久化**：分析结果以 JSON 保存到 `data/plugin_data/astrbot_plugin_group_history_save_mysql/profiles/<scope目录>/<文件名>.json`
  （scope 目录 `group_<群号>` 或 `all`，文件名含生成时间与目标 QQ 号），保留天数可配
  （`profile_keep_days` 默认 30 天），定时任务每日清理过期文件
- **架构**：新功能代码全部位于 `profile/` 子包（service 编排 / fetcher 获取 / stats 统计 / analyzer
  AI 分析 / formatter 输出 / t2i_render 渲染 / templates 模板 / storage 持久化 / scheduler 清理），
  指令在 `main.py` 注册并薄封装异步委托子包；日志统一 `[Profile]` 前缀；无新增 pip 依赖

### Changed

- metadata.yaml 版本升至 v0.4.0，desc 更新为「…人物分析支持群成员发言习惯与画像分析（@ 或 QQ 触发，Web 可跨群）」
- 完全向后兼容 v0.3.2 数据与配置：`chat_history` 新增列自动幂等迁移、存量数据不受影响；
  新配置由 `ConfigManager` 初始化自动播种默认值

## [0.3.2] - 2026-07-31

### Added

- **自研 T2I 报告模板**：图片总结改用插件自带模板 `summary/templates/summary_report.html`（860px 画布、
  与管理面板同款双主题设计令牌、移动端友好字号），含报告头、四统计卡、发言人排行、分板块 Markdown 内容与页脚，
  替代原最小化渲染模板
- **多路 JS CDN 容灾**：模板内联加载器按 `summary_t2i_cdn_providers` 顺序尝试
  （默认国内镜像优先 bootcdn/npmmirror/staticfile → jsdelivr/unpkg），单节点 8 秒超时自动切换；
  加载 `marked`（Markdown + GFM 表格）与 `echarts`（柱状图）；全部失败自动降级为服务端预转换 HTML 与纯 CSS 柱状图，
  图片仍可产出
- **发言人排行柱状图**：把活跃排行 Top N 渲染为横向柱状图（ECharts 主题色板 + 纯 CSS 渐变横条双形态互为兜底）
- **白天/夜间自动主题**：`summary_t2i_theme_mode`（auto/light/dark）+ `summary_t2i_dark_start`/
  `summary_t2i_light_start`（默认 22:00/08:00，HH:MM 可配），按服务器本地时间判定，22 点后深色、8 点后浅色
- **渲染超时可配**：`summary_t2i_timeout`（默认 30 秒，5–300），两轮渲染 R1 PNG(T) / R2 JPEG 质量 80(2T)，
  并对截图结果做文件头魔数校验，防止把渲染服务返回的错误页面当成图片
- **图片渲染配置组**：dashboard「总结设置」新增「图片渲染」分组，含主题模式 / 深色起点 / 浅色起点 / 渲染超时 /
  CDN 节点顺序 5 项
- **备用模型列表交互改版**：原内联长复选框列表改为触发按钮 + 弹窗——弹窗内「降级顺序」区可拖拽排序、
  「可选模型」区滚动勾选，点击遮罩不关闭（防误触丢失排序），失效模型保留可拖可删

### Changed

- 图片模式格式约束放开并**推荐 Markdown 表格**（GFM 管道符语法），表格在图片中正常渲染
- 图片渲染兜底链路改为「自研模板 → `text_to_image` → 纯文本」
- 总结配置项 19 → 24（新增 5 项图片渲染配置）
- metadata.yaml 版本升至 v0.3.2
- 完全向后兼容 v0.3.1：新配置由 `ConfigManager` 初始化自动播种默认值，无需迁移，已存配置不受影响

## [0.3.1] - 2026-07-31

### Added

- **备用模型降级链**：新增 `summary_fallback_providers` 配置（Web 后台多选），LLM 总结按
  「主选提供商 → 备用列表按序 → 会话模型兜底」调用，任一节点失败（异常/空文本）自动降级，
  历史总结记录实际使用的模型
- **总结触发反馈**：新增 `summary_feedback_mode`（`reaction`/`text`/`none`，默认 `reaction`）与
  `summary_feedback_text` 配置，指令生效后即时确认（贴 👍 表情或文字提示）；协议端不支持
  贴表情时自动降级文字

### Changed

- 面板改为两级导航：「存储库 / 消息总结」分区（总结三 tab 归入消息总结分区，惰性加载）
- OneBot 历史拉取改为 `message_seq` 多轮翻页（最多 5 轮、轮间短延迟防限频、每轮 1.3x 超量请求
  补偿过滤损耗），兼容单次条数受限（~200 条硬限）的协议端；第 2 轮起失败返回已拉到的部分消息
- 素材长度预算 `summary_max_prompt_chars` 升级为 Web 可配（默认 60000，非法值回退常量默认）
- 总结设置数字输入框加宽，长数字不再被旋钮挤占
- 总结配置项 15 → 19（长度预算升级为配置 + 本版新增备用模型列表与反馈 3 项）

## [0.3.0] - 2026-07-30

### Added

- **群聊历史自动总结（新功能）**：新增群指令 `/消息总结 <数量>`（别名 `/总结`）与 `/消息总结时间 <时长>`
  （别名 `/总结时间`，`h`=小时 / `d`=天，仅支持单点「最近 X」，不支持区间语法），
  白名单群内任何成员可用，仅当前群生效；私聊中使用回复「请在群内使用」
- **指令参数校验**：缺参/非法参数（非正整数、不符合 `^\d+[hd]$`、≤0）回复用法提示（不查库、不消耗 LLM）；
  超出 Web 配置上限（`summary_max_count` 默认 1000 条 / `summary_max_hours` 默认 168 小时）拒绝执行并提示上限；
  功能关闭回复「功能未启用」、群不在白名单回复「本群未开启总结功能」、冷却中回复剩余等待秒数
- **混合数据源**：总结优先查本插件 MySQL `chat_history`，不足时经 OneBot v11 `get_group_msg_history`
  从协议端在线补齐（数量模式按 `summary_min_mysql_ratio` 判定，时间模式按窗口条数与
  `summary_gap_tolerance_minutes` 判定），两源按 `message_id` 去重（无 message_id 时退化为
  「秒级时间戳 + 发送者 + 内容前 32 字符」），按时间升序合并
- **OneBot 数据不回填**：协议端拉到的消息仅本次总结使用，不写入 `chat_history`；
  任一数据源失败自动降级为可用数据继续，两源皆空回复无可总结消息提示
- **总结内容**：规则统计块（消息总数/参与者人数/时间跨度/发言条数排行 Top N）
  + LLM 四板块摘要（📢 重要通知与结论 / 💬 讨论要点·争议 / 🎉 有趣片段 / ✅ TODO·待跟进，
  每个条目含参与者与大致时间）
- **输出形式**（Web 可配 `summary_output_mode`）：合并转发 `forward`（1 个统计节点 + 4 个板块节点，
  提示词约束 + 发送前程序化剥离双重保障去除 Markdown 标记）/ 文转图 `image`（保留 Markdown，渲染成图片发送）
- **LLM 提供商**：Web 可指定总结专用 provider（`summary_provider_id`，dashboard 下拉选择），
  未配置时回退该群会话当前 provider，两者皆不可用回复错误提示
- **提示词模板**（`summary_prompt`）：内置占位符 `{stats}` `{messages}` `{time_range}` `{group_id}`
  `{format_constraint}`，dashboard 多行文本框可自由编辑调试，支持一键恢复默认模板
- **权限与限流**：独立群白名单（`summary_group_whitelist` + `whitelist`/`all` 模式，
  与现有录制白名单 group_config 表互不干扰）+ 用户/群双冷却（`summary_user_cooldown` 默认 60s /
  `summary_group_cooldown` 默认 120s），冷却表存内存、重启清零
- **素材过滤**：非文本消息完全忽略（不占位、不统计、不送 LLM）；默认过滤 bot 自身消息（硬编码）；
  每群可配置忽略发送者（dashboard「忽略管理」tab 增删查，存 config.db `group_ignore_senders` 表）
- **结果持久化**：总结以 JSON 保存到 `data/plugin_data/astrbot_plugin_group_history_save_mysql/summaries/<群号>/<时间戳>.json`
  （含统计块、摘要原文、元数据），保留天数可配（`summary_retention_days` 默认 30 天），
  定时任务每天清理一次过期文件，随插件生命周期启停
- **配置管理**：全部 15 项新配置存入 config.db **新增 `summary_settings` 表**（key/value，列表值 JSON 序列化），
  由 `ConfigManager` 统一建表、播种默认值与 CRUD；**不进入 `_conf_schema.json`**（原有插件配置文件保持不变），
  仅在 dashboard「总结设置」tab 修改，改后即时生效无需重启插件
- **Web 管理后台新增 3 个 tab**：总结设置（15 项配置分组表单：基础与白名单 / 参数上限 / 总结行为 / 存储，
  provider 下拉，提示词编辑与恢复默认）/ 忽略管理（每群忽略发送者增删查）/ 历史总结（按群浏览已存总结 + 详情弹层）
- **架构**：新功能代码全部位于 `summary/` 子包（service 编排层 / fetcher 混合获取 / onebot 协议端封装 /
  summarizer 总结引擎 / formatter 输出格式化 / storage JSON 持久化 / scheduler 定时清理），
  指令在 `main.py` 注册并薄封装异步委托子包；日志统一 `[HistorySummary]` 前缀；无新增 pip 依赖

### Changed

- metadata.yaml 版本升至 v0.3.0，desc 更新为「将 QQ 群聊天记录保存到 MySQL，支持 Web 管理后台与群聊历史自动总结（MySQL 优先 + 协议端补齐）」
- 完全向后兼容 v0.2.1 数据与配置：`chat_history` / `image_records` 表结构不变，新配置由 `ConfigManager` 初始化自动播种默认值

## [0.2.1] - 2026-07-28

### Fixed

- **连接池性能（严重）**：重构 `DynamicPool._get_connection` 和 `_health_check`，
  将 `aiomysql.connect()` / `conn.ping()` 等网络 I/O 移出 `Condition` 锁外，
  高并发下连接池不再退化为串行，吞吐量显著提升
- **清空性能**：`purge_all` 优先使用 `TRUNCATE TABLE`（DDL，自动复位自增 ID），
  大表清空从秒级降到毫秒级；无 DROP 权限时自动回退到 DELETE + ALTER 方式
- **数据目录规范**：`db_config.py` 改用 `StarTools.get_data_dir()` 获取数据目录，
  符合 AstrBot 插件规范（路径不变，存量 config.db 继续使用）
- **cursor 资源管理**：aiosqlite 所有 cursor 统一改用 `async with` 管理，
  避免长期运行资源泄漏
- **add_group 副作用**：改用 SQLite UPSERT（`ON CONFLICT DO UPDATE`），
  重复添加群时 `enabled` 强制为 1 但 `created_at` 不被重置
- **toggle_group 竞态**：改用单条 `UPDATE ... SET enabled = 1 - enabled` 配合
  `rowcount` 判断，消除 SELECT-then-UPDATE 竞态
- **_resolve_group_id**：改为同步函数（内部无 await），调用处去掉 await
- **异常日志**：`on_group_message` 异常日志增加 `exc_info=True`，保留完整堆栈
- **清理退避**：`cleaner._cleanup_loop` 异常重试改为指数退避（60→120→300→600s），
  连续失败 5 次告警，避免数据库不可用时无限刷日志
- **challenge 上限**：`_purge_challenges` 增加 1000 条上限，超限返回 429
- **参数转换**：`request.query.get` 的 `type=int` 改为显式 `try/except int()`，
  转换失败回退默认值
- **docstring 修正**：`insert_chat_message` 的 `message_type` 注释修正为 `text/mixed`

## [0.2.0] - 2026-07-28

### Fixed

- 修复新版 AstrBot 下图片链接失效的问题：预处理阶段会将消息链中 `Image` 组件的 url/file 改写为本地临时路径，
  现改为从 OneBot 原始事件（`raw_message`）的图片消息段提取 QQ 下发的原始链接（`https://gchat.qpic.cn/...`），
  提取不到 http 链接时回退消息链；本地路径一律不入库
- 修复「清空所有数据」后自增 ID 不复位的问题：清空后对两张表执行 `ALTER TABLE ... AUTO_INCREMENT = 1`，
  新数据从 1 重新开始（MySQL 自增主键最小为 1，无法从 0 开始）
- 修复查询面板群号/QQ号被 `parseInt` 导致非数字输入匹配不到的问题，改为字符串原样透传

### Changed

- `chat_history` 与 `image_records` 两张表的 `group_id`、`sender_id` 列由 `BIGINT` 改为 `VARCHAR(32)`（文本格式）。
  升级时插件自动检测旧表结构并执行 `ALTER TABLE` 迁移，已有数字数据自动转为字符串，无需手动操作
- Web 查询接口的群号/QQ 号参数改为字符串传递

### Added

- `image_records` 表新增 `sender_name` 列，记录图片发送时的昵称（旧表升级时自动 `ADD COLUMN`）
- Web 管理后台「设置 → 数据维护」新增「清空所有数据」按钮：点击后弹出随机加减法验证题，
  答案正确才会清空 `chat_history` 与 `image_records` 全部数据；验证题由后端生成，一次性使用、5 分钟过期，
  防止误操作与穷举
- 查询面板新增「关键词」过滤，对消息内容与发送昵称做模糊匹配

## [0.1.0] - 2026-07-27

### Added

- 初始版本发布
- 自动监听 QQ 群消息并保存到 MySQL
- 文本消息存储到 `chat_history` 表
- 图片 URL 存储到 `image_records` 表
- 群白名单管理（aiosqlite 本地存储）
- ALL 模式支持（记录所有群）
- 图片表每天自动清理过期数据
- Web 管理后台（状态监控、群管理、统计、查询）
- 管理指令：/history_start、/history_stop、/history_status、/history_clean
- 数据库联合索引（时间/群号/QQ号）
