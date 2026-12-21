# contract-guard 部署层（M1）

本目录与根目录的 `docker-compose.yml` / `Caddyfile` / `.dockerignore` 提供单机 Docker Compose 部署：
`Caddy(HTTPS) -> web(Node 动态配置 + 私有收款码) + api(FastAPI) + worker + postgres`。
前端仓库 `contract-guard-web` 通过 `WEB_REPO_DIR`（默认 `../contract-guard-web`，与 `contract-guard` 同级）参与构建。

> 说明：本次 M1 在无 Docker 的开发机上完成实现与静态/Node 运行时/本地后端进程冒烟验证；
> Compose 构建、Caddy 实际 TLS、Postgres 备份恢复需在具备 Docker 的环境复验，详见文末「已知限制与待复验项」。

## 1. 目录与文件

| 路径 | 用途 |
| --- | --- |
| `docker-compose.yml` | postgres / api / worker / web / caddy 五服务编排 |
| `Caddyfile` | HTTPS 站点、`/api/*` 反代、Web 反代、安全响应头与压缩 |
| `.dockerignore` | 防止 `.env`、数据、测试与杂物进入 API/worker 镜像 |
| `Caddyfile` 与 `Dockerfile` | API/worker 镜像使用 `python:3.11-slim`，非 root `appuser` |
| `deploy/backup.sh` | PostgreSQL `pg_dump -Fc` + uploads 卷 tar.gz + `SHA256SUMS` + 可选异地复制 |
| `deploy/backup-offsite.sh` | M3 异地加密备份包装：`backup.sh` → `age` 整包加密 → `rclone` 上传+校验 → 删除本地明文目录 |
| `deploy/restore.sh` | `--confirm` 临时库验证后恢复生产库与 uploads 卷（不删卷）；`--verify-only` 仅做可读性与临时库导入校验（不停止服务/不覆盖生产） |
| `deploy/rollback.sh` | 按 git commit/tag 回滚（`checkout --detach` + `compose up -d --build`）并健康检查 |
| `deploy/smoke.sh` | 部署后健康/深链/静态安全冒烟；`--public` 公网只读+管理路径 404 边界检查（禁止带 token）；本地/隧道内网带 `ADMIN_TOKEN` 跑完整业务链路 |
| `deploy/logrotate/contract-guard` | 可安装的 logrotate 配置：Nginx 云端/本地访问与错误日志每日轮转、保留 14 天、压缩并 USR1 重开 |
| `deploy/systemd/contract-guard-backup.service` / `.timer` | 可安装的 systemd oneshot + 每日 03:30 定时器：执行 `backup-offsite.sh` 加密异地备份 |
| `deploy/systemd/backup.env.example` | `/etc/contract-guard/backup.env` 样例（age 公钥、rclone remote、保留天数、告警 webhook 占位符） |
| `deploy/systemd/contract-guard-backup-alert@.service` / `contract-guard-alert.sh` | 备份失败告警模板单元与脚本：写 journal，配置 `ALERT_WEBHOOK_URL` 时发 webhook，失败不静默 |
| `deploy/.gitignore` | 忽略运行期 `RELEASE`、`backups/`、`private/` |

前端仓库新增/修改：`web/server.mjs`、`web/Dockerfile`、`web/tests/server-runtime.test.mjs`（详见前端仓库 PR）。

## 2. 环境变量清单

根目录 `.env.example` / `.env.production.example` 由应用开发维护（本部署分支不修改）。Compose 透传以下配置：

### 2.1 应用/Compose 共享（写入生产 env 文件）

