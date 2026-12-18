# contract-guard（合同避坑审查 · 后端）

个人合同/协议避坑审查 MVP 后端：上传合同 PDF/图片 → 解析（PyMuPDF 文本层 / RapidOCR / 可选 VLM）→ 条款切分 → 规则库 + 大模型逐条审查 → 风险清单（高/中/低 + 页码 + 原文摘录 `quote` + 理由 + 建议改法）→ 免费看最高风险 1 条、其余锁定 → 兑换码/模拟支付解锁完整报告 → 一键删除。

> 报告页脚固定为「辅助参考，不构成法律意见」；模型/规则结果仅供参考。

技术栈：Python 3.11 + FastAPI + SQLAlchemy 2 + PostgreSQL（本地默认 SQLite）+ 数据库任务表轮询 worker（无额外队列）。

## 目录结构

```
app/
  main.py             FastAPI 路由（健康检查、鉴权/配对/微信登录、任务、解锁、删除、导出、埋点、管理端）
  config.py           环境变量配置（.env）
  db.py / models.py   SQLAlchemy 引擎与会话、表结构（users/jobs/reports/entitlements/redeem_codes/...）
  normalize.py        文本归一化（去空白、NFKC、小写）与 quote 校验/回退映射
  parse.py            PDF 文本层 → RapidOCR（CPU）→ 可选 VLM 兜底；按页输出 PageText
  split.py            条款切分（带页码）
  rules/
    engine.py         规则加载、场景识别、正则匹配、否定语境排除
    rules.json        规则库（当前 32 条，可继续扩充）
  services/
    review.py         OpenAI 兼容 LLM 调用（DeepSeek 默认；无 key 自动降级）
    pipeline.py       流水线：解析→切分→规则→模型→引用校验(重试一次)→合并去重→报告落库→清理
  worker.py           独立 worker 进程（轮询 jobs 表，原子抢占任务）
  static/             可选静态目录（H5 前端也可由独立仓库/ Caddy 提供）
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

当前共 66 个用例，覆盖：文本归一化/全半角空白、quote 引用校验与幻觉丢弃、页码溯源、规则匹配与否定语境、三份自拟示例合同（`tests/fixtures/rental_contract.txt`、`labor_contract.txt`、`insurance_contract.txt`，均为虚构测试文本）、PDF 文本层/扫描件 OCR/图片解析、任务全流程（锁定→兑换码解锁→导出→删除）、模拟支付、微信登录 dev 回落、配对码、鉴权归属、CORS（Web 与 chrome-extension）、小程序逐张追加文件、worker 轮询、LLM 失败降级与引用失败重试一次。

## Docker Compose 部署（caddy + api + worker + postgres）

```bash
cp .env.example .env
# 修改 ADMIN_TOKEN、POSTGRES_PASSWORD
docker compose up -d --build
curl http://127.0.0.1:8000/api/v1/health
```

- `postgres`：PostgreSQL 16（数据卷 `pgdata`）。
- `api`：FastAPI（`WORKER_INLINE=false`，宿主机端口 `${API_PORT:-8000}`）。
- `worker`：`python -m app.worker` 轮询任务表。
- `caddy`：监听 `${HTTP_PORT:-80}`，`/api/*` 反代到 `api:8000`；如把 H5 构建产物放到 `./web-dist`，同时托管静态站（`try_files` 回退 `index.html`）。
- 上传文件在共享卷 `uploads`（`/data/uploads`），API 与 worker 均可访问。
- 无真实支付/小程序审核依赖，`ALLOW_MOCK_PAYMENT=true` 时可走模拟解锁闭环；上线前改为 `false`。

## 主要接口（base: `/api/v1`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 `{ok:true}` |
| POST | `/auth/pair-code` | 浏览器扩展生成一次性配对码（可带 Bearer 沿用同用户） |
| POST | `/auth/pair` | 扩展用配对码换 Bearer token |
| POST | `/auth/wx-login` | 小程序登录 `{code}`；未配置 `WX_APPID/WX_SECRET` 时走 dev 回落（同 code 同测试用户） |
| POST | `/jobs` | 上传创建任务：`multipart/form-data`，支持 `file`（可多文件：PDF/JPG/PNG/WEBP）或 `text_payload`（JSON `{blocks:[{page_no,text}],filename}`，免解析联调）；可选 `scenario` |
| POST | `/jobs`（带 `formData job_id`） | **小程序逐张上传**：第 1 张不带 `job_id`，第 2 张起带 `job_id` + `file`，合并进同一任务并重新处理（清除旧报告）；追加时不可再传 `text_payload` |
| GET | `/jobs/{id}` | 任务状态与报告；未解锁时仅返回 1 条完整风险（优先高风险），其余 `locked:true` 且 `quote/reason/fix` 为空 |
| POST | `/jobs/{id}/redeem` | 兑换码解锁 `{code}`；`ALLOW_MOCK_PAYMENT=true` 时接受 `MOCK-PAY`/`MOCK-UNLOCK`/`CG-MOCK`/`MOCK-XXXX` 演示码 |
| POST | `/jobs/{id}/mock-pay` | 模拟支付解锁（仅 `ALLOW_MOCK_PAYMENT=true`） |
| DELETE | `/jobs/{id}` | 一键删除任务：数据库记录 + 报告/权益/兑换码关联 + 上传文件 |
| GET | `/jobs/{id}/export?format=md` | 导出 Markdown（遵守锁定规则，未解锁不泄露锁定原文） |
| POST | `/events` | 轻量埋点（可选 UTM） |
| POST | `/admin/redeem-codes` | 管理端批量生成兑换码，需要请求头 `X-Admin-Token`，body `{count, note, expires_days?}` |

鉴权：`Authorization: Bearer <token>`（扩展配对、小程序登录、`/jobs` 请求均可携带）。token 只存摘要；任务归属按用户隔离（无 token 时可凭 task id 访问，与前端扩展 mock 约定一致）。

任务状态：`queued → parsing → reviewing → done | failed`；任务完成/失败后清空 `job.payload`，日志不打印合同原文；`expires_at = 完成时间 + RETENTION_DAYS(7 天)`，过期接口视为 404，后台线程/worker 定时清理数据库记录与上传文件。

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

CORS：默认 `CORS_ORIGINS=*`；配置白名单时，`chrome-extension://<id>` / `moz-extension://<id>` 来源由内置正则单独放行（预检允许 `Authorization`）。

## 管理端生成兑换码

```bash
curl -X POST http://127.0.0.1:8000/api/v1/admin/redeem-codes \
  -H "X-Admin-Token: $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"count":10,"note":"首轮内测","expires_days":30}'
# → {"codes":["CG-A1B2C3", ...]}；用户在小程序/H5 报告页输入兑换码即可解锁
```

兑换码单次有效（绑定首个使用的 job；同一 job 可幂等重复兑换），过期/被其他任务使用返回 400，不存在返回 404。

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
- 当前 32 条：租房 9（Z01–Z09，含单方涨租、自动续租）、劳动 7（L01–L07）、保险 4（B01–B04）、培训贷 4（T01–T04）、健身/预付 4（F01–F04）、通用 4（G01–G04）。

## 引用校验与防幻觉

- 解析层输出 `PageText(page_no, text, source)`，页码只来自解析/切分，不信任模型自报页码。
- 模型必须返回 JSON 数组 `[{rule_id, level, quote, reason, fix}]`（`review.py` 兼容对象包一层 `risks`/多段 JSON/```json 代码块）。
- 每条 `quote` 必须归一化后能在页面原文匹配到；自报页码不匹配则在全部页中找唯一匹配页；无法匹配的条目进入重试提示，**带反馈重试一次**，仍不匹配则丢弃。
- 规则命中优先：模型命中相同规则或引用互相包含时以规则条目的 `quote/title/severity/reason` 为准；模型补充条目标记为 `rule_id="LLM"`。

## 已知限制与后续（W4 方向）

- 规则库当前 32 条（租房/劳动/保险/培训贷/健身预付/通用），W4 需扩充到 60–80 条并建立召回评测集。
- 真实微信小程序登录需要 `WX_APPID`、`WX_SECRET`；当前未配置时使用 dev 回落（仅测试/内测）。
- 真实支付未接入：当前用兑换码 / `MOCK-PAY` / `/mock-pay` 闭环；`ALLOW_MOCK_PAYMENT` 上线前务必关闭。
- VLM 兜底仅实现了图片转录调用路径，尚未用真实 key 做端到端质量验证；无 `VLM_API_KEY` 时共用 `LLM_*` 配置。
- 模型调用未做结果缓存与并发限流；单份成本目标（≤¥0.5/份、<90 秒）需在有 DeepSeek key 后按真实合同样本压测。
- SQLite 用于本地/测试；生产请用 Docker Compose 的 PostgreSQL（`postgresql+psycopg://...`）。
- 数据库无迁移工具：MVP 用 `create_all`，后续表结构变更需引入 Alembic 或手工迁移。
- 部署上线所需的域名、HTTPS 证书、对象存储、微信/支付商户配置等由主人后续提供；当前仅提供本地 Compose + Caddy 反代。
