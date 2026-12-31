"""Deterministic generator for the frozen 0.9.1 recall evaluation dataset (R1).

Creates 12 disjoint engineering task families in a shared synthetic workspace
memory corpus: 6 families assigned exclusively to `dev` and 6 assigned
exclusively to `holdout`, preventing task-family leakage across splits.
"""

from __future__ import annotations

import json
import random
from datetime import date, timedelta
from pathlib import Path


SEED = 812
REF_DATE = date(2026, 12, 31)
GENERATOR_VERSION = "recall-fixture-v1"
OUT_DIR = Path(__file__).resolve().parent / "fixtures" / "recall"


# 12 disjoint project subsystems: 6 for dev, 6 for holdout.
# Each family has 4 canonical tasks spanning archive (>45d), earlier daily logs,
# and recent daily logs, plus a conflicting/revised decision and an open todo.
FAMILIES = [
    # ==================== DEV SPLIT (6 families) ====================
    {
        "split": "dev",
        "key": "export_timeout",
        "topic": "报表导出超时",
        "module_cn": "报表导出",
        "files": ["src/export/csv_exporter.py", "src/export/paginator.py"],
        "old_file": "src/export/legacy_dump.py",
        "test_file": "tests/test_export.py",
        "test_fn": "test_cursor_pagination_empty_export",
        "symbols": ["stream_csv_rows", "CursorPaginator", "build_export_query"],
        "commits": ["a1b2c3d", "e4f5a61"],
        "error_msg": "QueryTimeoutError: OFFSET 500000 扫描超时超过 30 秒",
        "old_decision": "导出接口暂用 OFFSET/LIMIT 分页，每次拉取 5000 行并在内存中拼接完整 CSV 字符串",
        "new_decision": "改用主键游标 CursorPaginator 流式写入临时文件，废止 OFFSET/LIMIT 全量内存拼接",
        "cause_detail": "大表翻到后半段时 OFFSET 导致全索引扫描且单次缓冲全部行触发超时",
        "fix_detail": "在 `src/export/csv_exporter.py` 和 `src/export/paginator.py` 实现 `CursorPaginator` 与 `stream_csv_rows` 流式输出，旧入口 `src/export/legacy_dump.py` -> `src/export/csv_exporter.py` 已替换",
        "verification": "运行 `tests/test_export.py::test_cursor_pagination_empty_export` 与 20 万行导出压测均通过，耗时从 34s 降至 1.8s",
        "open_todo": "补齐分页边界与空表表头导出的回归测试覆盖",
        "days_ago": [78, 42, 6, 2],
    },
    {
        "split": "dev",
        "key": "auth_oauth",
        "topic": "OAuth 令牌刷新",
        "module_cn": "认证登录",
        "files": ["src/auth/token_refresh.py", "src/auth/session_store.py"],
        "old_file": "src/auth/oauth_v1.py",
        "test_file": "tests/test_auth_refresh.py",
        "test_fn": "test_concurrent_refresh_singleflight",
        "symbols": ["refresh_access_token", "SessionRevoker", "rotate_refresh_jti"],
        "commits": ["b2c3d4e", "f5a6b72"],
        "error_msg": "InvalidGrantError: refresh_token reused across parallel requests",
        "old_decision": "移动端并发请求触发 401 时各自独立调用刷新端点，不加本地互斥锁",
        "new_decision": "在 `token_refresh.py` 引入按用户维度的 singleflight 并发合并与 15 秒旧令牌宽限窗口，取代独立刷新方案",
        "cause_detail": "前端并发发出多条过期请求同时轮换 refresh_token，首个请求吊销旧 jti 导致其余请求报 InvalidGrantError",
        "fix_detail": "在 `src/auth/token_refresh.py` 增加 `refresh_access_token` 并发合并并在 `src/auth/session_store.py` 的 `SessionRevoker` 记录宽限期，旧模块 `src/auth/oauth_v1.py` -> `src/auth/token_refresh.py`",
        "verification": "通过 `tests/test_auth_refresh.py::test_concurrent_refresh_singleflight` 32 并发刷新压测，零误登出",
        "open_todo": "补充令牌吊销后多设备推送下线事件的联调验证",
        "days_ago": [84, 39, 9, 3],
    },
    {
        "split": "dev",
        "key": "billing_invoice",
        "topic": "账单幂等扣款",
        "module_cn": "计费账单",
        "files": ["src/billing/ledger.py", "src/billing/invoice_pdf.py"],
        "old_file": "src/billing/charge_sync.py",
        "test_file": "tests/test_billing.py",
        "test_fn": "test_idempotent_charge_dedup",
        "symbols": ["post_ledger_entry", "IdempotencyGuard", "render_invoice_pdf"],
        "commits": ["c3d4e5f", "1a2b3c4"],
        "error_msg": "DuplicateChargeError: order_id 唯一约束冲突导致重复扣款告警",
        "old_decision": "扣款接口仅靠应用层内存字典在 60 秒内去重，不落库幂等键",
        "new_decision": "改为数据库 `(tenant_id, idempotency_key)` 联合唯一索引加 `IdempotencyGuard` 事务状态机，弃用内存字典去重",
        "cause_detail": "多副本部署下网关重试命中不同实例，内存去重字典不共享引发重复记账和唯一键冲突",
        "fix_detail": "在 `src/billing/ledger.py` 落地 `post_ledger_entry` 与 `IdempotencyGuard`，同步修复 `src/billing/invoice_pdf.py` 的 `render_invoice_pdf` 税率舍入，替换 `src/billing/charge_sync.py` -> `src/billing/ledger.py`",
        "verification": "`tests/test_billing.py::test_idempotent_charge_dedup` 与双副本重试演练全部通过",
        "open_todo": "核对跨币种退款冲正时的发票 PDF 负数汇总显示",
        "days_ago": [91, 48, 11, 4],
    },
    {
        "split": "dev",
        "key": "search_pipeline",
        "topic": "站内中文检索索引",
        "module_cn": "站内搜索",
        "files": ["src/search/indexer.py", "src/search/query_parser.py"],
        "old_file": "src/search/like_scan.py",
        "test_file": "tests/test_search.py",
        "test_fn": "test_trigram_fallback_short_cjk",
        "symbols": ["rebuild_search_catalog", "parse_boolean_query", "TrigramMatcher"],
        "commits": ["d4e5f61", "2b3c4d5"],
        "error_msg": "OperationalError: fts5 syntax error near '-' in query string",
        "old_decision": "站内搜索默认采用 LIKE 全表模糊匹配，认为万级文档无需倒排索引",
        "new_decision": "改为本地 FTS5 trigram 增量索引并在短词与异常时自动回退直读，放弃纯 LIKE 全表扫描",
        "cause_detail": "用户输入带短横线的参数名未加引号转义，被 FTS5 解析为 NOT 运算符导致语法异常",
        "fix_detail": "在 `src/search/query_parser.py` 的 `parse_boolean_query` 对查询词做双引号字面量转义，并在 `src/search/indexer.py` 实现 `rebuild_search_catalog` 原子替换",
        "verification": "`tests/test_search.py::test_trigram_fallback_short_cjk` 验证短横线、引号和 2 字中文均与直读一致",
        "open_todo": "为高亮片段补充跨行命中时的上下文窗口截断测试",
        "days_ago": [73, 35, 7, 1],
    },
    {
        "split": "dev",
        "key": "webhook_retry",
        "topic": "Webhook 退避重试",
        "module_cn": "事件回调",
        "files": ["src/notify/webhook.py", "src/notify/backoff.py"],
        "old_file": "src/notify/http_push.py",
        "test_file": "tests/test_webhook.py",
        "test_fn": "test_hmac_signature_and_jitter_backoff",
        "symbols": ["dispatch_webhook", "compute_jitter_delay", "verify_hmac_sha256"],
        "commits": ["e5f6a71", "3c4d5e6"],
        "error_msg": "WebhookDeliveryTimeout: 下游 502 风暴触发同步线程池耗尽",
        "old_decision": "回调失败采用固定 5 秒间隔同步重试 3 次，不做抖动与死信隔离",
        "new_decision": "改用指数退避加全抖动 `compute_jitter_delay` 与独立死信队列，废止固定 5 秒同步重试",
        "cause_detail": "合作方接口故障期间大量回调在同一秒同步重试形成惊群效应，占满工作线程",
        "fix_detail": "在 `src/notify/webhook.py` 重写 `dispatch_webhook` 与 `verify_hmac_sha256`，在 `src/notify/backoff.py` 实现 `compute_jitter_delay`，旧脚本 `src/notify/http_push.py` -> `src/notify/webhook.py`",
        "verification": "运行 `tests/test_webhook.py::test_hmac_signature_and_jitter_backoff` 与 502 故障注入测试通过",
        "open_todo": "补做死信队列人工重放接口的幂等签名校验测试",
        "days_ago": [67, 33, 10, 5],
    },
    {
        "split": "dev",
        "key": "cache_policy",
        "topic": "二级缓存淘汰预热",
        "module_cn": "商品缓存",
        "files": ["src/cache/lru_store.py", "src/cache/warmer.py"],
        "old_file": "src/cache/redis_only.py",
        "test_file": "tests/test_cache.py",
        "test_fn": "test_l1_lru_stampede_protection",
        "symbols": ["ShardedLRU", "warm_hot_catalog", "coalesce_cache_miss"],
        "commits": ["f6a7b81", "4d5e6f7"],
        "error_msg": "CacheStampedeAlert: 整点 TTL 同时过期导致数据库 CPU 飙升至 98%",
        "old_decision": "商品详情全部直连远程 Redis，统一设置 3600 秒固定 TTL 且不启本地缓存",
        "new_decision": "采用进程内 `ShardedLRU` 一级缓存配随机 TTL 抖动和回源防击穿，替代纯远程固定 TTL 策略",
        "cause_detail": "大促预热脚本批量写入相同过期时间，整点同时失效触发海量并发回源击穿数据库",
        "fix_detail": "在 `src/cache/lru_store.py` 实现 `ShardedLRU` 与 `coalesce_cache_miss`，在 `src/cache/warmer.py` 的 `warm_hot_catalog` 加入 ±15% TTL 随机抖动",
        "verification": "`tests/test_cache.py::test_l1_lru_stampede_protection` 模拟万级并发失效，DB 回源次数降至 1 次",
        "open_todo": "压测大促前缓存预热任务的内存水位上限与淘汰比率",
        "days_ago": [82, 41, 8, 2],
    },

    # ==================== HOLDOUT SPLIT (6 completely disjoint families) ====================
    {
        "split": "holdout",
        "key": "media_transcode",
        "topic": "视频切片转码队列",
        "module_cn": "音视频处理",
        "files": ["src/media/transcoder.py", "src/media/hls_muxer.py"],
        "old_file": "src/media/ffmpeg_batch.py",
        "test_file": "tests/test_transcode.py",
        "test_fn": "test_hls_segment_memory_cap",
        "symbols": ["run_transcode_job", "HlsSegmentMuxer", "probe_video_streams"],
        "commits": ["a7b8c91", "5e6f7a8"],
        "error_msg": "OOMKilled (exit 137): 4K 长视频转码进程占用内存突破 4GB 容器上限",
        "old_decision": "单个转码 worker 并行拉起 4 个 FFmpeg 进程并将切片先缓冲在内存 tmpfs 中",
        "new_decision": "改为单 worker 限流 1 路高码率转码、切片直写本地 NVMe 临时盘并限制滤镜缓冲帧数，替代 tmpfs 内存缓冲",
        "cause_detail": "4K 60fps 素材同时解码多路且切片暂存 tmpfs 计入 cgroup 内存，触发内核 OOMKilled 137",
        "fix_detail": "在 `src/media/transcoder.py` 改造 `run_transcode_job` 与 `probe_video_streams` 码率分级限流，在 `src/media/hls_muxer.py` 的 `HlsSegmentMuxer` 切回磁盘流式落盘，替换 `src/media/ffmpeg_batch.py` -> `src/media/transcoder.py`",
        "verification": "运行 `tests/test_transcode.py::test_hls_segment_memory_cap` 与 4K 样本测试，峰值内存稳定在 1.1GB",
        "open_todo": "补齐转码中断后按已生成 TS 分片断点续传的恢复测试",
        "days_ago": [88, 44, 9, 3],
    },
    {
        "split": "holdout",
        "key": "sync_conflict",
        "topic": "离线同步冲突合并",
        "module_cn": "端云同步",
        "files": ["src/sync/merge_engine.py", "src/sync/clock.py"],
        "old_file": "src/sync/lww_sync.py",
        "test_file": "tests/test_sync_merge.py",
        "test_fn": "test_vector_clock_three_way_merge",
        "symbols": ["merge_offline_delta", "VectorClock", "resolve_field_conflict"],
        "commits": ["b8c9d02", "6f7a8b9"],
        "error_msg": "SyncDataLossWarning: 离线客户端时钟慢 5 分钟导致新编辑被旧快照静默覆盖",
        "old_decision": "离线同步采用客户端墙钟时间戳 Last-Write-Wins（LWW）整条文档覆盖",
        "new_decision": "改用逻辑向量时钟 `VectorClock` 配合字段级三方合并并保留冲突副本，废除客户端墙钟 LWW 覆盖",
        "cause_detail": "部分笔记本系统时间漂移落后服务器数分钟，LWW 按本地时间戳误判新修改更旧从而静默丢数据",
        "fix_detail": "在 `src/sync/clock.py` 实现 `VectorClock`，在 `src/sync/merge_engine.py` 实现 `merge_offline_delta` 与 `resolve_field_conflict`，替换 `src/sync/lww_sync.py` -> `src/sync/merge_engine.py`",
        "verification": "`tests/test_sync_merge.py::test_vector_clock_three_way_merge` 模拟时钟倒拨与双端并发编辑，零数据丢失",
        "open_todo": "补充富文本列表块并发重排时的冲突标记展示测试",
        "days_ago": [79, 38, 7, 2],
    },
    {
        "split": "holdout",
        "key": "scheduler_cron",
        "topic": "定时任务防重入与夏令时漂移",
        "module_cn": "调度引擎",
        "files": ["src/scheduler/cron_runner.py", "src/scheduler/lease.py"],
        "old_file": "src/scheduler/simple_timer.py",
        "test_file": "tests/test_scheduler.py",
        "test_fn": "test_dst_transition_and_lease_fencing",
        "symbols": ["compute_next_fire_utc", "LeaseFencer", "dispatch_due_jobs"],
        "commits": ["c9d0e13", "7a8b9c0"],
        "error_msg": "DuplicateJobExecution: 夏令时回拨 02:30 导致日终结算任务连续触发两次",
        "old_decision": "定时表达式按宿主机本地时区计算下次触发点，且未给执行实例分配租约围栏令牌",
        "new_decision": "统一以 IANA 时区显式换算 UTC 触发槽并引入 `LeaseFencer` 单调令牌防重入，废除本地墙钟定时方案",
        "cause_detail": "北美夏令时秋季回拨使 02:30 出现两次，且旧节点 GC 暂停后租约过期未校验 fencing token 导致双跑",
        "fix_detail": "在 `src/scheduler/cron_runner.py` 实现 `compute_next_fire_utc` 与 `dispatch_due_jobs`，在 `src/scheduler/lease.py` 实现 `LeaseFencer`，旧模块 `src/scheduler/simple_timer.py` -> `src/scheduler/cron_runner.py`",
        "verification": "`tests/test_scheduler.py::test_dst_transition_and_lease_fencing` 覆盖春秋夏令时切换与脑裂续租场景通过",
        "open_todo": "增加跨年闰秒与多时区租户并存的调度边界回归用例",
        "days_ago": [95, 51, 12, 4],
    },
    {
        "split": "holdout",
        "key": "import_excel",
        "topic": "大表格流式导入编码异常",
        "module_cn": "数据导入",
        "files": ["src/ingest/xlsx_reader.py", "src/ingest/schema_check.py"],
        "old_file": "src/ingest/excel_loader.py",
        "test_file": "tests/test_ingest.py",
        "test_fn": "test_streaming_xlsx_gb18030_bom",
        "symbols": ["iter_sheet_rows", "SchemaValidator", "detect_csv_encoding"],
        "commits": ["d0e1f24", "8b9c0d1"],
        "error_msg": "UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb1 in GB18030 财务表",
        "old_decision": "导入服务先将整个工作簿全部加载到内存对象树，并假定 CSV 固定为 UTF-8 无 BOM",
        "new_decision": "改为只读流式 XML 解析 `iter_sheet_rows` 与 UTF-8-SIG/GB18030 自动探测，弃用整表内存加载",
        "cause_detail": "财务系统导出的历史表格含 GB18030 汉字与隐藏 BOM，且 80MB 工作簿整表载入引发内存暴涨",
        "fix_detail": "在 `src/ingest/xlsx_reader.py` 编写 `iter_sheet_rows` 与 `detect_csv_encoding`，在 `src/ingest/schema_check.py` 的 `SchemaValidator` 收集逐行错因，替换 `src/ingest/excel_loader.py` -> `src/ingest/xlsx_reader.py`",
        "verification": "`tests/test_ingest.py::test_streaming_xlsx_gb18030_bom` 验证 10 万行表格流式解析与生僻字无乱码",
        "open_todo": "完善合并单元格与公式求值缺失时的友好行号错误报告",
        "days_ago": [76, 36, 6, 1],
    },
    {
        "split": "holdout",
        "key": "metrics_otlp",
        "topic": "遥测指标采样与 OTLP 批上传",
        "module_cn": "可观测遥测",
        "files": ["src/telemetry/otlp_sink.py", "src/telemetry/sampler.py"],
        "old_file": "src/telemetry/statsd_push.py",
        "test_file": "tests/test_telemetry.py",
        "test_fn": "test_tail_sampling_preserves_error_traces",
        "symbols": ["OtlpBatchExporter", "TailErrorSampler", "flush_metric_ring"],
        "commits": ["e1f2a35", "9c0d1e2"],
        "error_msg": "TelemetryDropError: 同步逐条上报 OTLP 阻塞主请求链路并丢失慢查询链路",
        "old_decision": "按 5% 固定头部随机采样并在请求结束前同步发送每条追踪 span",
        "new_decision": "改用环形缓冲异步批上传 `OtlpBatchExporter` 与错误/慢链路 100% 保留的 `TailErrorSampler`，替代头部固定采样",
        "cause_detail": "头部 5% 采样丢弃了 95% 的偶发线上报错链路，且网络抖动时同步上报拖慢业务 P99 延迟",
        "fix_detail": "在 `src/telemetry/otlp_sink.py` 实现 `OtlpBatchExporter` 与 `flush_metric_ring`，在 `src/telemetry/sampler.py` 实现 `TailErrorSampler`，替换 `src/telemetry/statsd_push.py` -> `src/telemetry/otlp_sink.py`",
        "verification": "`tests/test_telemetry.py::test_tail_sampling_preserves_error_traces` 确认 100% 保留异常追踪且主链路零阻塞",
        "open_todo": "补充 OTLP 收集器不可达时环形缓冲溢出丢弃计数的告警单测",
        "days_ago": [86, 46, 10, 5],
    },
    {
        "split": "holdout",
        "key": "rbac_audit",
        "topic": "角色权限继承与审计日志签名",
        "module_cn": "权限审计",
        "files": ["src/security/rbac.py", "src/security/audit_log.py"],
        "old_file": "src/security/acl_flat.py",
        "test_file": "tests/test_rbac.py",
        "test_fn": "test_cycle_detection_and_hash_chain_audit",
        "symbols": ["evaluate_role_graph", "AuditChainWriter", "verify_audit_signature"],
        "commits": ["f2a3b46", "0d1e2f3"],
        "error_msg": "RecursionError: 角色继承图存在环路导致权限校验栈溢出",
        "old_decision": "采用扁平 ACL 列表维护权限，审计日志仅以纯文本追加不做防篡改链式签名",
        "new_decision": "升级为带环路检测的有向无环角色继承图 `evaluate_role_graph` 和 SHA-256 哈希链 `AuditChainWriter`，替代扁平 ACL 与明文日志",
        "cause_detail": "管理员误配 A->B->A 双向角色继承，递归展开未维护 visited 集合触发 RecursionError",
        "fix_detail": "在 `src/security/rbac.py` 修复 `evaluate_role_graph` 环路检测，在 `src/security/audit_log.py` 实现 `AuditChainWriter` 与 `verify_audit_signature`，旧表 `src/security/acl_flat.py` -> `src/security/rbac.py`",
        "verification": "`tests/test_rbac.py::test_cycle_detection_and_hash_chain_audit` 验证环路拦截与篡改单行审计可立即检出",
        "open_todo": "补做多租户角色继承缓存失效与批量审计验签工具测试",
        "days_ago": [92, 49, 8, 2],
    },
]


