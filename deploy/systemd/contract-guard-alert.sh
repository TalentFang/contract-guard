#!/usr/bin/env bash
# 安装到 /usr/local/libexec/contract-guard-alert.sh（root:root 0755）。
# 由 contract-guard-backup-alert@.service 在备份失败时调用：
#   - 写 syslog/journal（tag: contract-guard-backup）
#   - 若 ALERT_WEBHOOK_URL 非空，POST JSON 到 webhook；webhook 失败再次记日志（不静默）
set -euo pipefail
unit=${1:-contract-guard-backup.service}
msg="[contract-guard] backup failed: $unit; check: journalctl -u $unit -n 100 --no-pager"
logger -t contract-guard-backup "$msg" || true
if [ -n "${ALERT_WEBHOOK_URL:-}" ]; then
  payload="{\"text\":\"$msg\"}"
  if ! curl -fsS --max-time 10 -X POST -H 'Content-Type: application/json' --data "$payload" "$ALERT_WEBHOOK_URL" >/dev/null; then
    logger -t contract-guard-backup "webhook alert failed for $unit (ALERT_WEBHOOK_URL configured)" || true
    exit 1
  fi
fi
