# contract-guard（合同避坑审查 · 后端）

个人合同/协议避坑审查 MVP 后端：上传合同 PDF/图片 → 解析（PyMuPDF 文本层 / RapidOCR / 可选 VLM）→ 条款切分 → 规则库 + 大模型逐条审查 → 风险清单（高/中/低 + 页码 + 原文摘录 `quote` + 理由 + 建议改法）→ 免费看最高风险 1 条、其余锁定 → 兑换码/模拟支付解锁完整报告 → 一键删除。

> 报告页脚固定为「辅助参考，不构成法律意见」；模型/规则结果仅供参考。

技术栈：Python 3.11 + FastAPI + SQLAlchemy 2 + PostgreSQL（本地默认 SQLite）+ 数据库任务表轮询 worker（无额外队列）。

## 目录结构

```
app/
  main.py             FastAPI 路由（健康检查、鉴权/配对/微信登录、任务、解锁、删除、导出、埋点、管理端）
  admin_auth.py       管理端 X-Admin-Token 校验（常量时间比较；未配置 503 / 错误 401 同文案）
  config.py           环境变量配置（.env）
  db.py / models.py   SQLAlchemy 引擎与会话、表结构（users/jobs/reports/entitlements/redeem_codes/...）
  normalize.py        文本归一化（去空白、NFKC、小写）与 quote 校验/回退映射
  parse.py            PDF 文本层 → RapidOCR（CPU）→ 可选 VLM 兜底；按页输出 PageText
  split.py            条款切分（带页码）
  rules/
    engine.py         规则加载、场景识别、正则匹配、否定语境排除
    rules.json        规则库（当前 69 条，M2 评测集与评测脚本见 `tools/eval_rules.py`、`tests/eval/dev_cases.jsonl`）
  services/
    review.py         OpenAI 兼容 LLM 调用（DeepSeek 默认；无 key 自动降级）
    pipeline.py       流水线：解析→切分→规则→模型→引用校验(重试一次)→合并去重→报告落库→清理
  worker.py           独立 worker 进程（轮询 jobs 表，原子抢占任务）
  static/             可选静态目录（H5 前端也可由独立仓库/ Caddy 提供）
tools/redeem_admin.py 管理 CLI（发码/列表/作废/CSV 导出/统计/审计；Token 走环境变量或 0600 文件）
tests/                pytest 单测与示例合同 fixtures
Dockerfile / docker-compose.yml / Caddyfile   单机容器部署（caddy + api + worker + postgres）
.env.example          全部环境变量示例
```

## 本地启动（零配置可跑）

需要 Python 3.11。

```bash
cd contract-guard
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env            # 可选；不配置也能用默认 SQLite + 规则-only 模式
.venv/bin/uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

- 健康检查：`curl http://127.0.0.1:8000/api/v1/health` → `{"ok":true}`
- 默认 `DATABASE_URL=sqlite+pysqlite:///./data/contract_guard.db`，`WORKER_INLINE=true`（API 进程内联处理任务，无需单独 worker）。
- 需要独立 worker 时：设置 `WORKER_INLINE=false`，另开进程 `python -m app.worker`（`--once` 处理完当前排队任务后退出）。
- 如需模型补充审查：在 `.env` 填 `LLM_API_KEY`（DeepSeek 默认 `LLM_BASE_URL=https://api.deepseek.com/v1`、`LLM_MODEL=deepseek-chat`；任意 OpenAI 兼容接口均可）。**没有 key 时自动使用规则-only 降级模式**，本地与测试无需外部依赖。

## 测试

```bash
.venv/bin/python -m pytest -q
```