# Generic distractor tasks that share common engineering words (超时, 重试, 缓存, 迁移, 权限, 导入, 导出, 测试)
# without belonging to any target family — ensures lexical ranking & threshold are genuinely tested.
DISTRACTORS = [
    (60, "09:15 升级构建脚本与 CI 缓存目录", [
        "- 调整 GitHub Actions 依赖缓存路径，缩短常规测试准备耗时。",
        "- 涉及 `scripts/ci_cache.py`，未改动任何业务模块。",
    ]),
    (52, "14:20 清理历史静态资源图标", [
        "- 删除未使用的 SVG 图标并压缩文档截图体积。",
        "- 仅涉及 `docs/assets/` 目录，回归文档构建通过。",
    ]),
    (31, "11:10 统一日志格式化时间戳", [
        "- 将控制台调试日志统一为 ISO-8601 格式，便于本地排查。",
        "- 涉及 `src/common/logging_fmt.py`，不影响线上业务协议。",
    ]),
    (25, "16:45 补充开发者本地环境初始化说明", [
        "- 更新 `README.md` 中的 Python 虚拟环境与依赖安装提示。",
        "- 检查常规命令在 Windows 和 Linux 下的输出。",
    ]),
    (19, "10:05 压测网关健康检查端点", [
        "- 验证 `/healthz` 接口在高并发探活下的响应延迟与连接复用。",
        "- 涉及 `src/gateway/health.py`，未发现超时或重试异常。",
    ]),
    (15, "17:30 整理季度依赖版本安全清单", [
        "- 复核标准库与开发工具版本兼容性，更新 `pyproject.toml` 注释。",
        "- 本轮无功能变更，仅记录常规例行检查结果。",
    ]),
    (13, "13:50 优化本地测试夹具生成耗时", [
        "- 在 `tests/helpers/factory.py` 中复用临时目录初始化逻辑。",
        "- 单测总时长缩短 12%，断言保持不变。",
    ]),
    (4, "18:00 核对发布分支命名与标签规范", [
        "- 约定日常开发使用 `release/<version>`，正式发布后快进合并 `main`。",
        "- 仅文档与流程约定，未修改核心代码。",
    ]),
]


