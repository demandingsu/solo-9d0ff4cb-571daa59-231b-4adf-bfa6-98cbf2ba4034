#!/usr/bin/env bash
# End-to-end demo against a running API (default http://127.0.0.1:8000).
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

pretty() { python3 -c 'import sys,json; print(json.dumps(json.load(sys.stdin), ensure_ascii=False, indent=2))'; }

echo "== 1. 健康检查 =="
curl -fsS "$BASE/health"; echo

echo "== 2. 提交换人表（含两笔双候选，结论不一致）=="
CREATED=$(curl -fsS -X POST "$BASE/submissions" \
  -H 'Content-Type: application/json' \
  -d @"$HERE/sheet.json")
echo "$CREATED" | python3 -c '
import sys, json
d = json.load(sys.stdin)
r = d["result"]
print(json.dumps({
    "id": d["id"],
    "status": r["status"],
    "qualified": r["qualified"],
    "target_seconds_range": [r["target_seconds_min"], r["target_seconds_max"]],
    "counts": r["counts"],
    "min_confirmations": r["min_confirmations"],
    "clips": [
        {"event_index": c["event_index"], "time": c["time"],
         "candidates": c["candidates"]}
        for c in r["clips"]
    ],
    "message": r["message"],
}, ensure_ascii=False, indent=2))
'
ID=$(echo "$CREATED" | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')

echo "== 3. 补记最小片段中的一笔换人 =="
curl -fsS -X POST "$BASE/submissions/$ID/confirmations" \
  -H 'Content-Type: application/json' \
  -d @"$HERE/confirmation.json" | python3 -c '
import sys, json
d = json.load(sys.stdin)
r = d["result"]
print(json.dumps({"revision": d["revision"], "status": r["status"],
                  "qualified": r["qualified"],
                  "target_seconds": [r["target_seconds_min"], r["target_seconds_max"]],
                  "message": r["message"]}, ensure_ascii=False, indent=2))
'

echo "== 4. 无解提交应被拒绝（422），且不落库 =="
BEFORE=$(curl -fsS "$BASE/submissions" | python3 -c 'import sys,json; print(len(json.load(sys.stdin)))')
CODE=$(curl -s -o /tmp/infeasible.json -w '%{http_code}' -X POST "$BASE/submissions" \
  -H 'Content-Type: application/json' \
  -d '{"roster":["A","B","C","D","E","F","G","H"],"starters":["A","B","C","D","E"],
       "total_seconds":1000,"target_player":"B","required_seconds":750,
       "events":[{"kind":"substitution","time":100,"pairs":[{"off_player":"F","on_player":"G"}]}]}')
AFTER=$(curl -fsS "$BASE/submissions" | python3 -c 'import sys,json; print(len(json.load(sys.stdin)))')
echo "HTTP $CODE, 记录数 $BEFORE -> $AFTER"
python3 -m json.tool --no-ensure-ascii /tmp/infeasible.json

echo "== 5. 打开 $BASE/docs 查看交互式文档 =="