- 基础：`APP_NAME`（默认 `合同避坑审查`）、`VERSION`（默认 `0.1.0`）、`APP_ENV`（`development|production`，默认 `development`；production 会在 api+worker 触发启动自检）
- 数据库：`POSTGRES_USER`（默认 `contract`）、`POSTGRES_PASSWORD`（**必填，无弱默认**；Compose 使用 `${POSTGRES_PASSWORD:?set POSTGRES_PASSWORD in env file}` 强制报错；同时透传给 api/worker 供 production 启动自检，避免被误判为缺失）、`POSTGRES_DB`（默认 `contract_guard`）
- 管理/支付：`ADMIN_TOKEN`（生产随机长串，≥32 字符，留空则管理接口 503）、`ALLOW_MOCK_PAYMENT`（默认 `false`）、`AUDIT_RETENTION_DAYS`（审计留存天数，默认 180）、`RATE_LIMIT_ADMIN_PER_MINUTE`（管理接口限流次/分钟/IP，默认 60；单实例内存桶，多实例需共享存储）
- 保留/上传限制：`RETENTION_DAYS`、`MAX_UPLOAD_MB`、`MAX_TOTAL_UPLOAD_MB`、`MAX_UPLOAD_FILES`、`MAX_PAGES`、`MAX_IMAGE_PIXELS`、`MAX_BLOCK_CHARS`、`MAX_TEXT_CHARS`
- LLM：`LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`、`LLM_TIMEOUT_SECONDS`、`LLM_MAX_INPUT_CHARS`、`LLM_SESSION_ID`、`LLM_MAX_FINDINGS`
- 视觉/OCR：`VLM_BASE_URL`、`VLM_API_KEY`、`VLM_MODEL`、`OCR_ENABLED`、`OCR_MIN_TEXT_CHARS`、`OCR_DPI`、`OCR_MIN_SCORE`
- worker/配额/配对/CORS/微信：`WORKER_POLL_SECONDS`、`CLEANUP_INTERVAL_SECONDS`、`ANONYMOUS_JOBS_PER_HOUR`、`JOBS_PER_USER_PER_DAY`、`MAX_ACTIVE_JOBS`、`MAX_ACTIVE_JOBS_PER_USER`、`PAIRING_CODE_TTL_SECONDS`、`RATE_LIMIT_PAIR_PER_HOUR`、`RATE_LIMIT_REDEEM_PER_HOUR`、`RATE_LIMIT_REDEEM_FAIL_PER_HOUR`、`RATE_LIMIT_JOB_READ_PER_MINUTE`、`RATE_LIMIT_EXPORT_DELETE_PER_HOUR`、`RATE_LIMIT_EVENTS_PER_MINUTE`、`CORS_ORIGINS`、`TRUSTED_PROXIES`、`WX_APPID`、`WX_SECRET`、`DEV_AUTH_ENABLED`
- Web 透传：`API_BASE`、`PAYMENT_QR_URL`、`PAYMENT_QR_FILE`、`ANALYTICS_ENDPOINT`、`MOCK_DEFAULT`

> Compose 内 api/worker 的 `WORKER_INLINE` 强制为 `"false"`、`UPLOAD_DIR=/data/uploads`，宿主机 env 中同名值不生效。
> `DATABASE_URL` 由 `POSTGRES_USER/POSTGRES_PASSWORD/POSTGRES_DB` 拼装。密码如含 `@ : / ? # %` 等 URL 保留字符会造成连接串解析错误，请使用 URL 安全字符或自行百分号编码（并同步 `POSTGRES_PASSWORD` 原值给 postgres 容器，目前脚本对此只支持安全字符，建议 `openssl rand -hex 24` 生成）。

### 2.2 Compose/部署层专用（不放进应用 `.env.example`，写在部署 env 或 shell）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DOMAIN` | `localhost` | Caddy 站点域名，同时用于 RELEASE 后健康检查 |
| `ACME_EMAIL` | `internal` | `internal` = Caddy 内置 CA 自签（本地）；生产填真实邮箱走 ACME |
| `WEB_REPO_DIR` | `../contract-guard-web` | 前端仓库路径（相对 `docker-compose.yml` 所在目录） |
| `PAYMENT_QR_HOST_PATH` | `./private/payment-qr.jpg` | 宿主机私有收款码文件路径；**启动前必须存在**（只读 bind） |
| `HTTP_PORT` / `HTTPS_PORT` | `80` / `443` | Caddy 映射到宿主机的端口 |
| `API_PORT` | `8000` | API 仅绑定 `127.0.0.1:${API_PORT}:8000` |
| `BACKUP_DIR` / `BACKUP_RETENTION_DAYS` / `BACKUP_RETENTION_COUNT` / `OFFSITE_COPY_CMD` / `UPLOADS_VOLUME` | 见 backup.sh | 备份脚本选项 |
| `RELEASE_FILE` | `deploy/RELEASE` | 回滚脚本版本记录文件（已在 `deploy/.gitignore`） |
| `ENV_FILE` | `/etc/contract-guard/prod.env` | 脚本默认环境文件（也可用 `--env-file`） |
| `SMOKE_INSECURE` | 空（https 默认加 `-k`） | 设为 `0` 或 `--secure` 关闭跳过证书校验 |