当前共 224 个用例（M1 P0 整改新增 `tests/test_p0_remediation.py`；M2 规则新增 `tests/test_rule_eval.py`、`tests/test_rules_safety.py`、`tests/test_input_limits.py`、`tests/test_eval_gate.py`）。实测：`pytest -q` 在未设置 `RULE_HOLDOUT_FILE` 时为 223 passed, 1 failed（QA 私有 holdout 缺失按验收门禁判未通过，不 skip；设置 `RULE_HOLDOUT_FILE` 后运行 holdout 门禁），覆盖：文本归一化/全半角空白、quote 引用校验与幻觉丢弃（最短 10 字、条数上限、去重）、页码溯源、规则匹配与否定语境、三份自拟示例合同（`tests/fixtures/rental_contract.txt`、`labor_contract.txt`、`insurance_contract.txt`，均为虚构测试文本）、PDF 文本层/扫描件 OCR/图片解析、任务全流程（锁定→兑换码解锁→导出→删除）、模拟支付、微信登录 dev 回落开关、配对码并发单次使用、鉴权归属（匿名/本人/他人 token）、CORS（Web 与 chrome-extension，通配符不放开）、小程序逐张追加文件与状态机并发保护、文件数与总大小/配额限流、失败任务清空 payload、worker 轮询、LLM 失败降级与引用失败重试一次；受信代理真实 IP 解析与防 XFF 伪造、匿名限流过期键清理、旧库补 `jobs.revision` 迁移、text_payload 字符上限、追加计入限流/配额；生产启动自检（强口令/HTTPS CORS/拒绝 SQLite 与 Mock/DevAuth 等）、128bit 兑换码/配对码与旧短码作废迁移、pair/redeem/events/导出删除限流、上传 magic bytes 与图片像素上限、日志脱敏。 当前默认 168 个用例（`pytest -q` 实测 168 passed、2 skipped；跳过项为需设置 `CG_TEST_PG_ADMIN_DSN` 的 PostgreSQL 并发初始化测试，设置后共 170 passed；M2 A 线新增 `tests/test_admin_redeem.py`、`tests/test_m2_migrations.py`、`tests/test_redeem_admin_cli.py`、`tests/test_pg_concurrency.py`），覆盖：文本归一化/全半角空白、quote 引用校验与幻觉丢弃（最短 10 字、条数上限、去重）、页码溯源、规则匹配与否定语境、三份自拟示例合同（`tests/fixtures/rental_contract.txt`、`labor_contract.txt`、`insurance_contract.txt`，均为虚构测试文本）、PDF 文本层/扫描件 OCR/图片解析、任务全流程（锁定→兑换码解锁→导出→删除）、模拟支付、微信登录 dev 回落开关、配对码并发单次使用、鉴权归属（匿名/本人/他人 token）、CORS（Web 与 chrome-extension，通配符不放开）、小程序逐张追加文件与状态机并发保护、文件数与总大小/配额限流、失败任务清空 payload、worker 轮询、LLM 失败降级与引用失败重试一次；受信代理真实 IP 解析与防 XFF 伪造、匿名限流过期键清理、旧库补 `jobs.revision` 迁移、text_payload 字符上限、追加计入限流/配额；生产启动自检（强口令/HTTPS CORS/拒绝 SQLite 与 Mock/DevAuth 等）、128bit 兑换码/配对码与旧短码作废迁移、pair/redeem/events/导出删除限流、上传 magic bytes 与图片像素上限、日志脱敏；M2 发码管理（`X-Admin-Token` 常量时间鉴权、生产默认配置自检、管理限流、批次/发码/列表掩码/作废/重复与并发幂等/CSV 安全转义与导出审计、审计日志脱敏与筛选、旧库 SQLite 幂等迁移与 legacy 批次归并、CLI 私有文件权限与无明文打印、管理端 chunked/无 Content-Length 实际请求体 16KB 边界与超限不建批次、非 ASCII 口令 401、CLI 发码预设校验/取消不调用 API 与异常响应友好处理、CLI 发码前输出文件预占/同路径并发锁/不可写目录与磁盘写满探测（失败不调用 API 不建批次）、作废同步过期时间保证回滚 M1 后不可兑换、PostgreSQL 4 进程并发 `init_db` 建表/迁移串行化（advisory lock））。

## Docker Compose 部署（caddy + web + api + worker + postgres）

M1 部署层使用独立 `web` 容器（`../contract-guard-web/web/Dockerfile`，运行时生成 `/assets/config.js` 并按白名单提供私有收款码）、Caddy 自动 HTTPS 及备份/恢复/回滚/冒烟脚本；完整变量、上线步骤与证书说明见 [`deploy/README.md`](deploy/README.md)。本地快速体验仍可：

```bash
cp .env.example .env
# 至少设置强 POSTGRES_PASSWORD（必填）与 ADMIN_TOKEN（≥32 字符）
docker compose up -d --build
curl http://127.0.0.1:8000/api/v1/health
```