UNANSWERABLE_DEV = [
    ("u_dev_01", "上次 Kubernetes Helm Chart 升级回滚的原因是什么"),
    ("u_dev_02", "GraphQL 订阅断连自动重连机制在哪个文件实现"),
    ("u_dev_03", "继续上次的 WebRTC 音视频信令打洞修复"),
    ("u_dev_04", "PostgreSQL 逻辑复制槽积压告警是如何排查的"),
    ("u_dev_05", "导出模块的 gRPC 流式压缩在哪里配置"),
    ("u_dev_06", "OAuth 模块为什么放弃 SAML 2.0 联邦单点登录"),
    ("u_dev_07", "支付网关对接 Stripe Webhook 退款争议的代码位置"),
    ("u_dev_08", "Elasticsearch 分片重平衡慢是因为什么"),
    ("u_dev_09", "继续优化前端 React 虚拟滚动表格白屏问题"),
    ("u_dev_10", "Kafka 消费者组再平衡风暴的根因和修复方案"),
    ("u_dev_11", "缓存层为什么没有选用 Memcached 一致性哈希"),
    ("u_dev_12", "移动端 iOS SwiftUI 深色模式闪屏在哪个提交修复"),
    ("u_dev_13", "账单系统对接区块链智能合约清算的决策记录"),
    ("u_dev_14", "Nginx Ingress TLS 1.3 零往返握手配置冲突怎么解决的"),
    ("u_dev_15", "站内搜索接入 BERT 向量重排模型的评估结论"),
    ("u_dev_16", "接着做 Terraform AWS RDS 多可用区故障切换演练"),
    ("u_dev_17", "Docker Buildx ARM64 交叉编译报错怎么定位的"),
    ("u_dev_18", "Webhook 队列切换到 RabbitMQ 延迟插件的改造记录"),
]