Web 服务内部固定：`HOST=0.0.0.0`、`PORT=5173`，不发布宿主端口，仅由 Caddy 反代访问。
`API_BASE` 为空字符串时，非 localhost 生产域由前端 `session.js` 回退为当前页面同源（推荐生产先用 Caddy 同源）；
但前端对 localhost/127.0.0.1 有本地开发回退（`http(s)://localhost:8000`），因此本地 staging 访问 `https://localhost` 时必须显式设置 `API_BASE=https://localhost`（或线上直接设置 `API_BASE=https://<DOMAIN>`）。

### 2.3 私有收款码行为

- `web/server.mjs` 动态生成 `GET /assets/config.js`（`Cache-Control: no-store`），输出
  `window.CG_CONFIG = { API_BASE, PAYMENT_QR_URL, ANALYTICS_ENDPOINT, MOCK_DEFAULT };`，值做 JSON 转义防 `</script>`。
- 仅当 `PAYMENT_QR_FILE` 指向非空文件且 `PAYMENT_QR_URL` 是安全站内相对路径时：
  - `config.js` 输出该 `PAYMENT_QR_URL`；
  - 仅精确匹配该 URL 路径时读取并返回 `PAYMENT_QR_FILE` 单文件（`no-store`），不做目录映射。
- 以下情况 `config.js` 输出占位图 `/assets/payment-qr.svg`：未配置 `PAYMENT_QR_FILE`、文件不存在/为空、`PAYMENT_QR_URL` 未设置。此时私有路径访问返回 404。
- 仓库已不再随代码分发 `web/assets/payment-qr.jpg`；即便人工放入该路径，静态服务也始终拦截返回 404（不再公开个人收款码）。
- 占位图 `/assets/payment-qr.svg` 正常静态提供；`GET /healthz` 返回 `{"ok":true}` 供容器 healthcheck。

## 3. 本地 staging（具备 Docker 的机器）

前置：仓库同级目录存在 `contract-guard` 与 `contract-guard-web`；已安装 Docker Engine + Compose v2。

```bash
cd contract-guard
cp .env.example .env
# 编辑 .env：
#   POSTGRES_PASSWORD=$(openssl rand -hex 24)   # 必填，无弱默认
#   ADMIN_TOKEN=$(openssl rand -hex 24)
#   API_BASE=https://localhost                   # 本地 staging 必须显式设置（localhost 会被前端当作开发域回退 :8000）
#   PAYMENT_QR_URL=/assets/payment-qr.svg        # 不用私有收款码时保持占位
#   PAYMENT_QR_URL=/assets/payment-qr.jpg        # 启用私有收款码时同时设置文件名
#   PAYMENT_QR_FILE=/data/private/payment-qr.jpg
#   MOCK_DEFAULT=false

# 因 Compose 以 create_host_path:false 只读挂载单文件，先准备宿主机私有文件（未启用可放空文件占位）
mkdir -p private
touch private/payment-qr.jpg && chmod 600 private/payment-qr.jpg
# 启用真实收款码：cp /path/to/your-qr.jpg private/payment-qr.jpg
# web 容器以 node(uid 1000) 运行：属主须为 1000:1000，且对容器可读
chown 1000:1000 private/payment-qr.jpg && chmod 600 private/payment-qr.jpg
# 注意：private/ 不应提交到 git；不要传 PAYMENT_QR_HOST_PATH=""。

docker compose --env-file .env up -d --build
docker compose --env-file .env ps
curl -k https://localhost/api/v1/health
curl -k https://localhost/healthz
curl -ks https://localhost/assets/config.js
```

