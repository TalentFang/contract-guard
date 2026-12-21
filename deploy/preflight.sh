#!/usr/bin/env bash
# 生产上线前配置预检：只读取 env 文件（不 source），对关键必填/弱配置直接失败。
set -euo pipefail

usage() {
  cat <<'USAGE'
用法: deploy/preflight.sh [--skip-host-files] <env-file>
  校验 APP_ENV=production、ADMIN_TOKEN、POSTGRES_PASSWORD、DOMAIN、ACME_EMAIL、
  CORS_ORIGINS、关闭 Mock/DevAuth、非 SQLite、私有收款码路径与宿主机文件。
  --skip-host-files  不检查宿主机私有收款码文件（在其它目录检查配置时使用）
USAGE
}

SKIP_HOST_FILES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --skip-host-files) SKIP_HOST_FILES=1; shift ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "错误：未知参数 '$1'" >&2; usage >&2; exit 2 ;;
    *) break ;;
  esac
done
ENV_FILE=${1:-}
[ -n "$ENV_FILE" ] || { usage >&2; exit 2; }
[ -r "$ENV_FILE" ] || { echo "错误：env 文件不可读: $ENV_FILE" >&2; exit 2; }

declare -A CFG=()
while IFS= read -r line || [ -n "$line" ]; do
  line=${line%$'\r'}
  case "$line" in ''|'#'*) continue ;; esac
  key=${line%%=*}
  case "$key" in ''|*[!A-Za-z0-9_]*) continue ;; esac
  val=${line#*=}
  case "$val" in
    \"*\") val=${val#\"}; val=${val%\"} ;;
    \'*\') val=${val#\'}; val=${val%\'} ;;
  esac
  CFG["$key"]=$val
done < "$ENV_FILE"

get() { printf '%s' "${CFG[$1]:-}"; }
FAILS=()
fail() { FAILS+=("$1"); }
is_true() { case "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" in 1|true|yes|on) return 0 ;; *) return 1 ;; esac; }

APP_ENV=$(get APP_ENV)
[ "$APP_ENV" = "production" ] || fail "APP_ENV 必须为 production（当前: ${APP_ENV:-<空>}）"

ADMIN_TOKEN=$(get ADMIN_TOKEN)
[ ${#ADMIN_TOKEN} -ge 32 ] || fail "ADMIN_TOKEN 必填且至少 32 字符（当前长度 ${#ADMIN_TOKEN}）"

PG_PASS=$(get POSTGRES_PASSWORD)
[ ${#PG_PASS} -ge 16 ] || fail "POSTGRES_PASSWORD 必填且至少 16 字符（当前长度 ${#PG_PASS}）"

DOMAIN=$(get DOMAIN)
case "$DOMAIN" in
  '') fail "DOMAIN 必填（生产不允许默认 localhost）" ;;
  localhost|127.0.0.1|0.0.0.0|::1) fail "DOMAIN 不能是本地地址: $DOMAIN" ;;
  *://*|*/*|*' '*) fail "DOMAIN 应为纯主机名，不含协议/路径/空格: $DOMAIN" ;;
  *.*) ;;
  *) fail "DOMAIN 应为可解析的公网域名: $DOMAIN" ;;
esac

ACME_EMAIL=$(get ACME_EMAIL)
case "$ACME_EMAIL" in
  '') fail "ACME_EMAIL 必填（生产不允许缺省 internal 自签）" ;;
  internal|internal*) fail "ACME_EMAIL 不能为 internal（生产必须使用真实 ACME 邮箱）" ;;
  *@*.*) ;;
  *) fail "ACME_EMAIL 格式无效: $ACME_EMAIL" ;;
esac

CORS=$(get CORS_ORIGINS)
if [ -z "$CORS" ]; then
  fail "CORS_ORIGINS 必填（示例 https://${DOMAIN:-<DOMAIN>}）"
else
  IFS=',' read -r -a ORIGINS <<< "$CORS"
  for raw in "${ORIGINS[@]}"; do
    o=$(printf '%s' "$raw" | xargs)
    [ -n "$o" ] || continue
    case "$o" in
      '*') fail "CORS_ORIGINS 不得包含 *" ;;
      http://*|*localhost*|*127.0.0.1*) fail "CORS_ORIGINS 生产不得包含非 HTTPS/本地来源: $o" ;;
      https://*) ;;
      *) fail "CORS_ORIGINS 来源须以 https:// 开头: $o" ;;
    esac
  done
  if [ -n "$DOMAIN" ]; then
    case ",$CORS," in
      *",https://$DOMAIN,"*) ;;
      *) fail "CORS_ORIGINS 应包含本站来源 https://$DOMAIN" ;;
    esac
  fi
fi

is_true "$(get ALLOW_MOCK_PAYMENT)" && fail "ALLOW_MOCK_PAYMENT 生产必须为 false"
is_true "$(get DEV_AUTH_ENABLED)" && fail "DEV_AUTH_ENABLED 生产必须为 false"

DB_URL=$(get DATABASE_URL)
case "$(printf '%s' "$DB_URL" | tr '[:upper:]' '[:lower:]')" in
  sqlite*) fail "DATABASE_URL 生产不得使用 SQLite" ;;
esac

QR_URL=$(get PAYMENT_QR_URL)
QR_FILE=$(get PAYMENT_QR_FILE)
if [[ "$QR_URL" =~ [[:space:]] ]]; then
  fail "PAYMENT_QR_URL 不能含空白: $QR_URL"
else
  case "$QR_URL" in
    ''|/assets/payment-qr.svg) : ;;
    /assets/config.js|/healthz) fail "PAYMENT_QR_URL 不能使用保留路径: $QR_URL" ;;
    /*) [ -n "$QR_FILE" ] || fail "启用私有收款码时 PAYMENT_QR_FILE 必填" ;;
    *) fail "PAYMENT_QR_URL 须为站内相对路径或留空: $QR_URL" ;;
  esac
fi
if [ -n "$QR_URL" ] && [ "$QR_URL" != "/assets/payment-qr.svg" ] && [ "$SKIP_HOST_FILES" = 0 ]; then
  HOST_QR=${PAYMENT_QR_HOST_PATH:-./private/payment-qr.jpg}
  if [ ! -f "$HOST_QR" ]; then
    fail "宿主机私有收款码不存在: $HOST_QR（先放置并 chown 1000:1000 / chmod 600，或未启用时改回 /assets/payment-qr.svg）"
  elif [ ! -r "$HOST_QR" ]; then
    fail "宿主机私有收款码当前用户不可读: $HOST_QR（需让运行 Docker 的用户/容器 uid 1000 可读）"
  fi
fi

if [ ${#FAILS[@]} -gt 0 ]; then
  echo "生产预检失败（${#FAILS[@]} 项）:" >&2
  for f in "${FAILS[@]}"; do echo "  ✗ $f" >&2; done
  exit 1
fi
echo "生产预检通过: $ENV_FILE (DOMAIN=$DOMAIN, ACME_EMAIL=$ACME_EMAIL)"
