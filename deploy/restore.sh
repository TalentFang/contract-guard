#!/usr/bin/env bash
# 从 backup.sh 产物恢复：先停 api/worker，临时库验证 SQL dump，再恢复生产库与 uploads 卷。
# 必须显式传 --confirm 与 --backup-dir；不会删除任何 Docker 卷。
set -euo pipefail
umask 077

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
COMPOSE_DIR=$(cd "$SCRIPT_DIR/.." && pwd)
COMPOSE_FILE=${COMPOSE_FILE:-"$COMPOSE_DIR/docker-compose.yml"}
ENV_FILE=${ENV_FILE:-/etc/contract-guard/prod.env}
UPLOADS_VOLUME=${UPLOADS_VOLUME:-}
ALPINE_IMAGE=${ALPINE_IMAGE:-alpine:3.20}
BACKUP_DIR_ARG=""
CONFIRMED=0

usage() {
  cat <<'EOF'
用法: deploy/restore.sh --backup-dir DIR --confirm [选项]
  --backup-dir DIR    backup.sh 生成的单个备份目录（含 db.dump、uploads.tar.gz、SHA256SUMS）
  --confirm           必须显式确认会覆盖当前数据库与上传文件
  --env-file FILE     环境变量文件（默认 /etc/contract-guard/prod.env，也可用 ENV_FILE）
  -h, --help          显示帮助

流程：校验 SHA256SUMS -> 停 api/worker -> 临时库导入验证 -> pg_restore --clean --if-exists 恢复生产库
      -> 清空并重新解压 uploads 卷内容 -> 启动服务并轮询 /api/v1/health。
注意：恢复会覆盖生产库与 uploads 卷当前内容，且不会备份当前数据；执行前请先运行 deploy/backup.sh。
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --backup-dir)
      [ $# -ge 2 ] || { echo "错误：--backup-dir 需要参数" >&2; exit 2; }
      BACKUP_DIR_ARG=$2
      shift 2
      ;;
    --backup-dir=*) BACKUP_DIR_ARG=${1#*=}; shift ;;
    --env-file)
      [ $# -ge 2 ] || { echo "错误：--env-file 需要参数" >&2; exit 2; }
      ENV_FILE=$2
      shift 2
      ;;
    --env-file=*) ENV_FILE=${1#*=}; shift ;;
    --confirm) CONFIRMED=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "错误：未知参数 '$1'" >&2; usage >&2; exit 2 ;;
  esac
done

[ "$CONFIRMED" -eq 1 ] || { echo "错误：必须显式传 --confirm 才会执行恢复" >&2; exit 2; }
[ -n "$BACKUP_DIR_ARG" ] || { echo "错误：必须通过 --backup-dir 指定备份目录" >&2; exit 2; }
( cd -- "$BACKUP_DIR_ARG" 2>/dev/null ) || { echo "错误：备份目录不存在: $BACKUP_DIR_ARG" >&2; exit 1; }
BACKUP_DIR_ABS=$(cd -- "$BACKUP_DIR_ARG" && pwd)
[ -s "$BACKUP_DIR_ABS/db.dump" ] || { echo "错误：缺少非空的 db.dump" >&2; exit 1; }
[ -s "$BACKUP_DIR_ABS/uploads.tar.gz" ] || { echo "错误：缺少非空的 uploads.tar.gz" >&2; exit 1; }

command -v docker >/dev/null 2>&1 || { echo "错误：未找到 docker" >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "错误：docker compose v2 不可用" >&2; exit 1; }
[ -r "$ENV_FILE" ] || { echo "错误：环境文件不可读: $ENV_FILE" >&2; exit 1; }

if [ -f "$BACKUP_DIR_ABS/SHA256SUMS" ]; then
  echo "[1/6] 校验备份 SHA256SUMS..."
  ( cd "$BACKUP_DIR_ABS" && sha256sum -c SHA256SUMS )
else
  echo "[1/6] 警告：备份目录没有 SHA256SUMS，跳过整体校验（仍校验 dump/归档可读性）"
fi

set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

POSTGRES_USER=${POSTGRES_USER:-contract}
POSTGRES_DB=${POSTGRES_DB:-contract_guard}
[ -n "${POSTGRES_PASSWORD:-}" ] || { echo "错误：$ENV_FILE 未设置 POSTGRES_PASSWORD" >&2; exit 1; }

compose() {
  docker compose --project-directory "$COMPOSE_DIR" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" "$@"
}