- 首次 HTTPS 使用 Caddy 内置 CA 自签；`curl -k` 可跳过校验。浏览器如需信任，可导出 Caddy 根证书
  （`docker compose exec caddy cat /data/caddy/pki/authorities/local/root.crt`）导入系统信任；本地测试用 `-k` 即可。
- 80 端口会自动 301/308 跳转到 443（Caddy 为带 `tls` 的站点自动启用 HTTPS 跳转）。若修改 `HTTP_PORT/HTTPS_PORT` 为非 80/443，
  跳转 Location 可能不带自定义端口，建议本地也直接访问 `https://localhost:${HTTPS_PORT}`。
- 本地 staging 冒烟（含可选业务链路）：

```bash
ADMIN_TOKEN=... deploy/smoke.sh --base-url https://localhost --admin-token "$ADMIN_TOKEN"
```

> 无 Docker 时只能做静态与本地进程验证：`bash -n deploy/*.sh`、`deploy/preflight.sh` 样例校验、PyYAML 解析 compose、`node web/tests/server-runtime.test.mjs`，
> 以及直接运行 `uvicorn` + `node web/server.mjs` 的本地冒烟（见第 7 节）。

## 4. 生产部署（具备 Docker 的服务器）

1. 准备目录：如 `/opt/contract-guard` 与 `/opt/contract-guard-web` 同级（或设置 `WEB_REPO_DIR`）。
2. 创建 `/etc/contract-guard/prod.env`（权限 `600 root:root`），以仓库根 `.env.example` 的「生产环境参考段」为清单填写：
   - `APP_ENV=production`（**必填**，触发 api+worker 启动自检）
   - `POSTGRES_PASSWORD`、`ADMIN_TOKEN` **必填**，使用随机长串（`ADMIN_TOKEN` ≥32 字符）
   - `DOMAIN`、`ACME_EMAIL` **必填**（生产不允许缺省 `internal` 自签：填真实域名与非 internal 邮箱，如 `ops@example.com`；请确保 80/443 可从公网访问以完成 ACME）
   - `CORS_ORIGINS` **必填**：`https://<DOMAIN>`（多个来源逗号分隔；不得含 `*` 或 localhost）
   - `API_BASE=https://<DOMAIN>`（生产非 localhost 域可留空依赖同源；建议显式设置避免多域/预览域歧义）
   - `OCR_ENABLED`、LLM/VLM Key 按需配置；仅当经由 CDN/反代时设置 `TRUSTED_PROXIES`，只写精确反代 IP/网关 `/32`（例如 `<CLOUD_TAILSCALE_IP>/32,<DOCKER_GATEWAY_IP>/32,127.0.0.1,::1`，不要用 `172.16.0.0/12` 宽网段）
   - `PAYMENT_QR_URL=/assets/payment-qr.jpg`、`PAYMENT_QR_FILE=/data/private/payment-qr.jpg`，并把真实收款码放到
     `/opt/contract-guard/private/payment-qr.jpg`（`chown 1000:1000` 且 `chmod 600`，与 web 容器 `USER node` uid 1000 一致；`PAYMENT_QR_HOST_PATH` 可在 env 文件中覆盖）。`deploy/preflight.sh` 会读取 env 中的 `PAYMENT_QR_HOST_PATH`，并按容器 uid 1000 的权限校验可读性（以 root 运行也不会因特权误判）。
3. 上线前预检（缺失生产必填项或弱配置直接失败），再首次部署：

```bash
deploy/preflight.sh /etc/contract-guard/prod.env
docker compose --env-file /etc/contract-guard/prod.env up -d --build
docker compose --env-file /etc/contract-guard/prod.env ps
# 公网只读冒烟：不带 admin token（公网 /api/v1/admin 及子路径应一律 404）
deploy/smoke.sh --base-url https://<DOMAIN> --secure --public
# 管理/完整业务链路：仅在本地 Nginx 或隧道内网执行（不要把 ADMIN_TOKEN 发到公网）
deploy/smoke.sh --base-url http://127.0.0.1:8080 --admin-token "$(grep '^ADMIN_TOKEN=' /etc/contract-guard/prod.env | cut -d= -f2-)"
```

4. 更新部署：`deploy/backup.sh` → `git fetch && git checkout <tag>`（对应发布版）→
   `docker compose --env-file /etc/contract-guard/prod.env up -d --build` → 公网只读 `deploy/smoke.sh --public`（管理链路在本地/隧道内网执行）。
