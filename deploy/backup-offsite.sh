#!/usr/bin/env bash
# M3 异地加密备份包装：调用 backup.sh -> age 加密整包 -> rclone 上传并校验 -> 删除本地明文工作目录。
# 明文只存在于 backup.sh 临时产物与打包管道中；加密包与校验和保留在 $BACKUP_DIR/encrypted。
set -euo pipefail
umask 077

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
BACKUP_DIR=${BACKUP_DIR:-/var/backups/contract-guard}
ENV_FILE=${ENV_FILE:-/etc/contract-guard/prod.env}
AGE_RECIPIENT=${AGE_RECIPIENT:-}
OFFSITE_RCLONE_REMOTE=${OFFSITE_RCLONE_REMOTE:-}
RETENTION_DAYS=${BACKUP_RETENTION_DAYS:-14}
RETENTION_COUNT=${BACKUP_RETENTION_COUNT:-20}
ENCRYPTED_KEEP_DAYS=${BACKUP_ENCRYPTED_KEEP_DAYS:-30}

usage() {
  cat <<'EOF'
用法: deploy/backup-offsite.sh [--env-file FILE] [--backup-dir DIR] [--recipient AGE_PUBKEY] [--remote RCLONE_REMOTE]
环境变量（也可写入 root-only 的备份环境文件）：
  AGE_RECIPIENT             age 公钥（age1...），必填；私钥仅离线/root 保管，不入库、不上云
  OFFSITE_RCLONE_REMOTE     rclone 远端路径，如 r2:contract-guard-backups（需预先 rclone config）
  BACKUP_DIR                本地备份根目录（默认 /var/backups/contract-guard）
  BACKUP_RETENTION_DAYS     明文产物保留天数（默认 14；本脚本成功后立即删当前明文目录）
  BACKUP_RETENTION_COUNT    明文产物保留份数（默认 20）
  BACKUP_ENCRYPTED_KEEP_DAYS 本地加密包保留天数（默认 30；异地保留由对象存储生命周期管理）
流程：backup.sh（pg_dump+uploads tar）→ tar 整包 | age 加密 → 本地校验和 → rclone copyto+check
      → 成功后才 rm -rf 当前明文目录；失败则保留明文并报错，不自动删除。
恢复：age -d -i <age私钥> -o backup.tar.gz <file>.tar.gz.age && tar -xzf backup.tar.gz -C <tmp>
      && deploy/restore.sh --env-file ... --backup-dir <tmp>/<timestamp> --verify-only（演练）
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --env-file) [ $# -ge 2 ] || { echo "错误：--env-file 需要参数" >&2; exit 2; }; ENV_FILE=$2; shift 2 ;;
    --env-file=*) ENV_FILE=${1#*=}; shift ;;
    --backup-dir) [ $# -ge 2 ] || { echo "错误：--backup-dir 需要参数" >&2; exit 2; }; BACKUP_DIR=$2; shift 2 ;;
    --backup-dir=*) BACKUP_DIR=${1#*=}; shift ;;
    --recipient) [ $# -ge 2 ] || { echo "错误：--recipient 需要参数" >&2; exit 2; }; AGE_RECIPIENT=$2; shift 2 ;;
    --recipient=*) AGE_RECIPIENT=${1#*=}; shift ;;
    --remote) [ $# -ge 2 ] || { echo "错误：--remote 需要参数" >&2; exit 2; }; OFFSITE_RCLONE_REMOTE=$2; shift 2 ;;
    --remote=*) OFFSITE_RCLONE_REMOTE=${1#*=}; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "错误：未知参数 '$1'" >&2; usage >&2; exit 2 ;;
  esac
done

[ -n "$AGE_RECIPIENT" ] || { echo "错误：必须设置 AGE_RECIPIENT（age 公钥）；本脚本不提供明文上传模式" >&2; exit 2; }
case "$AGE_RECIPIENT" in
  age1*) ;;
  *) echo "错误：AGE_RECIPIENT 看起来不是 age 公钥（应以 age1 开头）" >&2; exit 2 ;;
esac
[ -n "$OFFSITE_RCLONE_REMOTE" ] || { echo "错误：必须设置 OFFSITE_RCLONE_REMOTE（如 r2:bucket/path）；不允许仅本地明文备份" >&2; exit 2; }
for _n in "$RETENTION_DAYS" "$RETENTION_COUNT" "$ENCRYPTED_KEEP_DAYS"; do
  [[ "$_n" =~ ^[0-9]+$ ]] && [ "$_n" -ge 1 ] || {
    echo "错误：BACKUP_RETENTION_DAYS / BACKUP_RETENTION_COUNT / BACKUP_ENCRYPTED_KEEP_DAYS 必须是 >=1 的整数（当前: $RETENTION_DAYS/$RETENTION_COUNT/$ENCRYPTED_KEEP_DAYS）" >&2
    exit 2
  }