- `postgres`：PostgreSQL 16（数据卷 `pgdata`）。
- `api`：FastAPI（`WORKER_INLINE=false`，仅绑定 `127.0.0.1:${API_PORT:-8000}` 供本机健康检查/调试；外网访问必须经 Caddy 反代，避免直连伪造客户端 IP）。
- `worker`：`python -m app.worker` 轮询任务表。
- `web`：Node 22 静态服务，按 `${API_BASE:-}`（同源）/`PAYMENT_QR_URL`/`PAYMENT_QR_FILE` 注入前端配置；私有收款码按单文件只读挂载，缺失时回退占位图 `/assets/payment-qr.svg`。
- `caddy`：监听 `${HTTP_PORT:-80}/${HTTPS_PORT:-443}`，按 `${DOMAIN}`/`${ACME_EMAIL}` 签发证书，`/api/*` 反代到 `api:8000`（限制请求体 `70MB`），其余反代到 `web:5173`。
- 上传文件在共享卷 `uploads`（`/data/uploads`），API 与 worker 均可访问。
- `ALLOW_MOCK_PAYMENT` 默认 `false`；本地演示需在 `.env` 显式改为 `true` 才能使用 `/mock-pay` 与 `MOCK-PAY` 等演示码。
- `DEV_AUTH_ENABLED` 默认 `false`；未配置 `WX_APPID/WX_SECRET` 时默认拒绝微信登录（503）。
- `CORS_ORIGINS` 默认只允许本地前端地址；配置为 `*` 不会放开跨域，浏览器扩展来源由内置正则单独放行。
- `ADMIN_TOKEN` 默认留空，此时管理接口返回 503；生产务必设置随机长串（如 `openssl rand -hex 24`）。
- 真实客户端 IP：API 默认关闭 uvicorn proxy headers，由应用按 `TRUSTED_PROXIES`（默认 `172.16.0.0/12,127.0.0.1,::1`）校验直连来源是否为受信反代；仅受信来源才从右到左解析 `X-Forwarded-For` 取真实客户端 IP，用于匿名限流。非受信直连忽略 XFF。
- 数据库轻量迁移：启动时 `init_db` 会检查旧库 `jobs` 表，缺失 `revision` 列时自动执行 `ALTER TABLE jobs ADD COLUMN revision INTEGER NOT NULL DEFAULT 0`（幂等，兼容 api/worker 并发启动）；`redeem_codes` 自动补 `voided_at/void_reason` 与查询索引，旧码归入 `legacy` 批次（幂等，兼容 SQLite 与 PostgreSQL）。PostgreSQL 下 `init_db` 使用会话级 advisory lock 将建表/索引/补列/legacy 归并串行化，多进程或多实例同时启动不会因系统目录唯一约束竞态失败；锁随连接关闭自动释放。
- 审计日志表 `audit_logs` 记录发码/作废/导出/兑换/清理等关键动作，默认留存 `AUDIT_RETENTION_DAYS=180` 天。