5. 安全要点：api 端口仅绑定 `127.0.0.1`（可删该 mapping 由 Caddy 内网访问）；postgres 不发布宿主端口；所有服务日志
   `json-file` 轮转（10MB × 5）；web 容器以 `node` 用户运行。

## 5. 证书两种方式

### 方式 A：ACME（生产推荐）/ Caddy 内置自签（本地）

`Caddyfile` 中 `tls {$ACME_EMAIL:internal}`：

- 本地：`ACME_EMAIL=internal`（默认）→ `tls internal`，Caddy 使用内置 CA 自签，支持 `https://localhost`。
- 生产：`DOMAIN=your.domain.com`、`ACME_EMAIL=ops@your.domain.com`，Caddy 自动通过 ACME 申请/续期 Let's Encrypt 证书，
  需要宿主机 80/443 对公网开放且域名解析到本机。证书保存在 `caddy_data` 卷。
- 80→443 跳转由 Caddy 自动处理。

### 方式 B：自有证书（可选）

当前 Compose 未默认挂载证书目录（避免路径不存在导致启动失败）。如使用机构/云厂商证书，请：

1. 将证书放到宿主机（如 `/etc/contract-guard/certs/fullchain.pem`、`privkey.pem`，权限 `600`）；
2. 在 `docker-compose.yml` 的 `caddy.volumes` 增加只读挂载：
   `- /etc/contract-guard/certs:/etc/caddy/certs:ro`；
3. 将 `Caddyfile` 中 `tls {$ACME_EMAIL:internal}` 替换为：
   `tls /etc/caddy/certs/fullchain.pem /etc/caddy/certs/privkey.pem`；
4. 重新 `docker compose up -d caddy`。

## 6. 备份 / 恢复 / 回滚 / 冒烟

所有脚本默认 `set -euo pipefail`、`umask 077`，默认环境文件 `/etc/contract-guard/prod.env`（可 `--env-file`）。
脚本会把环境文件按 shell 兼容格式 `source`（生产请确保该文件仅 root 可写，不要放不可信内容）。

### 6.1 备份 `deploy/backup.sh`

```bash
deploy/backup.sh --env-file /etc/contract-guard/prod.env
# 可选：--backup-dir /var/backups/contract-guard --retention-days 14 --retention-count 20
# 异地复制示例（校验通过后执行）：
OFFSITE_COPY_CMD='rclone copy "$BACKUP_WORK_DIR" remote:contract-guard/$(basename "$BACKUP_WORK_DIR")' \
  deploy/backup.sh --env-file /etc/contract-guard/prod.env
```

产物目录 `<BACKUP_DIR>/<UTC时间戳>/`（目录 700）：

- `db.dump`：`docker compose exec -T postgres pg_dump -U $POSTGRES_USER -d $POSTGRES_DB -Fc --no-owner`
- `uploads.tar.gz`：从 Compose uploads 卷（按标签/`contract-guard_uploads` 推导，可用 `UPLOADS_VOLUME` 覆盖）用 `alpine:3.20` 只读打包
- `RELEASE`：当前 git HEAD
- `SHA256SUMS`：以上文件校验和；备份中即校验 `pg_restore --list` 与 `tar -tzf`
- 旧备份按保留天数与份数清理；任何失败非 0 退出并清理未完成目录。
- 建议 cron/systemd timer 每日执行；`pg_dump` 期间数据库仍在线。
- 生产（尤其 M3 本地托管）推荐用 `deploy/backup-offsite.sh` 一步完成加密上传与明文清理：

```bash
AGE_RECIPIENT='age1...' OFFSITE_RCLONE_REMOTE='r2:contract-guard-backups' \
  deploy/backup-offsite.sh --env-file /etc/contract-guard/prod.env
```

  `backup-offsite.sh` 在 `backup.sh` 成功后校验 `SHA256SUMS`，将整包 `tar | age -r <公钥>` 加密到 `$BACKUP_DIR/encrypted/`，生成 `.sha256`，用 `rclone copyto` 上传并 `rclone check`，**全部成功后才删除当前明文目录**；失败时保留明文并报错。`age` 私钥仅离线/root 保管，不入库、不上云；异地保留用对象存储生命周期（建议 30–90 天），本地加密包默认保留 30 天（`BACKUP_ENCRYPTED_KEEP_DAYS`）。详见 M3 方案 §4.6。