UNANSWERABLE_HOLDOUT = [
    ("u_hold_01", "上次 Envoy 服务网格熔断器误触发的原因"),
    ("u_hold_02", "继续做 ClickHouse 物化视图冷热分层存储迁移"),
    ("u_hold_03", "Android Kotlin 协程泄漏是在哪个文件定位到的"),
    ("u_hold_04", "视频转码集群启用 NVIDIA NVENC 硬件加速卡的选型决策"),
    ("u_hold_05", "离线同步接入 Automerge CRDT Rust WASM 模块的进展"),
    ("u_hold_06", "定时调度器迁移到 Temporal 工作流引擎的方案对比"),
    ("u_hold_07", "表格导入支持 Apache Parquet 列式压缩的代码入口"),
    ("u_hold_08", "Prometheus Alertmanager 静默规则误屏蔽告警怎么修的"),
    ("u_hold_09", "零信任 SPIFFE/SPIRE 双向证书轮换报错原因"),
    ("u_hold_10", "继续上次的 Flutter 离线地图瓦片渲染卡顿优化"),
    ("u_hold_11", "MySQL InnoDB 间隙锁死锁日志在哪里分析的"),
    ("u_hold_12", "遥测系统接入 Jaeger Cassandra 存储后端的配置变更"),
    ("u_hold_13", "权限系统改为 OPA Rego 策略引擎的迁移计划"),
    ("u_hold_14", "继续完成 DNSSEC 密钥轮换自动化脚本测试"),
    ("u_hold_15", "CDN 边缘计算 Cloudflare Workers 缓存穿透排查"),
    ("u_hold_16", "Rust Tokio 异步任务饥饿导致心跳超时怎么解决的"),
    ("u_hold_17", "机器学习特征仓库 Feast 在线推理延迟优化记录"),
    ("u_hold_18", "Windows 注册表安装驱动签名校验失败的根因"),
]


