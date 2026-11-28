#!/usr/bin/env bash
# Two-instance demo: both API instances share one SQLite database.
#
#   BASE_A / BASE_B default to the two docker-compose services.
#   Demonstrates interleaved confirmations, 409 on a repeated entry,
#   and 422 for an impossible confirmation.
set -euo pipefail

BASE_A="${BASE_A:-http://127.0.0.1:8000}"
BASE_B="${BASE_B:-http://127.0.0.1:8001}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

pretty() { python3 -c 'import sys,json; print(json.dumps(json.load(sys.stdin), ensure_ascii=False, indent=2))'; }
summary() {
  python3 -c '
import sys, json
d = json.load(sys.stdin)
print(json.dumps({
    "revision": d["revision"],
    "status": d["status"],
    "selected_options": [e["selected_option"] for e in d["events"]],
    "passed": d["result"]["qualified"],
    "unresolved": d["result"]["counts"]["unresolved_ambiguous_substitutions"],
}, ensure_ascii=False, indent=2))
'
}

echo "== 1. 两个实例的健康检查（共用同一数据库）=="
echo -n "api-1: "; curl -fsS "$BASE_A/health"; echo
echo -n "api-2: "; curl -fsS "$BASE_B/health"; echo

echo "== 2. 在实例 1 提交换人表 =="
CREATED=$(curl -fsS -X POST "$BASE_A/submissions" \
  -H 'Content-Type: application/json' -d @"$HERE/sheet.json")
ID=$(echo "$CREATED" | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')
echo "$CREATED" | summary
echo "submission id = $ID"

echo "== 3. 两个实例同时补记不同事件（事件 0 / 事件 2）=="
curl -fsS -X POST "$BASE_A/submissions/$ID/confirmations" \
  -H 'Content-Type: application/json' -d '{"event_index":0,"option":1}' \
  -o /tmp/confirm_a.json -w 'api-1 -> HTTP %{http_code}\n' &
curl -fsS -X POST "$BASE_B/submissions/$ID/confirmations" \
  -H 'Content-Type: application/json' -d '{"event_index":2,"option":2}' \
  -o /tmp/confirm_b.json -w 'api-2 -> HTTP %{http_code}\n' &
wait
echo "-- api-1 返回 --"; summary < /tmp/confirm_a.json
echo "-- api-2 返回 --"; summary < /tmp/confirm_b.json

echo "== 4. 两笔补记都保存：从实例 2 读取详情 =="
curl -fsS "$BASE_B/submissions/$ID" | summary

echo "== 5. 重复补记同一事件 → 409 =="
CODE=$(curl -s -o /tmp/dup.json -w '%{http_code}' -X POST \
  "$BASE_B/submissions/$ID/confirmations" \
  -H 'Content-Type: application/json' -d '{"event_index":0,"option":1}')
echo "HTTP $CODE"; cat /tmp/dup.json; echo

echo "== 6. 无解补记 → 422，且记录与修订号不变 =="
IMPOSSIBLE=$(curl -fsS -X POST "$BASE_A/submissions" \
  -H 'Content-Type: application/json' -d '{
    "roster":["A","B","C","D","E","F","G","H"],
    "starters":["A","B","C","D","E"],
    "total_seconds":1000,"target_player":"B","required_seconds":500,
    "events":[{"kind":"substitution","time":100,"pairs":[
      {"off_player":"B","on_player":"F"},
      {"off_player":"G","on_player":"F"}]}]}')
IMP_ID=$(echo "$IMPOSSIBLE" | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')
BEFORE=$(curl -fsS "$BASE_B/submissions/$IMP_ID" | summary)
CODE=$(curl -s -o /tmp/inf_confirm.json -w '%{http_code}' -X POST \
  "$BASE_B/submissions/$IMP_ID/confirmations" \
  -H 'Content-Type: application/json' -d '{"event_index":0,"option":2}')
echo "HTTP $CODE"; cat /tmp/inf_confirm.json; echo
AFTER=$(curl -fsS "$BASE_A/submissions/$IMP_ID" | summary)
echo "-- 422 前 --"; echo "$BEFORE"
echo "-- 422 后 --"; echo "$AFTER"
[ "$BEFORE" = "$AFTER" ] && echo "记录、结果与 revision 均未改变" || { echo "记录被修改了！"; exit 1; }

echo "== 7. 打开 $BASE_A/docs 与 $BASE_B/docs 在浏览器里继续演示 =="