resolve_uploads_volume() {
  if [ -n "$UPLOADS_VOLUME" ]; then
    printf '%s\n' "$UPLOADS_VOLUME"
    return 0
  fi
  local vol=""
  vol=$(docker volume ls -q \
    --filter label=com.docker.compose.project=contract-guard \
    --filter label=com.docker.compose.volume=uploads 2>/dev/null | head -n 1 || true)
  if [ -n "$vol" ]; then
    printf '%s\n' "$vol"
    return 0
  fi
  printf '%s\n' "${COMPOSE_PROJECT_NAME:-contract-guard}_uploads"
}

echo "[2/6] 确保 postgres 运行并停止 api/worker..."
compose up -d postgres >/dev/null
ready=0
for _i in $(seq 1 60); do
  if compose exec -T postgres pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB" >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
[ "$ready" -eq 1 ] || { echo "错误：postgres 未在 60s 内就绪" >&2; exit 1; }
compose stop api worker >/dev/null 2>&1 || true

echo "[3/6] 校验 dump 可读并在临时库试恢复..."
compose exec -T postgres pg_restore --list < "$BACKUP_DIR_ABS/db.dump" >/dev/null

TMP_DB="restore_check_$(date +%s)_$$"
cleanup_tmp() {
  compose exec -T postgres psql -U "$POSTGRES_USER" -d postgres \
    -c "DROP DATABASE IF EXISTS \"$TMP_DB\";" >/dev/null 2>&1 || true
}
trap cleanup_tmp EXIT

compose exec -T postgres psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres \
  -c "CREATE DATABASE \"$TMP_DB\";" >/dev/null
compose exec -T postgres pg_restore -U "$POSTGRES_USER" -d "$TMP_DB" --no-owner --exit-on-error < "$BACKUP_DIR_ABS/db.dump"
TABLE_COUNT=$(compose exec -T postgres psql -At -U "$POSTGRES_USER" -d "$TMP_DB" \
  -c "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public';" | tr -d '\r')
if [ "${TABLE_COUNT:-0}" -lt 1 ]; then
  echo "错误：临时库导入后没有业务表，dump 可能损坏或为空库" >&2
  exit 1
fi
echo "  临时库校验通过（public 表数量: $TABLE_COUNT）"
cleanup_tmp
trap - EXIT

echo "[4/6] 恢复生产库（pg_restore --clean --if-exists --no-owner）..."
compose exec -T postgres pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  --clean --if-exists --no-owner --exit-on-error < "$BACKUP_DIR_ABS/db.dump"

echo "[5/6] 恢复 uploads 卷内容（先校验归档，再清空卷内文件并解压）..."
if command -v tar >/dev/null 2>&1; then
  tar -tzf "$BACKUP_DIR_ABS/uploads.tar.gz" >/dev/null
else
  docker run --rm -v "$BACKUP_DIR_ABS:/backup:ro" "$ALPINE_IMAGE" tar -tzf /backup/uploads.tar.gz >/dev/null
fi
UPLOADS_VOLUME_RESOLVED=$(resolve_uploads_volume)
if ! docker volume inspect "$UPLOADS_VOLUME_RESOLVED" >/dev/null 2>&1; then
  echo "错误：uploads 卷不存在: $UPLOADS_VOLUME_RESOLVED（不会自动创建空卷，请检查 Compose 项目）" >&2
  exit 1
fi
docker run --rm -v "$UPLOADS_VOLUME_RESOLVED:/data/uploads" "$ALPINE_IMAGE" \
  sh -c 'find /data/uploads -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +'
docker run --rm \
  -v "$UPLOADS_VOLUME_RESOLVED:/data/uploads" \
  -v "$BACKUP_DIR_ABS:/backup:ro" \
  "$ALPINE_IMAGE" tar -xzf /backup/uploads.tar.gz -C /data/uploads

echo "[6/6] 启动服务并等待健康检查..."
compose up -d >/dev/null
API_PORT_VALUE=${API_PORT:-8000}
health_url="http://127.0.0.1:${API_PORT_VALUE}/api/v1/health"
ok=0
for _i in $(seq 1 60); do
  if curl -fsS --max-time 3 "$health_url" >/dev/null 2>&1; then
    ok=1
    break
  fi
  sleep 1
done
if [ "$ok" -ne 1 ]; then
  echo "错误：恢复后 API 健康检查失败（$health_url）。请检查: docker compose logs --tail=100 api worker postgres" >&2
  exit 1
fi

echo "恢复完成：$BACKUP_DIR_ABS"
echo "后续冒烟建议："
echo "  1) curl -fsS $health_url"
echo "  2) deploy/smoke.sh --base-url https://${DOMAIN:-localhost}"
echo "  3) 手工验证上传、报告解锁与删除流程（smoke.sh 配置 ADMIN_TOKEN 可自动验证）"