def _task_anchor(source: str, heading: str) -> dict:
    return {"source": source, "heading": heading}


def _build_corpus_and_questions():
    rng = random.Random(SEED)
    files_by_rel: dict[str, list[str]] = {}
    memory_summary_lines = [
        "# 项目长期笔记",
        "",
        "## 核心模块与当前架构约定",
        "",
    ]

    questions_dev = []
    questions_holdout = []

    def add_entry(rel_path: str, block: str):
        files_by_rel.setdefault(rel_path, []).append(block)

    for fam in FAMILIES:
        d_arch_dec, d_cause, d_fix, d_conflict = [REF_DATE - timedelta(days=d) for d in fam["days_ago"]]
        src_dec = f"archive/{d_arch_dec.isoformat()}.md"
        src_cause = f"archive/{d_cause.isoformat()}.md"
        src_fix = f"{d_fix.isoformat()}.md"
        src_conf = f"{d_conflict.isoformat()}.md"

        # Task 1 (archived): Initial architecture decision (later superseded)
        h_dec = f"## 10:15 确立{fam['topic']}初期方案"
        b_dec = "\n".join([
            h_dec,
            "",
            f"- 所属模块：{fam['module_cn']}，初期入口位于 `{fam['old_file']}`。",
            f"- 初期决策：{fam['old_decision']}。",
            f"- 关联提交 `{fam['commits'][0]}`，先满足小流量上线需求。",
        ])
        add_entry(src_dec, b_dec)

        # Task 2 (archived): Root cause & error location investigation
        h_cause = f"## 15:40 排查{fam['topic']}线上异常与根因"
        b_cause = "\n".join([
            h_cause,
            "",
            f"- 报错现象：`{fam['error_msg']}`。",
            f"- 根因定位：{fam['cause_detail']}。",
            f"- 初步检查 `{fam['files'][0]}` 与 `{fam['old_file']}`，确认需重构原有实现。",
            f"- 待办：在 `{fam['files'][0]}` 落地重构并补充自动化测试。",
        ])
        add_entry(src_cause, b_cause)

        # Task 3 (recent daily): Implementation, code clues, verification, and open todo
        h_fix = f"## 14:20 修复{fam['topic']}并补充核心实现"
        b_fix = "\n".join([
            h_fix,
            "",
            f"- {fam['fix_detail']}。",
            f"- 核心符号：`{fam['symbols'][0]}`、`{fam['symbols'][1]}`、`{fam['symbols'][2]}`，提交 `{fam['commits'][1]}`。",
            f"- 验证结果：{fam['verification']}。",
            f"- 已完成：在 `{fam['files'][0]}` 落地重构并补充自动化测试。",
            f"- 待办：{fam['open_todo']}。",
        ])
        add_entry(src_fix, b_fix)

        # Task 4 (recent daily): Revised decision superseding Task 1
        h_conf = f"## 16:50 更新{fam['topic']}架构决策（替代旧方案）"
        b_conf = "\n".join([
            h_conf,
            "",
            f"- 修订原因：此前 `{d_arch_dec.isoformat()}` 确立的旧方案（{fam['old_decision']}）在大规模场景下失效。",
            f"- 当前决策：{fam['new_decision']}。",
            f"- 影响文件：`{fam['files'][0]}`、`{fam['files'][1]}`；已同步记录至 `MEMORY.md`。",
        ])
        add_entry(src_conf, b_conf)

        # Also add a short stable note into MEMORY.md for this subsystem
        memory_summary_lines.append(
            f"- {fam['module_cn']}（{fam['topic']}）：{fam['new_decision']}；核心文件 `{fam['files'][0]}`、`{fam['files'][1]}`。"
        )

        # Build 18 answerable questions for this family (3 per each of the 6 categories!)
        t_dec = _task_anchor(src_dec, h_dec)
        t_cause = _task_anchor(src_cause, h_cause)
        t_fix = _task_anchor(src_fix, h_fix)
        t_conf = _task_anchor(src_conf, h_conf)
        t_mem = _task_anchor("MEMORY.md", "## 核心模块与当前架构约定")

        f0, f1 = fam["files"]
        s0, s1, s2 = fam["symbols"]
        key = fam["key"]
        q_list = [
            # 1. continuation (3)
            {
                "id": f"{key}_cont_1",
                "split": fam["split"],
                "family": key,
                "category": "continuation",
                "query": f"继续上次的{fam['topic']}修复，还剩什么待办",
                "file_filter": None,
                "expected_tasks": [t_fix],
                "acceptable_targets": [[t_fix]],
                "stale_distractors": [t_dec],
                "unanswerable": False,
            },
            {
                "id": f"{key}_cont_2",
                "split": fam["split"],
                "family": key,
                "category": "continuation",
                "query": f"接着做{fam['module_cn']}尚未完成的测试收尾",
                "file_filter": f0,
                "expected_tasks": [t_fix],
                "acceptable_targets": [[t_fix]],
                "stale_distractors": [t_dec],
                "unanswerable": False,
            },
            {
                "id": f"{key}_cont_3",
                "split": fam["split"],
                "family": key,
                "category": "continuation",
                "query": f"上次{fam['topic']}已经验证了哪些用例，下一步做什么",
                "file_filter": None,
                "expected_tasks": [t_fix],
                "acceptable_targets": [[t_fix]],
                "stale_distractors": [t_dec],
                "unanswerable": False,
            },
            # 2. cause (3)
            {
                "id": f"{key}_cause_1",
                "split": fam["split"],
                "family": key,
                "category": "cause",
                "query": f"上次{fam['topic']}线上异常的根因是什么",
                "file_filter": None,
                "expected_tasks": [t_cause],
                "acceptable_targets": [[t_cause]],
                "stale_distractors": [],
                "unanswerable": False,
            },
            {
                "id": f"{key}_cause_2",
                "split": fam["split"],
                "family": key,
                "category": "cause",
                "query": f"为什么{fam['module_cn']}之前会出现 {fam['error_msg'].split(':')[0]}",
                "file_filter": None,
                "expected_tasks": [t_cause],
                "acceptable_targets": [[t_cause]],
                "stale_distractors": [],
                "unanswerable": False,
            },
            {
                "id": f"{key}_cause_3",
                "split": fam["split"],
                "family": key,
                "category": "cause",
                "query": f"{fam['topic']}当时排查出来是怎么回事",
                "file_filter": None,
                "expected_tasks": [t_cause],
                "acceptable_targets": [[t_cause, t_conf]],
                "stale_distractors": [],
                "unanswerable": False,
            },
            # 3. decision (3)
            {
                "id": f"{key}_dec_1",
                "split": fam["split"],
                "family": key,
                "category": "decision",
                "query": f"{fam['topic']}最终确定的架构方案是什么",
                "file_filter": None,
                "expected_tasks": [t_conf],
                "acceptable_targets": [[t_conf, t_mem]],
                "stale_distractors": [t_dec],
                "unanswerable": False,
            },
            {
                "id": f"{key}_dec_2",
                "split": fam["split"],
                "family": key,
                "category": "decision",
                "query": f"为什么{fam['module_cn']}改用了 {s1}",
                "file_filter": None,
                "expected_tasks": [t_conf],
                "acceptable_targets": [[t_conf, t_fix]],
                "stale_distractors": [t_dec],
                "unanswerable": False,
            },
            {
                "id": f"{key}_dec_3",
                "split": fam["split"],
                "family": key,
                "category": "decision",
                "query": f"{fam['topic']}最新的技术选型约定",
                "file_filter": None,
                "expected_tasks": [t_conf],
                "acceptable_targets": [[t_conf, t_mem]],
                "stale_distractors": [t_dec],
                "unanswerable": False,
            },
            # 4. error_location (3)
            {
                "id": f"{key}_err_1",
                "split": fam["split"],
                "family": key,
                "category": "error_location",
                "query": f"{fam['error_msg'].split(':')[0]} 报错记录在哪里",
                "file_filter": None,
                "expected_tasks": [t_cause],
                "acceptable_targets": [[t_cause]],
                "stale_distractors": [],
                "unanswerable": False,
            },
            {
                "id": f"{key}_err_2",
                "split": fam["split"],
                "family": key,
                "category": "error_location",
                "query": f"哪条记录提到了 {fam['test_fn']} 验证通过",
                "file_filter": None,
                "expected_tasks": [t_fix],
                "acceptable_targets": [[t_fix]],
                "stale_distractors": [],
                "unanswerable": False,
            },
            {
                "id": f"{key}_err_3",
                "split": fam["split"],
                "family": key,
                "category": "error_location",
                "query": f"提交 {fam['commits'][1]} 修复了什么问题",
                "file_filter": None,
                "expected_tasks": [t_fix],
                "acceptable_targets": [[t_fix]],
                "stale_distractors": [],
                "unanswerable": False,
            },
            # 5. file_location (3)
            {
                "id": f"{key}_file_1",
                "split": fam["split"],
                "family": key,
                "category": "file_location",
                "query": f"{s0} 和 {s2} 在哪个文件里修改过",
                "file_filter": None,
                "expected_tasks": [t_fix],
                "acceptable_targets": [[t_fix]],
                "stale_distractors": [],
                "unanswerable": False,
            },
            {
                "id": f"{key}_file_2",
                "split": fam["split"],
                "family": key,
                "category": "file_location",
                "query": f"{fam['topic']}涉及哪些代码文件和测试文件",
                "file_filter": f1,
                "expected_tasks": [t_fix],
                "acceptable_targets": [[t_fix, t_conf]],
                "stale_distractors": [],
                "unanswerable": False,
            },
            {
                "id": f"{key}_file_3",
                "split": fam["split"],
                "family": key,
                "category": "file_location",
                "query": f"旧文件 {fam['old_file']} 被替换到了哪里",
                "file_filter": None,
                "expected_tasks": [t_fix],
                "acceptable_targets": [[t_fix]],
                "stale_distractors": [],
                "unanswerable": False,
            },
            # 6. decision_conflict (3) — requires retrieving BOTH/revised context for old vs new decision!
            {
                "id": f"{key}_conf_1",
                "split": fam["split"],
                "family": key,
                "category": "decision_conflict",
                "query": f"{fam['topic']}的旧方案和新方案有什么冲突，现在以哪个为准",
                "file_filter": None,
                "expected_tasks": [t_conf, t_dec],
                "acceptable_targets": [[t_conf], [t_dec]],
                "stale_distractors": [],
                "unanswerable": False,
            },
            {
                "id": f"{key}_conf_2",
                "split": fam["split"],
                "family": key,
                "category": "decision_conflict",
                "query": f"之前{fam['module_cn']}是不是改过初期方案，为什么替代旧方案",
                "file_filter": None,
                "expected_tasks": [t_conf, t_dec],
                "acceptable_targets": [[t_conf], [t_dec]],
                "stale_distractors": [],
                "unanswerable": False,
            },
            {
                "id": f"{key}_conf_3",
                "split": fam["split"],
                "family": key,
                "category": "decision_conflict",
                "query": f"{fam['topic']}从初期方案到替代方案的决策演变",
                "file_filter": None,
                "expected_tasks": [t_conf, t_dec],
                "acceptable_targets": [[t_conf], [t_dec]],
                "stale_distractors": [],
                "unanswerable": False,
            },
        ]
        if fam["split"] == "dev":
            questions_dev.extend(q_list)
        else:
            questions_holdout.extend(q_list)

    # Add generic distractors
    for days_ago, heading, body_lines in DISTRACTORS:
        d = REF_DATE - timedelta(days=days_ago)
        rel = f"archive/{d.isoformat()}.md" if days_ago > 30 else f"{d.isoformat()}.md"
        add_entry(rel, "\n".join([f"## {heading}", "", *body_lines]))

    # Add a fenced-code example in a recent log to ensure fenced headings/comments don't pollute tasks
    fenced_day = (REF_DATE - timedelta(days=14)).isoformat()
    add_entry(
        f"{fenced_day}.md",
        "\n".join([
            "## 11:00 补充日志格式示例文档",
            "",
            "- 在 `docs/examples.md` 展示标准草稿写法，围栏内标题不作为真实任务：",
            "```markdown",
            "## 09:00 虚假示例任务（不应召回）",
            "- 涉及 `src/fake/not_real.py` 与 `FakeSymbol`。",
            "```",
        ]),
    )

    # Add unanswerable questions
    for qid, qtext in UNANSWERABLE_DEV:
        questions_dev.append({
            "id": qid,
            "split": "dev",
            "family": "unanswerable",
            "category": "unanswerable",
            "query": qtext,
            "file_filter": None,
            "expected_tasks": [],
            "acceptable_targets": [],
            "stale_distractors": [],
            "unanswerable": True,
        })
    for qid, qtext in UNANSWERABLE_HOLDOUT:
        questions_holdout.append({
            "id": qid,
            "split": "holdout",
            "family": "unanswerable",
            "category": "unanswerable",
            "query": qtext,
            "file_filter": None,
            "expected_tasks": [],
            "acceptable_targets": [],
            "stale_distractors": [],
            "unanswerable": True,
        })

    # Deterministic shuffle of question order inside each split
    rng.shuffle(questions_dev)
    rng.shuffle(questions_holdout)

    # Assemble Markdown files cleanly
    files_by_rel["MEMORY.md"] = ["\n".join(memory_summary_lines)]
    rendered_files = {
        rel: "\n\n".join(blocks).rstrip() + "\n"
        for rel, blocks in sorted(files_by_rel.items())
    }
    return rendered_files, questions_dev, questions_holdout


