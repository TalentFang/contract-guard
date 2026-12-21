#!/usr/bin/env bash
# 备份 contract-guard：PostgreSQL 自定义格式 dump + uploads 卷 tar.gz + SHA256SUMS。
# 默认读取 /etc/contract-guard/prod.env，输出到 /var/backups/contract-guard/<UTC 时间戳>/。
set -euo pipefail
umask 077

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
COMPOSE_DIR=$(cd "$SCRIPT_DIR/.." && pwd)
COMPOSE_FILE=${COMPOSE_FILE:-"$COMPOSE_DIR/docker-compose.yml"}
ENV_FILE=${ENV_FILE:-/etc/contract-guard/prod.env}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/contract-guard}
RETENTION_DAYS=${BACKUP_RETENTION_DAYS:-14}
RETENTION_COUNT=${BACKUP_RETENTION_COUNT:-20}
OFFSITE_COPY_CMD=${OFFSITE_COPY_CMD:-}
UPLOADS_VOLUME=${UPLOADS_VOLUME:-}
ALPINE_IMAGE=${ALPINE_IMAGE:-alpine:3.20}

usage() {
  cat <<'EOF'
用法: deploy/backup.sh [选项]
  --env-file FILE       环境变量文件（默认 /etc/contract-guard/prod.env，也可用 ENV_FILE）
  --backup-dir DIR      备份根目录（默认 /var/backups/contract-guard，也可用 BACKUP_DIR）
  --retention-days N    清理早于 N 天的备份目录（默认 14，也可用 BACKUP_RETENTION_DAYS）
  --retention-count N   最多保留 N 份备份（默认 20，也可用 BACKUP_RETENTION_COUNT）
  -h, --help            显示帮助

可选环境变量：
  OFFSITE_COPY_CMD      备份完成且校验通过后执行的异地复制命令（bash -c），
                        可使用 $BACKUP_WORK_DIR、$BACKUP_DIR、$BACKUP_TIMESTAMP
  UPLOADS_VOLUME        显式指定 uploads 卷名（默认按 Compose 标签/项目名推导）
  ALPINE_IMAGE          导出上传卷使用的辅助镜像（默认 alpine:3.20）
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
    --backup-dir)
      [ $# -ge 2 ] || { echo "错误：--backup-dir 需要参数" >&2; exit 2; }
      BACKUP_DIR=$2
      shift 2
      ;;
    --backup-dir=*) BACKUP_DIR=${1#*=}; shift ;;
    --retention-days)
      [ $# -ge 2 ] || { echo "错误：--retention-days 需要参数" >&2; exit 2; }
      RETENTION_DAYS=$2
      shift 2
      ;;
    --retention-days=*) RETENTION_DAYS=${1#*=}; shift ;;
    --retention-count)
      [ $# -ge 2 ] || { echo "错误：--retention-count 需要参数" >&2; exit 2; }
      RETENTION_COUNT=$2
      shift 2
      ;;
    --retention-count=*) RETENTION_COUNT=${1#*=}; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "错误：未知参数 '$1'" >&2; usage >&2; exit 2 ;;
  esac
done

[[ "$RETENTION_DAYS" =~ ^[0-9]+$ ]] && [ "$RETENTION_DAYS" -ge 1 ] || { echo "错误：保留天数必须是 >=1 的整数" >&2; exit 2; }
[[ "$RETENTION_COUNT" =~ ^[0-9]+$ ]] && [ "$RETENTION_COUNT" -ge 1 ] || { echo "错误：保留份数必须是 >=1 的整数" >&2; exit 2; }
command -v docker >/dev/null 2>&1 || { echo "错误：未找到 docker" >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "错误：docker compose v2 不可用" >&2; exit 1; }
[ -r "$ENV_FILE" ] || { echo "错误：环境文件不可读: $ENV_FILE" >&2; exit 1; }

# 环境文件是 KEY=VALUE 的 shell 兼容格式（生产由 root 持有，不要放入不可信内容）
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

POSTGRES_USER=${POSTGRES_USER:-contract}
POSTGRES_DB=${POSTGRES_DB:-contract_guard}
[ -n "${POSTGRES_PASSWORD:-}" ] || { echo "错误：$ENV_FILE 未设置 POSTGRES_PASSWORD" >&2; exit 1; }

compose() {
  # COMPOSE_FILE 支持 Docker Compose 的冒号分隔多文件列表；CLI 的 -f 是单文件参数，
  # 必须拆成多个 -f，不能把整个冒号串当成一个文件路径。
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

success=0
work=""
on_exit() {
  local rc=$?
  trap - EXIT
  if [ "$success" -ne 1 ]; then
    if [ -n "$work" ] && [ -d "$work" ]; then
      rm -rf -- "$work"
    fi
    echo "备份失败（退出码 $rc），未完成的备份目录已清理" >&2
  fi
  exit "$rc"
}
trap on_exit EXIT

mkdir -p -- "$BACKUP_DIR"
chmod 700 -- "$BACKUP_DIR"
TS=$(date -u +%Y%m%dT%H%M%SZ)
work="$BACKUP_DIR/$TS"
[ ! -e "$work" ] || work="$BACKUP_DIR/${TS}-$$"
mkdir -m 700 -- "$work"

echo "[1/5] 检查 postgres 服务..."
# 不要用 2>&1 >/dev/null 吞掉 compose 报错：COMPOSE_FILE 路径错误/不可读、环境文件问题
# 与 postgres 未就绪要区分，统一保留原始错误输出便于排查。
if ! pg_out=$(compose exec -T postgres pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB" 2>&1); then
  echo "错误：postgres 检查失败（可能是 COMPOSE_FILE 配置错误或 postgres 未运行/未就绪）；请检查 deploy 配置并确认已执行 docker compose up -d postgres" >&2
  [ -n "$pg_out" ] && printf '%s\n' "$pg_out" >&2
  exit 1
fi

echo "[2/5] 导出 PostgreSQL（pg_dump -Fc）..."
compose exec -T postgres pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc --no-owner > "$work/db.dump"
[ -s "$work/db.dump" ] || { echo "错误：db.dump 为空" >&2; exit 1; }
compose exec -T postgres pg_restore --list < "$work/db.dump" >/dev/null

echo "[3/5] 打包 uploads 卷..."
UPLOADS_VOLUME_RESOLVED=$(resolve_uploads_volume)
if ! docker volume inspect "$UPLOADS_VOLUME_RESOLVED" >/dev/null 2>&1; then
  echo "错误：uploads 卷不存在: $UPLOADS_VOLUME_RESOLVED（可用 UPLOADS_VOLUME 覆盖卷名）" >&2
  exit 1
fi
docker run --rm \
  -v "$UPLOADS_VOLUME_RESOLVED:/data/uploads:ro" \
  -v "$work:/backup:rw" \
  "$ALPINE_IMAGE" tar -czf /backup/uploads.tar.gz -C /data/uploads .
[ -s "$work/uploads.tar.gz" ] || { echo "错误：uploads.tar.gz 为空" >&2; exit 1; }
if command -v tar >/dev/null 2>&1; then
  tar -tzf "$work/uploads.tar.gz" >/dev/null
else
  docker run --rm -v "$work:/backup:ro" "$ALPINE_IMAGE" tar -tzf /backup/uploads.tar.gz >/dev/null
fi

echo "[4/5] 记录版本并生成 SHA256SUMS..."
{ git -C "$COMPOSE_DIR" rev-parse HEAD 2>/dev/null || echo unknown; } > "$work/RELEASE"
(
  cd "$work"
  sha256sum db.dump uploads.tar.gz RELEASE > SHA256SUMS
  sha256sum -c SHA256SUMS >/dev/null
)

if [ -n "$OFFSITE_COPY_CMD" ]; then
  echo "[5/5] 执行异地复制（OFFSITE_COPY_CMD）..."
  BACKUP_DIR="$BACKUP_DIR" BACKUP_WORK_DIR="$work" BACKUP_TIMESTAMP="$TS" bash -c "$OFFSITE_COPY_CMD"
else
  echo "[5/5] 未配置 OFFSITE_COPY_CMD，跳过异地复制。"
fi

prune_old_backups() {
  # 按天数清理
  find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20*' -mtime "+${RETENTION_DAYS}" -print0 |
    while IFS= read -r -d '' old; do
      [ "$old" = "$work" ] && continue
      rm -rf -- "$old"
    done
  # 按份数清理（目录名为 UTC 时间戳，字典序即时间序）
  local -a dirs=()
  local name
  while IFS= read -r name; do
    dirs+=("$name")
  done < <(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20*' -printf '%f\n' | sort)
  local count=${#dirs[@]}
  if [ "$count" -gt "$RETENTION_COUNT" ]; then
    local remove=$((count - RETENTION_COUNT))
    local i
    for ((i = 0; i < remove; i++)); do
      [ "${dirs[$i]}" = "$TS" ] && continue
      rm -rf -- "$BACKUP_DIR/${dirs[$i]}"
    done
  fi
}

echo "清理过期备份（保留 ${RETENTION_DAYS} 天 / 最多 ${RETENTION_COUNT} 份）..."
if ! prune_old_backups; then
  echo "警告：清理旧备份失败，请手工检查 $BACKUP_DIR" >&2
fi

success=1
trap - EXIT
echo "备份完成：$work"
echo "  uploads 卷：$UPLOADS_VOLUME_RESOLVED"
echo "  校验文件：$work/SHA256SUMS"
cat "$work/SHA256SUMS"