### 6.2 恢复 `deploy/restore.sh`

```bash
deploy/backup.sh   # 先备份当前数据！恢复会覆盖当前库与 uploads
deploy/restore.sh --env-file /etc/contract-guard/prod.env \
  --backup-dir /var/backups/contract-guard/20261220T130000Z --confirm
```

流程（`--confirm`）：校验 `SHA256SUMS`（若存在）→ 确保 postgres 运行 → 校验 `pg_restore --list`
→ 创建临时库 `restore_check_*` 完整导入校验表数量后删除临时库 → 停止 `api`/`worker` → 对生产库执行
`pg_restore --clean --if-exists --no-owner --exit-on-error` → 校验 `uploads.tar.gz` 后清空 uploads 卷**内容**并解压
→ `docker compose up -d` → 轮询 `http://127.0.0.1:${API_PORT}/api/v1/health`。
**不会删除任何 Docker 卷**；若校验失败会保持 api/worker 停止并在报错后退出，修复后重新执行恢复或手工 `docker compose up -d`。
恢复后请按脚本提示执行公网只读 `smoke.sh --public`、本地完整链路与人工业务检查。

**非破坏性恢复演练（`--verify-only`，月度演练推荐）**：

```bash
deploy/restore.sh --env-file /etc/contract-guard/prod.env \
  --backup-dir /var/backups/contract-guard/20261220T130000Z --verify-only
```

只做 `SHA256SUMS`、`pg_restore --list`、临时库导入与 `uploads.tar.gz` 可读性校验，**不停止 api/worker、不修改生产库与 uploads 卷**。
真正的端到端恢复演练请在独立 Compose project/测试主机/临时目录恢复 DB+uploads，或按 M3 方案在恢复窗口内审批后执行 `--confirm`（执行前先备份）。

**Compose 文件列表**：`COMPOSE_FILE` 支持冒号分隔多个文件（如 `docker-compose.yml:docker-compose.local.yml`），脚本会拆成多个 `-f` 参数；执行前确认 `docker compose ... config --services` 只包含所需服务。

### 6.3 回滚 `deploy/rollback.sh`

采用「git checkout 目标 SHA + 重新 build」方案：

```bash
deploy/rollback.sh <target_git_sha_or_tag> --confirm \
  [--env-file /etc/contract-guard/prod.env] [--backup]
```

- 校验目标 commit 存在于本地仓库、工作区干净（`deploy/RELEASE` 已忽略）；
- 默认只提示先备份；加 `--backup`（或 `ROLLBACK_BACKUP=1`）会在切换前调用 `backup.sh`；
- 记录/校验 `deploy/RELEASE`（`STATUS/LAST_DEPLOYED_SHA/TARGET/PREVIOUS_SHA/UPDATED_AT`，可用 `RELEASE_FILE` 覆盖）；
- `git checkout --detach <sha>` → `docker compose up -d --build` → 轮询 API `/api/v1/health` 与 Web `/healthz`；默认经 Caddy 检查 `https://$DOMAIN/healthz`，M3 本地 Nginx 拓扑可设 `WEB_HEALTH_URL=http://127.0.0.1:5173/healthz`（或 `http://127.0.0.1:8080/healthz`）覆盖；
- 失败会写入 `STATUS=failed` 并打印上一版本 SHA 与恢复命令；**不会 `down -v`、不删数据卷**。
- 数据库结构兼容性：若旧版本代码不兼容新库结构，需配合备份/恢复（先 `backup.sh`，必要时按 6.2 恢复对应备份）。
- 回滚后仓库处于 detached HEAD；继续开发/发布请 checkout 对应分支或新 tag。
- 回滚目标应为包含本部署层的提交/标签（含 `deploy/`、`web` 服务与新 `Caddyfile`）；回滚到引入部署层之前的旧基线会缺少本脚本及 `/healthz` 端点，需人工处理。