## 主要接口（base: `/api/v1`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 `{ok:true}` |
| POST | `/auth/pair-code` | 生成一次性配对码（32 位十六进制，128bit 熵）：匿名首次返回 `{code, expires_at, token, user_id}`；已带 Bearer 时沿用同用户并返回新的有效 `token`（旧 token 继续有效），兼容 Web 端二次点击 |
| POST | `/auth/pair` | 扩展用配对码换 Bearer token，返回 `{token, user_id}`（与 web token 同用户，共享该用户任务权限） |
| POST | `/auth/wx-login` | 小程序登录 `{code}`；未配置 `WX_APPID/WX_SECRET` 时仅 `DEV_AUTH_ENABLED=true` 才走 dev 回落，否则 503 |
| POST | `/jobs` | 上传创建任务：`multipart/form-data`，支持 `file`（可多文件：PDF/JPG/PNG/WEBP，分块读取并实时校验单文件/累计大小）或 `text_payload`（JSON `{blocks:[{page_no,text}],filename}`，单块 ≤`MAX_BLOCK_CHARS`(50000) 且总量 ≤`MAX_TEXT_CHARS`(200000) 字符）；可选 `scenario`；受限流/配额与文件大小/数量上限 |
| POST | `/jobs`（带 `formData job_id`） | **小程序逐张上传**：第 1 张不带 `job_id`，第 2 张起带 `job_id` + `file`，合并进同一任务并重新处理（清除旧报告）；追加时不可再传 `text_payload`；仅文件类任务、处理中（parsing/reviewing）返回 409、随机唯一文件名、累计文件数与总大小受限 |
| GET | `/jobs/{id}` | 任务状态与报告；未解锁时仅返回 1 条完整风险（优先高风险），其余 `locked:true` 且 `quote/reason/fix` 为空 |
| POST | `/jobs/{id}/redeem` | 兑换码解锁 `{code}`；仅 `ALLOW_MOCK_PAYMENT=true` 时接受精确的 `MOCK-PAY`/`MOCK-UNLOCK`/`CG-MOCK` 演示码；真实兑换码原子占用防并发双花 |
| POST | `/jobs/{id}/mock-pay` | 模拟支付解锁（仅 `ALLOW_MOCK_PAYMENT=true`） |
| DELETE | `/jobs/{id}` | 一键删除任务：数据库记录 + 报告/权益/兑换码关联 + 上传文件 |
| GET | `/jobs/{id}/export?format=md` | 导出 Markdown（遵守锁定规则，未解锁不泄露锁定原文） |
| POST | `/events` | 轻量埋点（可选 UTM）；props 限 10 个键、值仅基础类型、单值字符串 ≤200 字符、序列化 ≤1024 字节 |
| POST | `/admin/redeem-codes` | 管理端批量生成兑换码（`CG-` + 32 位十六进制，128bit 熵），需要 `X-Admin-Token`；`ADMIN_TOKEN` 未配置返回 503，口令错误 401；支持 `batch_name/batch_note/source` |
| GET | `/admin/batches`、`/admin/batches/{batch_id}` | 批次列表/详情（返回 `counts`：unused/used/expired/voided/total；详情另含 `used_rate`，无批次级 status 字段） |
| POST | `/admin/batches/{batch_id}/void` | 整批作废（仅未使用且未作废码生效，含已过期未使用码；已使用码不作废；`skipped_used_count` 为已使用码数；重复调用幂等；作废同时把 `expires_at` 置为已过期以兼容回滚 M1，见下「回滚口径」） |
| GET | `/admin/redeem-codes` | 兑换码列表（仅返回 `masked_code` 如 `CG-…1234`，不返回完整明文码；支持 batch_id/status/limit/offset） |
| POST | `/admin/redeem-codes/void` | 按码作废（请求体最多 100 个码，自动去重/大写） |
| GET | `/admin/redeem-codes/export` | 导出完整码 CSV（带 BOM、公式注入转义；单次上限 5000 行，需缩小筛选条件；导出写入审计） |
| GET | `/admin/stats` | 汇总统计（按状态计数、兑换率、7 天内到期数、批次数；带 `batch_id` 筛选时各指标与 `batches.total` 均只统计该批次） |
| GET | `/admin/audit` | 审计日志查询（action/batch_id/limit/offset，详情脱敏不含完整码） |

所有 `/api/v1/admin/*` 接口共用管理限流 `RATE_LIMIT_ADMIN_PER_MINUTE`（默认 60 次/分钟/IP），超限 429；管理端按实际读取的请求体计上限 16KB（含无 `Content-Length` 的 chunked 请求），超过 16KB 返回 413 且不进入处理；响应带 `Cache-Control: no-store`。管理口令非 ASCII 错误输入与其他错误口令一致返回 401，不会触发 500。

鉴权：`Authorization: Bearer <token>`（扩展配对、小程序登录、`/jobs` 请求均可携带）。token 只存摘要；统一归属校验 `_authorize_job`：有主的任务（`user_id` 非空）必须带有效 token 且为本人，匿名/无效 token 返回 403（无效 token 401）；仅匿名创建的任务（`user_id` 为空）可凭不可猜测的 `job_id` 访问。GET/导出/删除/兑换/模拟支付/追加均执行同样校验。

任务状态：`queued → parsing → reviewing → done | failed`；创建即设置 `expires_at = 创建时间 + RETENTION_DAYS(7 天)`，完成/失败时刷新，避免卡住任务永不清理；任务完成/失败后清空 `job.payload`，日志不打印合同原文；过期接口视为 404，后台线程/worker 定时清理数据库记录与上传文件。

配额与并发：匿名创建按真实客户端 IP 摘要限流（`ANONYMOUS_JOBS_PER_HOUR`，默认 5/小时，过期计数键会自动清理）；登录用户日创建上限 `JOBS_PER_USER_PER_DAY`（30）；全局活跃任务上限 `MAX_ACTIVE_JOBS`（50）、用户活跃任务上限 `MAX_ACTIVE_JOBS_PER_USER`（4），超限返回 429；追加上传同样计入匿名限流与账户配额（活跃计数排除当前任务自身）。追加上传使用 `Job.revision` 版本号条件更新 + worker 抢占校验，防止并发旧结果覆盖新文件。

