#!/usr/bin/env bash
# 部署后冒烟：健康检查、页面深链、静态安全；配置 ADMIN_TOKEN 后额外验证上传->报告锁定->兑换->解锁->删除。
set -euo pipefail
umask 077

BASE_URL=${BASE_URL:-https://localhost}
ADMIN_TOKEN=${ADMIN_TOKEN:-}
INSECURE=${SMOKE_INSECURE:-}
TIMEOUT_SECONDS=${SMOKE_TIMEOUT_SECONDS:-20}
POLL_SECONDS=${SMOKE_POLL_SECONDS:-60}
PUBLIC_ONLY=0
NO_ADMIN=0

usage() {
  cat <<'EOF'
用法: deploy/smoke.sh [选项]
  --base-url URL      被测站点地址（默认 https://localhost，也可用 BASE_URL）
  --admin-token TOKEN 可选：配置后执行完整业务链路（也可用 ADMIN_TOKEN 环境变量）
  --secure            https 下不使用 -k（默认 https 本地自签使用 -k，也可设 SMOKE_INSECURE=0）
  --public            公网只读模式：禁止携带 ADMIN_TOKEN，仅跑只读检查与公网管理路径 404 边界检查
  --no-admin          跳过完整业务链路（即使设置了 ADMIN_TOKEN）
  -h, --help          显示帮助

公网 smoke 示例（不带 token）：
  deploy/smoke.sh --base-url https://<DOMAIN> --secure --public
完整业务链路（仅在本地 Nginx/隧道内网执行，admin 不经公网）：
  deploy/smoke.sh --base-url http://127.0.0.1:8080 --admin-token "$ADMIN_TOKEN"
完整链路会创建一个短文本合同任务并消耗 ADMIN_TOKEN 生成 1 个兑换码，随后删除该任务。
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --base-url)
      [ $# -ge 2 ] || { echo "错误：--base-url 需要参数" >&2; exit 2; }
      BASE_URL=$2
      shift 2
      ;;
    --base-url=*) BASE_URL=${1#*=}; shift ;;
    --admin-token)
      [ $# -ge 2 ] || { echo "错误：--admin-token 需要参数" >&2; exit 2; }
      ADMIN_TOKEN=$2
      shift 2
      ;;
    --admin-token=*) ADMIN_TOKEN=${1#*=}; shift ;;
    --secure) INSECURE=0; shift ;;
    --public) PUBLIC_ONLY=1; NO_ADMIN=1; shift ;;
    --no-admin) NO_ADMIN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "错误：未知参数 '$1'" >&2; usage >&2; exit 2 ;;
  esac
done

BASE_URL=${BASE_URL%/}
[ -n "$BASE_URL" ] || { echo "错误：BASE_URL 不能为空" >&2; exit 2; }
if [ "$PUBLIC_ONLY" -eq 1 ] && [ -n "$ADMIN_TOKEN" ]; then
  echo "错误：--public 公网模式禁止提供 ADMIN_TOKEN（公网管理路径应 404；管理/完整链路请用本地 Nginx 或隧道内网地址）" >&2
  exit 2
fi
command -v curl >/dev/null 2>&1 || { echo "错误：未找到 curl" >&2; exit 1; }

CURL=(curl -sS --max-time "$TIMEOUT_SECONDS")
case "$BASE_URL" in
  https://*)
    if [ "${INSECURE:-}" != "0" ]; then
      CURL+=(-k)
      echo "注意：HTTPS 冒烟默认使用 -k（允许自签证书）；生产可传 --secure。"
    fi
    ;;
esac

TMP_DIR=$(mktemp -d)
trap 'rm -rf -- "$TMP_DIR"' EXIT

PASS_COUNT=0
FAIL_COUNT=0

pass() { PASS_COUNT=$((PASS_COUNT + 1)); echo "  ✓ $1"; }
fail() { FAIL_COUNT=$((FAIL_COUNT + 1)); echo "  ✗ $1" >&2; }

fetch() {
  # fetch <输出文件> <curl 参数...> -> 打印 HTTP 状态码（连接失败输出 000）
  local out=$1
  shift
  "${CURL[@]}" -o "$out" -w '%{http_code}' "$@" 2>/dev/null || echo "000"
}

check_status() {
  # check_status <名称> <路径> <期望状态码> [必须包含的文本]
  local name=$1 path=$2 expected=$3 marker=${4:-}
  local body="$TMP_DIR/body"
  local code
  code=$(fetch "$body" "$BASE_URL$path")
  if [ "$code" != "$expected" ]; then
    fail "$name: GET $path 期望 $expected，实际 $code"
    return 0
  fi
  if [ -n "$marker" ] && ! grep -qF -- "$marker" "$body"; then
    fail "$name: GET $path 返回 $expected 但缺少内容: $marker"
    return 0
  fi
  pass "$name: GET $path -> $code"
}