def write_fixtures(out_dir: Path = OUT_DIR):
    mem_dir = out_dir / "memory"
    if mem_dir.exists():
        import shutil
        shutil.rmtree(mem_dir)
    mem_dir.mkdir(parents=True, exist_ok=True)

    rendered_files, q_dev, q_holdout = _build_corpus_and_questions()
    for rel, content in rendered_files.items():
        target = mem_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")

    (out_dir / "dev.json").write_text(
        json.dumps(q_dev, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    (out_dir / "holdout.json").write_text(
        json.dumps(q_holdout, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )

    dev_families = sorted({f["key"] for f in FAMILIES if f["split"] == "dev"})
    holdout_families = sorted({f["key"] for f in FAMILIES if f["split"] == "holdout"})
    assert set(dev_families).isdisjoint(holdout_families)

    manifest = {
        "generator_version": GENERATOR_VERSION,
        "seed": SEED,
        "ref_date": REF_DATE.isoformat(),
        "corpus_files": len(rendered_files),
        "dev_families": dev_families,
        "holdout_families": holdout_families,
        "counts": {
            "dev_answerable": sum(1 for q in q_dev if not q["unanswerable"]),
            "dev_unanswerable": sum(1 for q in q_dev if q["unanswerable"]),
            "holdout_answerable": sum(1 for q in q_holdout if not q["unanswerable"]),
            "holdout_unanswerable": sum(1 for q in q_holdout if q["unanswerable"]),
        },
        "categories": sorted({q["category"] for q in q_dev + q_holdout if not q["unanswerable"]}),
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return manifest


if __name__ == "__main__":
    info = write_fixtures()
    print(json.dumps(info, ensure_ascii=False, indent=2))
