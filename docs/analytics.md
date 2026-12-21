# M2 埋点漏斗（B 线）说明

## 事件协议 `POST /api/v1/events`

- 请求体 JSON ≤ 16KB（超限 413），非法 JSON / 核心字段不合法 400，限流 429（默认 120 次/分钟/IP）。
- 其余情况一律 `202 {"ok": true}`；被白名单过滤/忽略的事件返回 `{"ok": true, "ignored": true}`，不落库。
- 事件名白名单（落库值）：`visit`、`upload_start`、`upload_success`、`report_done`、`unlock`、`paywall_view`、`report_view`、`checkout_start`、`error`。
  - `upload_success` / `report_done` / `unlock` 仅由服务端写入；客户端上报这些名字会被忽略（`ignored: true`）。
  - 旧客户端事件名自动映射：`web_open/app_launch/page_view/install → visit`，`upload/upload_submit/files_picked → upload_start`，`paywall/unlock_click/report_view_locked → paywall_view`，`report/report_open/report_view_unlocked → report_view`，`pay/checkout → checkout_start`，`redeem_success` 忽略。
- 可选字段：`event_id`（`[A-Za-z0-9:_-]{8,64}`，缺省服务端生成 `evt_<hex>`；重复幂等）、`anon_id` / 旧 `client_id`（`[A-Za-z0-9_-]{16,64}`，非法置空）、`session_id`（同规则）、`page_path` / 旧 `path`（去 query/hash，敏感片段置空）、`referrer`（仅 scheme://host）、`utm_source/utm_medium/utm_campaign/utm_term/utm_content`（白名单字符，顶层优先于旧嵌套 `utm` 对象，非法置空）、`occurred_at` / 旧 `ts`（ISO 或 epoch 秒/毫秒，非法 400）、`job_id` / `track_id`（≤32 字符字符串，否则 400）、`props`。
- `props`：最多 10 个键、序列化 ≤ 1024 字节、仅标量值、字符串 ≤ 200 字符，否则 400；落库按白名单归一化（`scenario/file_type/size_kb/mock/channel/result/error_code/step/variant/page/scene/from`），未知/敏感键静默丢弃。`filename/job_id/user_id/token/content` 等永不入库。
- 来源 `source` 仅由服务端推导（`web/extension/miniprogram/server/legacy/unknown`，客户端传入的 `source` 被忽略）：`Origin` 为扩展协议→`extension`；`Origin` 命中 `CORS_ORIGINS` 或同源→`web`；无 `Origin` 且 `X-CG-Client: miniprogram`→`miniprogram`；关联旧任务且无客户端来源时回退任务来源（仅白名单 `web/extension/miniprogram`），否则 `unknown`。
- 任务关联：`job_id`（原任务 ID）或 `track_id`（Job 响应新增的随机 128bit 关联键）仅在任务存在且（匿名任务或请求者 token 与任务归属一致）时关联到 `job_ref = Job.analytics_id`；否则静默按匿名事件处理，不返回 400/403，避免枚举。旧客户端 `Authorization` 仅用于归属校验，不落库。
- 隐私：事件表不写入原始 `job_id`、`user_id`、IP、token、合同文本或文件名；`user_id/job_id` 历史列保留但恒为 NULL。
- 服务端权威事件：建任务成功写 `upload_success`、流水线报告落库写 `report_done`、兑换/mock 支付解锁写 `unlock`；固定 `event_id = srv:<name>:<track_id>` 幂等，写入异常隔离不影响主业务。

## 管理员查询（`X-Admin-Token`，默认 60 次/分钟）

- 管理员查询均要求 `X-Admin-Token`，响应带 `Cache-Control: no-store`，并写入脱敏审计表 `analytics_audit_logs`（仅动作、查询参数、口令 sha256 摘要前 16 位，不存明文口令/IP）；审计按 `AUDIT_RETENTION_DAYS`（默认 180 天）清理。
- `GET /api/v1/admin/analytics/funnel?date_from=&date_to=&window_days=7&daily=1&source=&utm_source=&utm_medium=&utm_campaign=`
  - 区间 ≤180 天；漏斗步骤 `visit → upload_start → upload_success → report_done → paywall_view → unlock`，按匿名用户单调时间窗（`visit` 起 `window_days` 天内）计算；返回每步 `users/raw_users/conversion_from_visit/conversion_from_prev`。
  - `daily=1` 按首次 `visit` 日期分日队列。