check_boundary() {
  # 公网管理边界：使用 --path-as-is 保留原始路径变体，期望一律 404
  local path=$1 expected=404 out="$TMP_DIR/body" code
  code=$("${CURL[@]}" --path-as-is -o "$out" -w '%{http_code}' "$BASE_URL$path" 2>/dev/null || echo 000)
  if [ "$code" = "$expected" ]; then
    pass "公网管理边界: GET $path -> $code"
  else
    fail "公网管理边界: GET $path 期望 $expected，实际 $code"
  fi
}

json_get() {
  # json_get <op> < json文件
  # op: job_id | status | unlocked | free_high | total_risks | locked_rest | code0 | redeem_unlocked
  local op=$1
  if command -v python3 >/dev/null 2>&1; then
    python3 -c '
import json, sys
d = json.load(sys.stdin)
op = sys.argv[1]
if op == "job_id":
    print(d["job_id"])
elif op == "status":
    print(d.get("status", ""))
elif op == "unlocked":
    print(str(d["report"]["unlocked"]).lower())
elif op == "free_high":
    print(sum(1 for r in d["report"]["risks"] if not r.get("locked") and r.get("level") == "high"))
elif op == "total_risks":
    print(len(d["report"]["risks"]))
elif op == "locked_rest":
    print(sum(1 for r in d["report"]["risks"] if r.get("locked")))
elif op == "code0":
    print(d["codes"][0])
elif op == "redeem_unlocked":
    print(str(d.get("unlocked", "")).lower())
else:
    sys.exit(2)
' "$op"
  elif command -v node >/dev/null 2>&1; then
    node -e '
let s = "";
process.stdin.on("data", (c) => { s += c; });
process.stdin.on("end", () => {
  const d = JSON.parse(s);
  const op = process.argv[1];
  const map = {
    job_id: () => d.job_id,
    status: () => d.status || "",
    unlocked: () => String(d.report.unlocked).toLowerCase(),
    free_high: () => d.report.risks.filter((r) => !r.locked && r.level === "high").length,
    total_risks: () => d.report.risks.length,
    locked_rest: () => d.report.risks.filter((r) => r.locked).length,
    code0: () => d.codes[0],
    redeem_unlocked: () => String(d.unlocked || "").toLowerCase(),
  };
  if (!map[op]) process.exit(2);
  console.log(map[op]());
});
' "$op"
  else
    echo "错误：需要 python3 或 node 解析 JSON" >&2
    return 1
  fi
}

echo "冒烟目标: $BASE_URL"

echo "[1/3] 健康检查与页面深链"
check_status "API 健康" "/api/v1/health" 200 '"ok":true'
check_status "Web healthz" "/healthz" 200 '"ok":true'
check_status "首页" "/" 200 "合同避坑审查"
check_status "上传页" "/upload" 200 "上传合同"
check_status "报告深链" "/report/smoke-test-id" 200 "合同审查报告"
check_status "收银台" "/checkout" 200 "解锁完整报告"
check_status "隐私政策" "/privacy" 200 "隐私政策"

echo "[2/3] 动态配置与静态安全"
body="$TMP_DIR/body"
code=$(fetch "$body" "$BASE_URL/assets/config.js")
if [ "$code" = "200" ] && grep -qF "window.CG_CONFIG" "$body"; then
  pass "动态 config.js: GET /assets/config.js -> 200"
else
  fail "动态 config.js: GET /assets/config.js 期望 200 且含 window.CG_CONFIG，实际 $code"
fi
check_status "占位收款码" "/assets/payment-qr.svg" 200 "<svg"
check_status "禁止访问 server.mjs" "/server.mjs" 404
check_status "禁止访问 package.json" "/package.json" 404
body="$TMP_DIR/body"
qr_code=$(fetch "$body" "$BASE_URL/assets/payment-qr.jpg")
if [ "$qr_code" = "200" ] || [ "$qr_code" = "404" ]; then
  pass "收款码路径 /assets/payment-qr.jpg -> $qr_code（200=已配置私有文件，404=未配置/占位）"
else
  fail "收款码路径 /assets/payment-qr.jpg 状态异常: $qr_code"
fi

if [ "$PUBLIC_ONLY" -eq 1 ]; then
  echo "[2.1/3] 公网管理路径边界检查（必须全部 404，且不发送 admin token）"
  for p in /api/v1/admin /api/v1/admin/ /api/v1/admin/stats /api/v1/admin/foo '/api/v1/admin?x=1' //api/v1/admin /api/v1/admin%2fstats /api/v1/admin%2Fstats /api/v1/admin%252fstats /api/v1/%61dmin/stats /api/v1/Admin/stats /admin /admin/foo; do
    check_boundary "$p"
  done
fi

if [ "$NO_ADMIN" -eq 1 ]; then
  if [ "$PUBLIC_ONLY" -eq 1 ]; then
    echo "[3/3] 公网只读模式：跳过管理/完整业务链路（管理链路仅在本地/隧道内网执行）"
  else
    echo "[3/3] --no-admin：跳过管理/完整业务链路"
  fi
elif [ -z "$ADMIN_TOKEN" ]; then
  echo "[3/3] 未提供 ADMIN_TOKEN，跳过上传/报告/兑换/删除链路（设置 ADMIN_TOKEN 或 --admin-token 可启用）"
