#!/usr/bin/env bash
# 回滚到指定 git commit/tag：checkout --detach 目标 -> docker compose up -d --build -> 健康检查。
# 不删除任何数据卷，不自动清理数据。
set -euo pipefail
umask 077

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
COMPOSE_DIR=$(cd "$SCRIPT_DIR/.." && pwd)
COMPOSE_FILE=${COMPOSE_FILE:-"$COMPOSE_DIR/docker-compose.yml"}
ENV_FILE=${ENV_FILE:-/etc/contract-guard/prod.env}
RELEASE_FILE=${RELEASE_FILE:-"$COMPOSE_DIR/deploy/RELEASE"}
WEB_HEALTH_URL=${WEB_HEALTH_URL:-}
TARGET_ARG=""
CONFIRMED=0
WITH_BACKUP=0

usage() {
  cat <<'EOF'
用法: deploy/rollback.sh <target_git_sha_or_tag> --confirm [选项]
  --confirm           必须显式确认会切换代码并重建容器
  --env-file FILE     环境变量文件（默认 /etc/contract-guard/prod.env，缺失时回退仓库 .env）
  --backup            回滚部署前先执行 deploy/backup.sh（可用 ROLLBACK_BACKUP=1 代替）
  --release-file FILE 记录部署版本的 RELEASE 文件路径（默认 deploy/RELEASE，已 gitignore）
  -h, --help          显示帮助

可选环境变量：
  COMPOSE_FILE        支持冒号分隔多个 Compose 文件（脚本会拆成多个 -f 参数）
  WEB_HEALTH_URL      覆盖 Web 健康检查 URL；M3 本地 Nginx 拓扑可设为
                      http://127.0.0.1:5173/healthz 或 http://127.0.0.1:8080/healthz
                      （默认沿用 Caddy 拓扑的 https://${DOMAIN}:${HTTPS_PORT}/healthz）

说明：采用 git checkout --detach <target> 后 docker compose up -d --build 的方式回滚；
      RELEASE 文件记录最近一次成功部署的目标 SHA 与时间，便于审计。不会执行 down -v。
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --env-file)
      [ $# -ge 2 ] || { echo "错误：--env-file 需要参数" >&2; exit 2; }
      ENV_FILE=$2
      shift 2
      ;;
    --env-file=*) ENV_FILE=${1#*=}; shift ;;
    --release-file)
      [ $# -ge 2 ] || { echo "错误：--release-file 需要参数" >&2; exit 2; }
      RELEASE_FILE=$2
      shift 2
      ;;
    --release-file=*) RELEASE_FILE=${1#*=}; shift ;;
    --backup) WITH_BACKUP=1; shift ;;
    --confirm) CONFIRMED=1; shift ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "错误：未知参数 '$1'" >&2; usage >&2; exit 2 ;;
    *)
      if [ -n "$TARGET_ARG" ]; then
        echo "错误：只能指定一个目标版本" >&2
        exit 2
      fi
      TARGET_ARG=$1
      shift
      ;;
  esac
done

[ "$CONFIRMED" -eq 1 ] || { echo "错误：必须显式传 --confirm" >&2; exit 2; }
[ -n "$TARGET_ARG" ] || { echo "错误：必须指定目标 git commit SHA 或 tag" >&2; exit 2; }
[ "${ROLLBACK_BACKUP:-0}" = "1" ] && WITH_BACKUP=1

command -v docker >/dev/null 2>&1 || { echo "错误：未找到 docker" >&2; exit 1; }
command -v git >/dev/null 2>&1 || { echo "错误：未找到 git" >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "错误：docker compose v2 不可用" >&2; exit 1; }

if [ ! -r "$ENV_FILE" ]; then
  if [ -r "$COMPOSE_DIR/.env" ]; then
    ENV_FILE="$COMPOSE_DIR/.env"
  else
    echo "错误：环境文件不可读: $ENV_FILE（可用 --env-file 指定）" >&2
    exit 1
  fi
fi

TARGET_SHA=$(git -C "$COMPOSE_DIR" rev-parse --verify "${TARGET_ARG}^{commit}" 2>/dev/null) || {
  echo "错误：目标版本不存在于本地 git 仓库: $TARGET_ARG（如为远端 tag 请先 git fetch --tags）" >&2
  exit 1
}
if [ -n "$(git -C "$COMPOSE_DIR" status --porcelain)" ]; then
  echo "错误：工作区不干净，拒绝回滚。请先处理以下改动：" >&2
  git -C "$COMPOSE_DIR" status --short >&2
  exit 1
fi

PREV_SHA=$(git -C "$COMPOSE_DIR" rev-parse HEAD)
mkdir -p -- "$(dirname "$RELEASE_FILE")"
if [ -f "$RELEASE_FILE" ]; then
  echo "上次成功部署记录（$RELEASE_FILE）:"
  sed 's/^/  /' "$RELEASE_FILE"
  recorded_sha=$(sed -n 's/^LAST_DEPLOYED_SHA=//p' "$RELEASE_FILE" | tail -n 1)
  if [ -n "$recorded_sha" ] && [ "$recorded_sha" != "$PREV_SHA" ]; then
    echo "警告：RELEASE 记录 SHA ($recorded_sha) 与当前 HEAD ($PREV_SHA) 不一致，可能上次部署/回滚未完成。" >&2
  fi
else
  echo "未找到 RELEASE 记录文件（$RELEASE_FILE），将新创建。"
fi

