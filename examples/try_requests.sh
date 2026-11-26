#!/usr/bin/env bash
# 试跑脚本：先启动服务（uvicorn 或 docker compose 均可），再执行本脚本。
set -euo pipefail
BASE="${BASE:-http://127.0.0.1:8000}"

for f in examples/01_basic.json examples/02_tie_optimal.json examples/03_infeasible.json; do
  echo "=== POST $f ==="
  curl -sS -X POST "$BASE/solve" \
    -H "Content-Type: application/json" \
    --data @"$f" | python3 -m json.tool
  echo
done