done
command -v age >/dev/null 2>&1 || { echo "错误：未找到 age（请安装 age 或 age-encryption）" >&2; exit 1; }
command -v rclone >/dev/null 2>&1 || { echo "错误：未找到 rclone" >&2; exit 1; }
command -v sha256sum >/dev/null 2>&1 || { echo "错误：未找到 sha256sum" >&2; exit 1; }

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
ENC_DIR="$BACKUP_DIR/encrypted"
mkdir -p "$ENC_DIR"
chmod 700 "$ENC_DIR"

echo "[1/5] 执行 backup.sh 生成明文备份..."
"$SCRIPT_DIR/backup.sh" --env-file "$ENV_FILE" --backup-dir "$BACKUP_DIR" \
  --retention-days "$RETENTION_DAYS" --retention-count "$RETENTION_COUNT"

NEWEST=$(ls -1dt "$BACKUP_DIR"/20* 2>/dev/null | head -n 1 || true)
[ -n "$NEWEST" ] && [ -d "$NEWEST" ] || { echo "错误：未找到 backup.sh 生成的时间戳备份目录" >&2; exit 1; }
NAME=$(basename "$NEWEST")
[ -s "$NEWEST/db.dump" ] && [ -s "$NEWEST/uploads.tar.gz" ] || { echo "错误：明文备份缺少 db.dump 或 uploads.tar.gz: $NEWEST" >&2; exit 1; }
[ -f "$NEWEST/SHA256SUMS" ] || { echo "错误：明文备份缺少 SHA256SUMS: $NEWEST" >&2; exit 1; }
( cd "$NEWEST" && sha256sum -c SHA256SUMS >/dev/null )

SUCCESS=0
cleanup_on_failure() {
  if [ "$SUCCESS" -ne 1 ]; then
    if [ -d "$NEWEST" ]; then
      echo "失败：明文备份保留在 $NEWEST（未删除）。请排查加密/上传问题后重跑，或手工加密上传并删除明文。" >&2
    else
      echo "失败：明文目录 $NEWEST 已被删除，但后续步骤（清理过期加密包/收尾）失败；请检查 $ENC_DIR 与远端 $OFFSITE_RCLONE_REMOTE 的加密包与校验和。" >&2
    fi
  fi
}
trap cleanup_on_failure EXIT

ENC_FILE="$ENC_DIR/${NAME}.tar.gz.age"
SUM_FILE="$ENC_DIR/${NAME}.tar.gz.age.sha256"
TMP_ENC="$ENC_FILE.tmp.$$"
TMP_SUM="$SUM_FILE.tmp.$$"
trap 'rm -f -- "$TMP_ENC" "$TMP_SUM"; cleanup_on_failure' EXIT

echo "[2/5] 整包加密（age）..."
tar -czf - -C "$BACKUP_DIR" "$NAME" | age -r "$AGE_RECIPIENT" -o "$TMP_ENC"
chmod 600 "$TMP_ENC"
mv -f -- "$TMP_ENC" "$ENC_FILE"
( cd "$ENC_DIR" && sha256sum "$(basename "$ENC_FILE")" > "$(basename "$TMP_SUM")" )
chmod 600 "$TMP_SUM"
mv -f -- "$TMP_SUM" "$SUM_FILE"

echo "[3/5] 校验加密包本地 SHA256..."
( cd "$ENC_DIR" && sha256sum -c "$(basename "$SUM_FILE")" >/dev/null )

echo "[4/5] 上传异地并校验（rclone copyto + check）..."
REMOTE_PATH="${OFFSITE_RCLONE_REMOTE%/}/$(basename "$ENC_FILE")"
REMOTE_SUM="${OFFSITE_RCLONE_REMOTE%/}/$(basename "$SUM_FILE")"
rclone copyto "$ENC_FILE" "$REMOTE_PATH"
rclone copyto "$SUM_FILE" "$REMOTE_SUM"
rclone check "$ENC_DIR" "${OFFSITE_RCLONE_REMOTE%/}" --include "$(basename "$ENC_FILE")" >/dev/null
rclone check "$ENC_DIR" "${OFFSITE_RCLONE_REMOTE%/}" --include "$(basename "$SUM_FILE")" >/dev/null

echo "[5/5] 上传校验通过，删除本地明文目录并清理过期加密包..."
rm -rf -- "$NEWEST"
find "$ENC_DIR" -maxdepth 1 -type f \( -name '*.tar.gz.age' -o -name '*.tar.gz.age.sha256' \) \
  -mtime +"$ENCRYPTED_KEEP_DAYS" -delete

SUCCESS=1
trap - EXIT
echo "加密异地备份完成：$ENC_FILE -> $REMOTE_PATH"
echo "本地明文目录已删除；本地加密包保留 $ENCRYPTED_KEEP_DAYS 天，异地保留请配置对象存储生命周期（建议 30–90 天）。"