compose() {
  # COMPOSE_FILE 支持冒号分隔多文件；拆成多个 -f，避免把冒号串当作单个文件路径。
  local -a files=() args=()
  local item
  IFS=: read -r -a files <<< "$COMPOSE_FILE"
  for item in "${files[@]}"; do
    [ -n "$item" ] || continue
    [ -r "$item" ] || { echo "错误：COMPOSE_FILE 中的文件不存在或不可读: $item" >&2; return 1; }
    args+=(-f "$item")
  done
  [ "${#args[@]}" -gt 0 ] || { echo "错误：COMPOSE_FILE 为空" >&2; return 1; }
  docker compose --project-directory "$COMPOSE_DIR" "${args[@]}" --env-file "$ENV_FILE" "$@"
}

write_release() {
  local status=$1 sha=$2 target=$3 prev=$4
  local tmp="${RELEASE_FILE}.tmp.$$"
  {
    echo "STATUS=$status"
    echo "LAST_DEPLOYED_SHA=$sha"
    echo "TARGET=$target"
    echo "PREVIOUS_SHA=$prev"
    echo "UPDATED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  } > "$tmp"
  mv -f -- "$tmp" "$RELEASE_FILE"
}

echo "回滚目标: $TARGET_ARG -> $TARGET_SHA（当前 HEAD: $PREV_SHA）"
if [ "$TARGET_SHA" = "$PREV_SHA" ]; then
  echo "注意：目标与当前 HEAD 相同，仍将重建并重启服务。"
fi
echo "提示：部署会覆盖容器与镜像，但不会删除数据卷；正式回滚前建议先执行:"
echo "  $SCRIPT_DIR/backup.sh --env-file $ENV_FILE"

if [ "$WITH_BACKUP" -eq 1 ]; then
  echo "先执行备份..."
  "$SCRIPT_DIR/backup.sh" --env-file "$ENV_FILE"
else
  echo "未指定 --backup（或 ROLLBACK_BACKUP=1），跳过自动备份。"
fi

echo "切换代码到目标版本（detached HEAD）..."
write_release in_progress "$TARGET_SHA" "$TARGET_ARG" "$PREV_SHA"
git -C "$COMPOSE_DIR" checkout --detach "$TARGET_SHA" >/dev/null

# 加载环境值用于健康检查端口/域名（不用于覆盖 --env-file 插值）
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
API_PORT_VALUE=${API_PORT:-8000}
HTTPS_PORT_VALUE=${HTTPS_PORT:-443}
DOMAIN_VALUE=${DOMAIN:-localhost}

echo "重建并启动服务（docker compose up -d --build）..."
if ! compose up -d --build; then
  write_release failed "$TARGET_SHA" "$TARGET_ARG" "$PREV_SHA"
  echo "错误：docker compose up -d --build 失败。当前 HEAD=$TARGET_SHA，数据卷未删除。" >&2
  echo "恢复上一版本命令: $SCRIPT_DIR/rollback.sh $PREV_SHA --confirm" >&2
  exit 1
fi

echo "健康检查..."
ok=0
for _i in $(seq 1 90); do
  if curl -fsS --max-time 3 "http://127.0.0.1:${API_PORT_VALUE}/api/v1/health" >/dev/null 2>&1; then
    ok=1
    break
  fi
  sleep 1
done
if [ "$ok" -ne 1 ]; then
  write_release failed "$TARGET_SHA" "$TARGET_ARG" "$PREV_SHA"
  echo "错误：API 健康检查失败（http://127.0.0.1:${API_PORT_VALUE}/api/v1/health）" >&2
  echo "排查: docker compose logs --tail=100 api worker postgres" >&2
  echo "恢复上一版本命令: $SCRIPT_DIR/rollback.sh $PREV_SHA --confirm" >&2
  exit 1
fi

web_ok=0
for _i in $(seq 1 60); do
  if [ -n "$WEB_HEALTH_URL" ]; then
    if curl -fsS --max-time 5 "$WEB_HEALTH_URL" >/dev/null 2>&1; then
      web_ok=1
      break
    fi
  elif curl -kfsS --max-time 5 --resolve "${DOMAIN_VALUE}:${HTTPS_PORT_VALUE}:127.0.0.1" \
    "https://${DOMAIN_VALUE}:${HTTPS_PORT_VALUE}/healthz" >/dev/null 2>&1; then
    web_ok=1
    break
  fi
  sleep 1
done
if [ "$web_ok" -ne 1 ]; then
  write_release failed "$TARGET_SHA" "$TARGET_ARG" "$PREV_SHA"
  if [ -n "$WEB_HEALTH_URL" ]; then
    echo "错误：Web 健康检查失败（$WEB_HEALTH_URL）" >&2
  else
    echo "错误：Web/HTTPS 健康检查失败（https://${DOMAIN_VALUE}:${HTTPS_PORT_VALUE}/healthz）" >&2
  fi
  echo "排查: docker compose logs --tail=100 web" >&2
  echo "恢复上一版本命令: $SCRIPT_DIR/rollback.sh $PREV_SHA --confirm" >&2
  exit 1
fi

write_release success "$TARGET_SHA" "$TARGET_ARG" "$PREV_SHA"
echo "回滚成功：$TARGET_ARG ($TARGET_SHA)"
echo "版本记录已写入: $RELEASE_FILE"
echo "建议执行公网只读冒烟（不带 admin token）: $SCRIPT_DIR/smoke.sh --base-url https://${DOMAIN_VALUE} --secure --public"
echo "管理/完整业务链路请在本地或隧道内网执行: $SCRIPT_DIR/smoke.sh --base-url http://127.0.0.1:8080 --admin-token <LOCAL_ADMIN_TOKEN>"