### 小程序示例（逐张上传）

```bash
# 第 1 张
curl -X POST http://127.0.0.1:8000/api/v1/jobs \
  -H "Authorization: Bearer <wx-token>" -F "file=@page1.jpg"
# → {"job_id":"...","status":"queued"}

# 第 2 张起带 job_id 追加到同一任务
curl -X POST http://127.0.0.1:8000/api/v1/jobs \
  -H "Authorization: Bearer <wx-token>" -F "job_id=<job_id>" -F "file=@page2.jpg"
```

CORS：默认 `CORS_ORIGINS=http://localhost:5173,http://127.0.0.1:5173`；显式白名单生效，`*` 不会被放开；`chrome-extension://<id>` / `moz-extension://<id>` 来源由内置正则单独放行（预检允许 `Authorization`）。

## 管理端生成兑换码

```bash
curl -X POST http://127.0.0.1:8000/api/v1/admin/redeem-codes \
  -H "X-Admin-Token: $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"count":10,"note":"首轮内测","expires_days":30,"batch_name":"首轮内测"}'
# → {"codes":["CG-<32位十六进制>", ...]}；用户在小程序/H5 报告页输入兑换码即可解锁
```

### 管理 CLI（`tools/redeem_admin.py`）

仅依赖 Python 标准库，只调用管理 HTTP API。Token 只从 `CG_ADMIN_TOKEN` 环境变量或 `--token-file`（文件权限必须为 0600/0400）读取，**不支持命令行传 Token**；非 loopback 的 `http://` 地址会被拒绝（仅允许 `https://` 或本机 `http://127.0.0.1/localhost`）。

```bash
export CG_ADMIN_TOKEN="$(cat /path/to/token)"          # 或 --token-file /path/to/token(0600)
export CG_ADMIN_API_BASE=http://127.0.0.1:8000          # 默认即本机 8000

# 生成 100 个码并写私有 CSV（0600；--out 已存在需 --force；stdout 不打印明文码）
# 未指定 --out 时：非 TTY 直接拒绝且不调用发码 API；TTY 下先确认（默认 redeem-codes.csv）
python tools/redeem_admin.py issue --count 100 --expires-days 30 --note "内测" \
  --batch-name "内测20261221" --out ./private/redeem-20261221.csv

# 批次/码列表（仅掩码，不输出明文）；支持 --json、--limit/--offset
python tools/redeem_admin.py batches
python tools/redeem_admin.py list --batch-id B20261221-XXXXXXXX
python tools/redeem_admin.py batch B20261221-XXXXXXXX
python tools/redeem_admin.py stats

# 作废：单码/多码；整批需显式 --yes
python tools/redeem_admin.py void --code CG-... --reason "误发"
python tools/redeem_admin.py void --code CG-... CG-... --reason "泄露"
python tools/redeem_admin.py void --batch B20261221-XXXXXXXX --yes --reason "整批作废"

# 导出完整码 CSV（0600、UTF-8 BOM、CRLF；必须指定 --out，明文不打印到 stdout）
python tools/redeem_admin.py export --batch B20261221-XXXXXXXX --out ./private/export.csv

# 审计日志
python tools/redeem_admin.py audit --action export --limit 50 --json
```

安全口径：列表接口与审计详情只保存/返回掩码（`CG-…` + 末 4 位）；明文码仅在发码响应、管理员显式 CSV 导出与 CLI `issue/export` 的私有文件中出现。CSV 以 `'` 前缀中和以 `= + - @`、Tab、CR 开头的单元格（公式注入防护）；导出动作写入审计但不记录导出的明文码。管理 Token 不出现在日志、CLI 参数或错误输出中。

CLI 发码写入保证：`issue` 在调用发码 API **之前**完成输出路径锁（同目录 `.<文件名>.redeem-admin.lock` 的 flock 独占，防同路径并发写丢码）、输出文件预占（无 `--force` 用 `O_EXCL` 创建 0600 最终文件；`--force` 在同目录创建 0600 临时文件，成功后原子 `os.replace` 覆盖）、256KB 落盘探测（尽早暴露只读/满盘/配额失败）。目录不存在/不可写、目标是目录、文件已存在、磁盘失败、TTY 取消或并发占用都会在 API 调用前失败，不创建批次；任何准备或 API 失败都会清理预占文件与锁，不留空文件。`export` 仍先校准路径再请求并在成功后写 0600 文件（不创建批次）。

