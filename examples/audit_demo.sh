#!/usr/bin/env bash
# 抽查 API 端到端演示：
#   建班次/首版名单 -> 回填 v1 -> 补正底稿出 v2（种子名额沿用、结论跨版携带/落选）
#   -> 底稿补正后继续回填 + 迟到的 v1 回填 -> 幂等/冲突 -> 无解补正被退回、旧版照查。
#
# 用法：先启动服务（docker compose up --build 或本地 uvicorn），再
#   bash examples/audit_demo.sh
# 环境变量：
#   BASE=http://127.0.0.1:8001 覆盖地址（默认 8000）
#   VERBOSE=1                  打印完整 JSON 响应
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
CODE="demo-2026-11-26"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AUDIT_DIR="$DIR/audit"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

say() { printf '\n\033[1;36m=== %s ===\033[0m\n' "$*"; }

# 打印响应：VERBOSE=1 时输出完整 JSON，否则输出紧凑中文摘要
show() {
  local file="$1"
  if [[ "${VERBOSE:-0}" == "1" ]]; then
    python3 -I -m json.tool --no-ensure-ascii "$file"
  else
    python3 -I "$AUDIT_DIR/summarize.py" "$file"
  fi
}

say "0. 清理可能存在的同名演示班次（首次运行 404 可忽略）"
code=$(curl -sS -o "$TMP/del.json" -w '%{http_code}' -X DELETE "$BASE/shifts/$CODE" || true)
echo "DELETE /shifts/$CODE -> HTTP $code"

say "1. 按班次保存 /solve 底稿，固定种子+三组名额抽 v1 名单"
curl -sS -o "$TMP/s1.json" -w 'HTTP %{http_code}\n' -X POST "$BASE/shifts" \
  -H "Content-Type: application/json" --data @"$AUDIT_DIR/01_create_shift.json"
show "$TMP/s1.json"

say "2. 核查员按 v1 名单回填 4 笔（a6/b6=误刷，b4/a1=过门）"
curl -sS -o "$TMP/b1.json" -w 'HTTP %{http_code}\n' \
  -X POST "$BASE/shifts/$CODE/backfills?version=1" \
  -H "Content-Type: application/json" --data @"$AUDIT_DIR/02_backfill_v1.json"
show "$TMP/b1.json"

say "3. 查看 v1 各门加权误刷率与上下限（D2 的 b4 已核、计入 v1）"
curl -sS -o "$TMP/e1.json" "$BASE/shifts/$CODE/estimates?version=1"
show "$TMP/e1.json"

say "4. 补正底稿（D2 追加 b7/b8 一进一出），沿用原种子/名额重抽 -> v2"
echo "   v1 D2-必留抽中 b4,b5；v2 该组变 4 选 2 后抽中 b5,b7："
echo "   b4 落选 -> 其结论不计入 v2；b5 仍入选；a6 等 D1 记录原样携带。"
curl -sS -o "$TMP/s2.json" -w 'HTTP %{http_code}\n' -X PUT "$BASE/shifts/$CODE/paper" \
  -H "Content-Type: application/json" --data @"$AUDIT_DIR/03_correct_paper.json"
show "$TMP/s2.json"

say "5. 底稿补正后回填 v2 新名单（b7、a8；a6 重复回填同结论只计一次）"
curl -sS -o "$TMP/b2.json" -w 'HTTP %{http_code}\n' \
  -X POST "$BASE/shifts/$CODE/backfills?version=2" \
  -H "Content-Type: application/json" --data @"$AUDIT_DIR/05_backfill_after_correction.json"
show "$TMP/b2.json"

say "6. 迟到结论：换版后仍回填自己手里的旧版 v1 名单（b5=误刷）"
echo "   b5 身份（原记录号+门+方向）在 v2 相同且仍入选，故自动计入 v2。"
curl -sS -o "$TMP/b3.json" -w 'HTTP %{http_code}\n' \
  -X POST "$BASE/shifts/$CODE/backfills?version=1" \
  -H "Content-Type: application/json" --data @"$AUDIT_DIR/04_late_backfill_on_v1.json"
show "$TMP/b3.json"

say "7. 同一笔回填相反结论（a6 改判过门）-> 409 退回"
curl -sS -o "$TMP/conflict.json" -w 'HTTP %{http_code}\n' \
  -X POST "$BASE/shifts/$CODE/backfill" \
  -H "Content-Type: application/json" --data @"$AUDIT_DIR/06_conflict.json"
show "$TMP/conflict.json"

say "8. 同一生效版 v2 的名单+估值联合视图"
curl -sS -o "$TMP/audit.json" "$BASE/shifts/$CODE/audit"
show "$TMP/audit.json"

say "9. 补正成无解底稿 -> 422 退回；当前生效版仍是 v2，名单估值照查"
curl -sS -o "$TMP/bad.json" -w 'HTTP %{http_code}\n' -X PUT "$BASE/shifts/$CODE/paper" \
  -H "Content-Type: application/json" --data @"$AUDIT_DIR/07_correction_infeasible.json"
show "$TMP/bad.json"

say "10. 再查 /audit 确认仍是 version=2"
curl -sS "$BASE/shifts/$CODE/audit" | python3 -c "
import sys, json
d = json.load(sys.stdin)
assert d['version'] == d['list']['version'] == d['estimates']['version'] == 2
print('OK: version/list.version/estimates.version =', d['version'])
print('summary =', d['summary'])
"

say "完成。设 VERBOSE=1 可看完整 JSON；交互式文档：$BASE/docs"