### 6.4 冒烟 `deploy/smoke.sh`

```bash
# 公网只读冒烟（不带 token；--public 会拒绝 ADMIN_TOKEN，并检查公网管理路径全部 404）
deploy/smoke.sh --base-url https://<DOMAIN> --secure --public
# 本地/隧道内网完整业务链路（admin 只在本地 Nginx 或隧道内网访问）
deploy/smoke.sh --base-url http://127.0.0.1:8080 --admin-token "$ADMIN_TOKEN"
# 仅只读（不带 token，也不做公网边界检查）：
deploy/smoke.sh --base-url https://staging.example.com --no-admin
```

- 只读：API health、web `/healthz`、`/`、`/upload`、`/report/smoke-test-id`、`/checkout`、`/privacy`、
  `/assets/config.js`、`/assets/payment-qr.svg`、`/server.mjs` 与 `/package.json` 404、检查 `/assets/payment-qr.jpg` 状态；
- `--public` 额外检查 `/api/v1/admin`、`/api/v1/admin/`、`/api/v1/admin/stats`、`/api/v1/admin/foo`、`/api/v1/admin?x=1`、`//api/v1/admin`、`/api/v1/admin%2fstats`、`/api/v1/admin%2Fstats`、`/api/v1/admin%252fstats`、`/api/v1/%61dmin/stats`、`/api/v1/Admin/stats`、`/admin`、`/admin/foo` 全部 404（不发送 `X-Admin-Token`）；
- 带 `ADMIN_TOKEN`（本地/隧道内网）：POST `text_payload` 创建任务 → 轮询到 `done` → 校验未解锁时 `unlocked=false` 且仅 1 条完整高风险 →
  `POST /api/v1/admin/redeem-codes` 生成 1 个码 → `POST /api/v1/jobs/{id}/redeem` → 校验 `unlocked=true` 且无锁定条目 →
  `DELETE /api/v1/jobs/{id}` → 再查 404。会消耗 1 个兑换码并删除该任务。
- **禁止**把带 `--admin-token` 的 smoke 指向公网域名：云端 Nginx 对管理路径一律 404，完整链路必然失败，且会把 token 发到公网入口。

### 6.5 日志轮转与定时加密异地备份（systemd + logrotate）

本目录提供可直接安装的单元/配置；安装前先按 M3 方案准备好 `/etc/contract-guard/prod.env`、`/etc/contract-guard/backup.env`、`/etc/contract-guard/rclone.conf` 与 age 密钥。

```bash
# 1) 日志轮转（Nginx 访问/错误日志保留 14 天；路径与 M3 Nginx 模板一致）
sudo install -m 0644 deploy/logrotate/contract-guard /etc/logrotate.d/contract-guard
sudo logrotate -d /etc/logrotate.d/contract-guard     # dry-run 校验，不实际切割

# 2) 备份环境文件（0600 root:root；替换占位符）
sudo install -d -m 0700 /etc/contract-guard
sudo install -m 0600 -o root -g root deploy/systemd/backup.env.example /etc/contract-guard/backup.env
sudoedit /etc/contract-guard/backup.env
sudo chmod 600 /etc/contract-guard/backup.env /etc/contract-guard/rclone.conf /etc/contract-guard/age-identity.txt

# 3) 安装 systemd 单元与告警脚本
sudo install -m 0755 deploy/systemd/contract-guard-alert.sh /usr/local/libexec/contract-guard-alert.sh
sudo install -m 0644 deploy/systemd/contract-guard-backup.service /etc/systemd/system/
sudo install -m 0644 deploy/systemd/contract-guard-backup.timer /etc/systemd/system/
sudo install -m 0644 'deploy/systemd/contract-guard-backup-alert@.service' /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now contract-guard-backup.timer
systemctl list-timers contract-guard-backup.timer --no-pager
journalctl -u contract-guard-backup.service -n 50 --no-pager
```

