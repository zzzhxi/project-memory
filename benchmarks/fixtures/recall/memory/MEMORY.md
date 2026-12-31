# 项目长期笔记

## 核心模块与当前架构约定

- 报表导出（报表导出超时）：改用主键游标 CursorPaginator 流式写入临时文件，废止 OFFSET/LIMIT 全量内存拼接；核心文件 `src/export/csv_exporter.py`、`src/export/paginator.py`。
- 认证登录（OAuth 令牌刷新）：在 `token_refresh.py` 引入按用户维度的 singleflight 并发合并与 15 秒旧令牌宽限窗口，取代独立刷新方案；核心文件 `src/auth/token_refresh.py`、`src/auth/session_store.py`。
- 计费账单（账单幂等扣款）：改为数据库 `(tenant_id, idempotency_key)` 联合唯一索引加 `IdempotencyGuard` 事务状态机，弃用内存字典去重；核心文件 `src/billing/ledger.py`、`src/billing/invoice_pdf.py`。
- 站内搜索（站内中文检索索引）：改为本地 FTS5 trigram 增量索引并在短词与异常时自动回退直读，放弃纯 LIKE 全表扫描；核心文件 `src/search/indexer.py`、`src/search/query_parser.py`。
- 事件回调（Webhook 退避重试）：改用指数退避加全抖动 `compute_jitter_delay` 与独立死信队列，废止固定 5 秒同步重试；核心文件 `src/notify/webhook.py`、`src/notify/backoff.py`。
- 商品缓存（二级缓存淘汰预热）：采用进程内 `ShardedLRU` 一级缓存配随机 TTL 抖动和回源防击穿，替代纯远程固定 TTL 策略；核心文件 `src/cache/lru_store.py`、`src/cache/warmer.py`。
- 音视频处理（视频切片转码队列）：改为单 worker 限流 1 路高码率转码、切片直写本地 NVMe 临时盘并限制滤镜缓冲帧数，替代 tmpfs 内存缓冲；核心文件 `src/media/transcoder.py`、`src/media/hls_muxer.py`。
- 端云同步（离线同步冲突合并）：改用逻辑向量时钟 `VectorClock` 配合字段级三方合并并保留冲突副本，废除客户端墙钟 LWW 覆盖；核心文件 `src/sync/merge_engine.py`、`src/sync/clock.py`。
- 调度引擎（定时任务防重入与夏令时漂移）：统一以 IANA 时区显式换算 UTC 触发槽并引入 `LeaseFencer` 单调令牌防重入，废除本地墙钟定时方案；核心文件 `src/scheduler/cron_runner.py`、`src/scheduler/lease.py`。
- 数据导入（大表格流式导入编码异常）：改为只读流式 XML 解析 `iter_sheet_rows` 与 UTF-8-SIG/GB18030 自动探测，弃用整表内存加载；核心文件 `src/ingest/xlsx_reader.py`、`src/ingest/schema_check.py`。
- 可观测遥测（遥测指标采样与 OTLP 批上传）：改用环形缓冲异步批上传 `OtlpBatchExporter` 与错误/慢链路 100% 保留的 `TailErrorSampler`，替代头部固定采样；核心文件 `src/telemetry/otlp_sink.py`、`src/telemetry/sampler.py`。
- 权限审计（角色权限继承与审计日志签名）：升级为带环路检测的有向无环角色继承图 `evaluate_role_graph` 和 SHA-256 哈希链 `AuditChainWriter`，替代扁平 ACL 与明文日志；核心文件 `src/security/rbac.py`、`src/security/audit_log.py`。