回滚口径（M2 → M1 `a8e2eef`）：M1 兑换只按 `used_at IS NULL AND (expires_at IS NULL OR expires_at > now)` 判定，不识别 `voided_at`。M2 两个作废入口（批次/按码）在写入 `voided_at`、`void_reason` 的同一条 UPDATE 中把 `expires_at` 置为 `now - 1 秒`，因此已作废未使用码在回滚到 M1 应用后也因已过期而不可兑换；已使用码与未作废码语义不变，回滚期间表结构/`voided_at` 数据保留，重新升级回 M2 后仍能正确显示为 voided 并继续审计。若从 M2 之前备份恢复数据库，则按备份时点状态为准。

兑换码单次有效（绑定首个使用的 job；同一 job 可幂等重复兑换且不计失败）；无效/已使用/过期/不存在统一返回 400「兑换码无效或已使用」，避免枚举。配对码无效统一返回 400「配对码无效或已使用」。

限流（单进程内存桶，按客户端真实 IP 摘要；多实例部署需改用共享存储）：配对码生成与 `/auth/pair` 合并 20 次/小时；`/jobs/{id}/redeem` 30 次/小时且失败 10 次/小时；任务查询 600 次/分钟；导出与删除合并 60 次/小时；`/events` 120 次/分钟。阈值均可通过 `.env` 中 `RATE_LIMIT_*` 覆盖，超限统一返回 429「请求过于频繁，请稍后再试」。

## 规则库维护

规则位于 `app/rules/rules.json`（JSON，便于评审与后续合入调研员 30–50 条清单）。每条规则字段：

```jsonc
{
  "id": "Z01",              // 唯一编号（Z 租房 / L 劳动 / B 保险 / T 培训贷 / F 健身预付 / G 通用）
  "scenario": "租房",       // 租房 | 劳动 | 保险 | 培训贷 | 健身/预付 | 通用
  "title": "押金不退/押金抵扣",
  "severity": "high",        // high | medium | low
  "level_raw": "高",
  "keywords": ["押金不退"],  // 仅供参考/检索；实际匹配用 patterns
  "patterns": ["押金[^。]{0,24}(不予退还|...)"],  // Python 正则，任一命中即报
  "negations": ["押金[^。]{0,20}(无息|全额|...)[^。]{0,10}(退还|返还)"], // 同句命中则排除
  "explain": "规则解释模板（规则-only 模式作为 reason，也可作为模型上下文）",
  "fix": "建议改法模板（规则-only 模式作为 fix）"
}
```