- 执行用户为 `root`（需要 docker/Compose 与 `/etc/contract-guard/*` 读取）；服务 `UMask=0077`、`TimeoutStartSec=2h`。
- 手动验证一次：`sudo systemctl start contract-guard-backup.service`，随后 `systemctl status` 与 `journalctl -u contract-guard-backup.service -n 100 --no-pager` 应成功；查看 `/var/backups/contract-guard/encrypted/` 与 `rclone ls <remote>` 确认加密包/校验和已上传，且当前明文目录已删除。
- 失败语义：备份脚本非零退出 → 服务标记 `failed` → `OnFailure=contract-guard-backup-alert@%n.service` 调用告警脚本写 journal；若 `ALERT_WEBHOOK_URL` 已配置且 webhook 失败，告警脚本也非零退出（不静默）。`systemctl --failed` 应纳入巡检。
- `backup.env` 含 age 公钥、rclone remote、保留天数与可选告警 webhook；age 私钥路径 `AGE_IDENTITY_FILE` 仅恢复/演练使用，权限 `600`，不放在备份目录、不上传云端。
- 日志路径若调整，需同步修改 `deploy/logrotate/contract-guard` 与 Nginx 模板；RHEL 系日志组可能为 `nginx`，请相应调整 `create`/`su`。

## 7. 本次无 Docker 环境的验证记录

- `bash -n deploy/*.sh`：全部通过；
- `docker-compose.yml`：使用系统 python3 的 PyYAML `yaml.safe_load` 解析通过（仅语法/结构校验，未执行 `docker compose config`）；
- `node web/tests/server-runtime.test.mjs`：10 组运行时测试全部通过（动态 config.js/转义/no-store、私有收款码单文件与回退、深链、healthz、静态安全）；
- 本地进程冒烟：用 `/home/fangkun/.local/bin/python3.11` 临时 venv 启动 FastAPI（SQLite + inline worker + 无 LLM key），
  配合 `node web/server.mjs` 验证健康/深链/上传/报告锁定/兑换/删除（详细结果见 `M1-DEPLOY-REPORT.md`）；
- **未验证（需 Docker 环境）**：`docker compose build/up`、Caddy 实际 TLS 与 header 行为、Postgres 容器备份/恢复/回滚、`create_host_path:false` 在不同 Compose 版本的兼容性。

## 8. 已知限制与注意事项

1. `web` 的私有收款码采用单文件只读 bind + `create_host_path: false`（Compose 较新版本支持）；源文件不存在时 `up` 会报
   bind source 错误。部署前必须先放入占位空文件或真实文件（见第 3 节）；空文件时服务安全回退占位 SVG。
2. `PAYMENT_QR_FILE` 在容器内是单文件路径；如修改 Compose 里的挂载 target，请保持与 env 一致。绝不挂载整个私有目录。
3. Compose 内 `PAYMENT_QR_URL` 默认占位图；启用私有收款码必须同时设置 `PAYMENT_QR_URL=/assets/payment-qr.jpg` 并提供
   `PAYMENT_QR_HOST_PATH`。若前端版本尚未更新为“空 `API_BASE` 回退同源”，请显式设置 `API_BASE=https://<DOMAIN>`。
4. `DOMAIN` 与 `ACME_EMAIL` 同时影响 Caddy 站点和证书。改域名后需重建/重启 caddy；ACME 生产需放通 80/443。
5. `TRUSTED_PROXIES` 默认信任 Docker 私网与本机；若自行改网络或反向代理层级，需同步调整，避免 XFF 伪造。
6. 备份脚本依赖宿主 `sha256sum`、`git`（可选）、`docker`；uploads 导出依赖能拉取 `alpine:3.20` 或通过 `ALPINE_IMAGE` 指定镜像。
   若 uploads 卷从未初始化，请先用 compose 启动过服务。
7. 恢复脚本只做 `--clean --if-exists` 对象级恢复，不删除/重建数据库本身；若生产库存在 dump 之外的新表/扩展对象不会被自动移除。
8. 回滚采用 git checkout 方式，宿主仓库需可写且无本地未提交改动；CI/CD 若以镜像 tag 部署需另行适配（当前未实现镜像 tag 切换）。
9. 本分支未修改 `.env.example`、`.env.production.example`（由开发维护）；未创建 `deploy/env.production.example`，避免与开发版本冲突。
10. 证书方式 B 需要手工修改 `Caddyfile` 与 `docker-compose.yml` 挂载，未内建自动切换环境变量。