else
  echo "[3/3] 业务链路：创建任务 -> 锁定报告 -> 生成兑换码 -> 解锁 -> 删除"
  if ! command -v python3 >/dev/null 2>&1 && ! command -v node >/dev/null 2>&1; then
    fail "业务链路需要 python3 或 node 解析 JSON"
  else
    payload='{"blocks":[{"page_no":1,"text":"房屋租赁合同：押金在合同期满后不予退还。甲方有权随时单方解除本合同，乙方不得提出异议。乙方逾期付款的，应按日支付高额违约金。因本合同发生争议，乙方放弃诉讼权利。责任限制条款约定甲方不承担任何赔偿责任。"}],"filename":"smoke.txt"}'
    body="$TMP_DIR/create.json"
    code=$(fetch "$body" -X POST --form-string "text_payload=$payload" "$BASE_URL/api/v1/jobs")
    if [ "$code" != "202" ]; then
      fail "创建任务期望 202，实际 $code: $(head -c 300 "$body" 2>/dev/null || true)"
    else
      job_id=$(json_get job_id < "$body" 2>/dev/null || true)
      if [ -z "$job_id" ]; then
        fail "创建任务响应缺少 job_id"
      else
        pass "创建任务 -> 202 (job_id=$job_id)"
        status=""
        for _i in $(seq 1 "$POLL_SECONDS"); do
          body="$TMP_DIR/job.json"
          code=$(fetch "$body" "$BASE_URL/api/v1/jobs/$job_id")
          if [ "$code" != "200" ]; then
            status="http_$code"
            break
          fi
          status=$(json_get status < "$body" 2>/dev/null || true)
          [ "$status" = "done" ] && break
          [ "$status" = "failed" ] && break
          sleep 1
        done
        if [ "$status" != "done" ]; then
          fail "任务未到 done（status=${status:-unknown}）"
        else
          pass "任务完成 (status=done)"
          unlocked=$(json_get unlocked < "$body")
          free_high=$(json_get free_high < "$body")
          total=$(json_get total_risks < "$body")
          locked_rest=$(json_get locked_rest < "$body")
          pass "报告锁定状态: unlocked=$unlocked free_high=$free_high total_risks=$total locked_rest=$locked_rest"
          if [ "$unlocked" = "false" ] && [ "$free_high" = "1" ] && [ "$total" -ge 1 ]; then
            pass "未解锁报告仅 1 条完整高风险"
          else
            fail "未解锁报告状态不符合预期: unlocked=$unlocked free_high=$free_high total=$total"
          fi

          body="$TMP_DIR/codes.json"
          code=$(fetch "$body" -X POST \
            -H "X-Admin-Token: $ADMIN_TOKEN" \
            -H 'Content-Type: application/json' \
            -d '{"count":1}' \
            "$BASE_URL/api/v1/admin/redeem-codes")
          if [ "$code" != "200" ]; then
            fail "生成兑换码失败（HTTP $code）: $(head -c 300 "$body" 2>/dev/null || true)"
          else
            redeem_code=$(json_get code0 < "$body")
            pass "生成兑换码 -> 200"
            body="$TMP_DIR/redeem.json"
            code=$(fetch "$body" -X POST \
              -H 'Content-Type: application/json' \
              -d "{\"code\":\"$redeem_code\"}" \
              "$BASE_URL/api/v1/jobs/$job_id/redeem")
            redeem_unlocked=$(json_get redeem_unlocked < "$body" 2>/dev/null || true)
            if [ "$code" = "200" ] && [ "$redeem_unlocked" = "true" ]; then
              pass "兑换解锁 -> 200"
            else
              fail "兑换解锁失败（HTTP $code）: $(head -c 200 "$body" 2>/dev/null || true)"
            fi
            body="$TMP_DIR/job-unlocked.json"
            code=$(fetch "$body" "$BASE_URL/api/v1/jobs/$job_id")
            unlocked=$(json_get unlocked < "$body" 2>/dev/null || echo "unknown")
            locked_rest=$(json_get locked_rest < "$body" 2>/dev/null || echo "unknown")
            if [ "$code" = "200" ] && [ "$unlocked" = "true" ] && [ "$locked_rest" = "0" ]; then
              pass "解锁后报告 unlocked=true 且无锁定条目"
            else
              fail "解锁后报告异常: code=$code unlocked=$unlocked locked_rest=$locked_rest"
            fi
          fi
        fi
        body="$TMP_DIR/delete.json"
        code=$(fetch "$body" -X DELETE "$BASE_URL/api/v1/jobs/$job_id")
        if [ "$code" = "200" ]; then
          pass "删除任务 -> 200"
        else
          fail "删除任务期望 200，实际 $code"
        fi
        body="$TMP_DIR/gone.json"
        code=$(fetch "$body" "$BASE_URL/api/v1/jobs/$job_id")
        if [ "$code" = "404" ]; then
          pass "删除后查询 -> 404"
        else
          fail "删除后查询期望 404，实际 $code"
        fi
      fi
    fi
  fi
fi

echo
echo "冒烟结果：通过 $PASS_COUNT，失败 $FAIL_COUNT"
[ "$FAIL_COUNT" -eq 0 ]