- 场景识别按 `rules/engine.py` 的 `SCENARIO_KEYWORDS` 打分，0 分归「通用」；匹配时会过滤 `scenario` 相同或「通用」的规则。
- 新增规则后**重启 API/worker**（规则加载有进程内缓存；JSON 写错或正则非法会在启动/首次加载时报错并指出规则 id）。
- 否定语境（如「押金无息全额退还」「乙方不得转租」「试用期不超过六个月」）必须写进 `negations`，避免误报。
- 违规与合法例外同句不同逗号分句时（如「7日内可退费，超过7日不退」「默认勾选自动续费，取消后不再扣款」），引擎对 `SCOPED_NEGATION_RULES`（T03/G02/Z11/F01/G01/G05/Z15/G09）仅按命中同逗号分句或实际重叠的否定生效；Z13 对 9 条费率合法例外（不可抗力/出租方原因/银行系统原因/依法解除等）同样按命中字段与条件做 scoped 排除，且保留 `但/另/其余/部分/超期后` 等转折后的独立违规；其余规则保留整句否定，避免跨分句吞掉违规。
- 通用/交叉规则与专属规则同 clause 且命中 span 重叠时按 `DEFER_TO` 全表让位：`G01 → B01/F01/F09/G07/L11`、`G02 → B04/F03/Z09`、`G05 → T06/Z08`、`Z11 → Z02`，不重复报通用条目；`DEFER_TO` 键/值均为 69 条现有规则 ID。
- `Z13` 采用费率归一化后置判定（限定在逾期租金/滞纳金/违约金/罚息费用上下文中，避免把押金/物业费等无关比例或“每月租金1000元”误判）：日费率 >0.05%、月 >1.5%、年 >18%（千分比/万分比/中文数字/日天月年及前后顺序均归一化；未知周期不默认按日或月）；固定金额无基数时仅按日 ≥50 元且无上限判触发，有月租金基数时按日/月比例折算（一次性/累计/百分比封顶且低于比例阈值不触发，支持按封顶周期换算）；LPR/同业拆借/不超过等同句多表达式逐个判定，只豁免所在费率表达式；裸违约金需同分句逾期/欠租等语义，提前解除/押金比例非逾期违约金不命中；等于阈值、押金抵扣/转作违约金及 9 条 scoped 合法例外不命中。
- 当前 69 条（v1.3 冻结，规则库 `version=v2`）：租房 17（Z01–Z17）、劳动 15（L01–L15）、保险 9（B01–B07/B09/B10）、培训贷 9（T01–T09）、健身/预付 10（F01–F10）、通用 9（G01–G09）；其中 high 39、medium 26、low 4。
- 规则正则静态安全：加载规则时拒绝回溯引用（`\1` / `(?P=name)`）、嵌套无界量词（如 `(a+)+`、`(a+){2,}`）、无界量词包裹可空或首字符重叠交替（如 `(?:a|aa)+`、`(?:foo|foobar)+`）；实现见 `app/rules/safety.py`，违规时启动/首次加载即报规则 id。
- 规则安全基准：`python tools/rules_perf.py`（兼容入口 `tools/rule_safety_bench.py`；`tests/test_rules_safety.py` 以独立子进程硬超时兜底）生成 5 类固定上限样本（`MAX_TEXT_CHARS`=200000、单块 `MAX_BLOCK_CHARS`=50000；`a^n`、长空白、重复标点、嵌套否定、关键词堆叠），逐条运行 69 条规则共 345 次；单规则 50ms 仅软告警，单规则单样本硬上限 2.0s、单样本全量硬上限 10.0s（单个 worst-case 输入 10.0s），超限或超时直接失败并输出逐规则进度/最慢规则（`slowest_rule` / `slowest_single_run` / top5）。静态安全门禁 `python tools/rules_lint.py --json-out ...` 检查重复 ID、回溯引用、lookaround 需显式例外、无界通配后接可重叠重复等，覆盖 69 规则 714 patterns + 404 negations 共 1118 项检查。
- 规则评测：`python tools/eval_rules.py`（默认读取 `tests/eval/dev_cases.jsonl`，可用 `--cases <path> --label holdout --json-out <file>` 运行 QA 独立 holdout）；严格 JSONL 字段集合为 `case_id/scenario/text/expected_rules/allowed_rules/forbidden_rules/type/severity_expect/notes`，禁止空行与 `#` 注释行，未知字段（含旧 `negative_for`）、非字符串、空/纯空白/超 200000 字符 text 直接报错非 0；`expected_rules` 为完整应命中集合，`forbidden_rules` 为其中禁止命中子集，`allowed_rules` 为可选语义并行标注（须包含 expected 且与 forbidden 不相交，仅影响 operational 诊断），`severity_expect` 为 `any`/`high`/`medium`/`low`，加载期只校验枚举，评测时 `expected_rules` 对应规则中至少一个 severity 与期望相等即通过，否则记入 `severity_mismatch` 并使门禁失败（不因混合 severity expected 在加载期拒绝）；负例归属改由 `case_id` 的规则 ID 前缀（如 `Z01-...`）推断。CLI 支持 `--holdout-sha256`、`--code-sha`、`--dirty`（记录工作区 dirty）、`--require-holdout-coverage`（holdout 模式自动要求 ≥128 例且 69 条规则每条≥1 正例+1 负例）；`provenance` 记录 label/input_cases_sha256/cases_sha256/rules_sha256/code_sha/dirty/timestamp/time，失败报告同样保留 provenance；报告输出 `low_precision_rules`（precision<0.8 且 support≥3）作逐规则诊断。
- 评测阈值全部为硬门禁：总体正例召回 ≥0.90、高风险召回 ≥0.95、否定/负例误报率 ≤0.10、**strict precision ≥0.85**（`strict FP = |P \ E|`，正例额外命中与负例命中全部计入；allowed_rules 不豁免）、`must_not_match=0`（命中 `forbidden_rules` 的规则数必须为 0；JSON 顶层保留 `must_not_match` 计数与 `must_not_match_failures` case 列表，`checks.must_not_match_zero` 参与 `checks.passed` 与退出码）、每条规则至少 1 条正例、每条规则至少 1 条 dev 负例、规则数 ≥69（冻结 69，默认 69）。`operational precision = ΣTP / (ΣTP + Σ|P \ (E ∪ A)|)` 与 `allowed_extra_hits = P ∩ (A \ E)` 仅并列报告作诊断；报告记录 label、cases/rules 文件 SHA-256、代码 HEAD SHA、dirty、timestamp 与逐规则指标。QA holdout 缺失判未通过，不 skip。