- `GET /api/v1/admin/analytics/summary?...`：`total_events`、`unique_users`、`by_name`、`by_source`、`top_utm`（前 10）。任一桶小样本被抑制时顶层总计置空并标 `totals_suppressed:true`；`suppressed_users` 为去重用户数。
- K 抑制：首访 cohort 或任一后续步骤人数落在 `(0, K)` 时整组抑制；按日查询任一日被抑制时整体漏斗也置空，避免差集反推。
- 小样本抑制：`0 < users < ANALYTICS_MIN_COHORT_SIZE`（默认 5）的单元置 `users/events=null` 并标 `suppressed:true`，同时返回 `suppressed_cells` / `suppressed_visit_users`（summary 为 `suppressed_users`）；`0` 人单元不抑制。
- 未配置 `ADMIN_TOKEN` 返回 503，口令错误 401，参数错误 400。

## 配置项（范围自检，生产启动失败/开发告警）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `EVENT_RETENTION_DAYS` | 180 | Event 留存天数（1..3650） |
| `AUDIT_RETENTION_DAYS` | 180 | 预留 A 线审计留存（1..3650） |
| `ANALYTICS_MIN_COHORT_SIZE` | 5 | 最小队列样本（0..1000；0 关闭抑制并产生告警） |
| `ANALYTICS_FUNNEL_WINDOW_DAYS` | 7 | 漏斗默认窗口（1..30） |
| `ANALYTICS_ANON_ROTATE_DAYS` | 180 | 匿名 ID 轮换提示（1..3650） |
| `EVENTS_MAX_BODY_BYTES` | 16384 | 事件请求体上限（1024..65536） |
| `EVENT_CLEANUP_BATCH_SIZE` | 500 | 事件清理批大小（1..5000） |
| `RATE_LIMIT_ADMIN_PER_MINUTE` | 60 | 管理端限流（1..1000） |

## 迁移与回滚（SQLite/PostgreSQL）

- 迁移在 `db.init_db()` 中幂等执行：`events` 新增可空列 `event_id/source/anon_id/session_id/job_ref/occurred_at/page_path/referrer/utm_term/utm_content`；`jobs` 新增可空列 `analytics_id/anon_id/session_id`；创建索引（`event_id` 唯一、`jobs.analytics_id` 唯一等）；回填历史任务 `analytics_id`（随机 128bit）。
- 历史事件最小化：仅首次迁移执行一次（`schema_migrations` 标记 `m2_analytics_events_scrub`），清空历史事件 `props/user_id/job_id/utm_*`，仅保留 `id/name/created_at`；不可逆，重复启动不会误删 M2 新事件。
- 留存清理：`cleanup_expired_events` 按 `created_at < now - EVENT_RETENTION_DAYS` 分批删除，幂等；已接入 API 生命周期后台线程与 worker 启动/周期清理，与 `cleanup_expired`（过期任务/文件）相互隔离、互不影响。
- 回滚：代码回退到 M1 后新增可空列/索引不影响旧代码读写；已最小化的历史事件数据不可恢复（如需保留应在迁移前备份）。生产迁移前按 `deploy/backup.sh` 备份。

## 工具

```bash
ADMIN_TOKEN=... python tools/analytics_report.py funnel --from 2026-12-01 --to 2026-12-07 --daily
ADMIN_TOKEN=... python tools/analytics_report.py summary --from 2026-12-01 --to 2026-12-07
```

## 与 A 线集成点

- 新文件：`app/services/analytics.py`、`app/analytics_routes.py`、`tools/_admin_client.py`、`tools/analytics_report.py`、`tests/test_m2_analytics.py`。
- 共享文件最小改动：`app/models.py`（Event 可空新列、Job 关联列）、`app/db.py`（`_run_analytics_migrations` 挂到 `init_db` 末尾）、`app/config.py`（新增配置与范围自检）、`app/main.py`（引入 analytics 服务/路由、CORS 显式头、`admin` 限流桶、移除旧 `/events` 路由、任务响应 `track_id`、服务端事件 hook）、`app/services/pipeline.py`（`report_done` hook、`cleanup_events`）、`app/worker.py`（清理调用）。
- 若 A 线也新增 `tools/_admin_client.py`，以本文件为只读 HTTP 客户端基线合并即可；A 线 admin 路由可继续使用 `app.main._require_admin` 风格或复用 `analytics_routes._require_admin`。