- 发布门禁：`python tools/eval_gate.py --dev-report <dev.json> --holdout-report <holdout.json> [--holdout-sha256 <期望SHA/文件>] [--rules-sha256 <期望SHA/文件>] [--code-sha <commit>] [--allow-dirty]` 校验两份报告均存在且合法、label/checks/must_not_match_zero、provenance 完整（含 dirty 布尔状态，dirty=true 默认拒绝，需显式 `--allow-dirty`）、rules_sha256/code_sha/期望 holdout SHA 对齐、holdout case_count≥128 且每条规则≥1正例≥1负例；缺失/非法 JSON 退出码 2，门禁失败 1，通过 0（无 skip 路径）。

## 引用校验与防幻觉

- 解析层输出 `PageText(page_no, text, source)`，页码只来自解析/切分，不信任模型自报页码。
- 模型必须返回 JSON 数组 `[{rule_id, level, quote, reason, fix}]`（`review.py` 兼容对象包一层 `risks`/多段 JSON/```json 代码块）。
- 每条 `quote` 必须归一化后能在页面原文匹配到；自报页码不匹配则在全部页中找唯一匹配页；无法匹配的条目进入重试提示，**带反馈重试一次**，仍不匹配则丢弃。
- 规则命中优先：模型命中相同规则或引用互相包含时以规则条目的 `quote/title/severity/reason` 为准；模型补充条目标记为 `rule_id="LLM"`。

## 已知限制与后续（W4 方向）

- 规则库已扩充到 69 条（租房/劳动/保险/培训贷/健身预付/通用），配套 dev 评测集、评测脚本与正则安全测试；QA 独立 holdout 由 QA 终验运行。
- 真实微信小程序登录需要 `WX_APPID`、`WX_SECRET`；未配置时默认拒绝（503），仅显式开启 `DEV_AUTH_ENABLED=true` 的本地/测试环境走 dev 回落。
- 真实支付未接入：当前用兑换码 / 条件开启的 `MOCK-PAY` / `/mock-pay` 闭环；`ALLOW_MOCK_PAYMENT` 默认关闭。
- VLM 兜底仅实现了图片转录调用路径，尚未用真实 key 做端到端质量验证；无 `VLM_API_KEY` 时共用 `LLM_*` 配置。
- 模型调用未做结果缓存与并发限流；单份成本目标（≤¥0.5/份、<90 秒）需在有 DeepSeek key 后按真实合同样本压测。
- SQLite 用于本地/测试；生产请用 Docker Compose 的 PostgreSQL（`postgresql+psycopg://...`）。
- 数据库无完整迁移工具：MVP 用 `create_all` + 启动时轻量补列（已自动兼容旧库补 `jobs.revision`），后续结构性变更建议引入 Alembic。
- M2 A 线迁移与并发：本地已实测 SQLite（旧库/全新/重跑幂等）与 PostgreSQL 16.16（全新空库、M1 旧库、已迁移库；4 进程并发 `init_db` 均 4/4 成功，advisory lock 串行化建表/补列/索引/legacy 归并），并已验证作废后按 M1 兑换 SQL 语义不可兑换。可复现：`CG_TEST_PG_ADMIN_DSN=postgresql://USER:PASS@127.0.0.1:5432/postgres pytest -q tests/test_pg_concurrency.py`。部署脚本的备份/恢复/回滚仍因当前无 Docker 环境未做端到端演练，上线前由运维按 deploy/README 执行。
- 部署上线所需的域名、HTTPS 证书、对象存储、微信/支付商户配置等由主人后续提供；当前仅提供本地 Compose + Caddy 反代。
