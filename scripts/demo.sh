#!/usr/bin/env bash
# 端到端演示：
#   1) 原试跑接口（混跑/隔离，跑完即退，保持不变）
#   2) 直载诊断（同进程在线挂/卸修正库，跑完即退）
#   3) 常驻会话（保住零点、慢试挂、采纳、换库、卸库）
# 用法: scripts/demo.sh [服务基址，默认 http://127.0.0.1:8080]
set -euo pipefail

BASE="${1:-http://127.0.0.1:8080}"
HERE="$(cd "$(dirname "$0")" && pwd)"
j() { python3 -m json.tool; }

echo "== 健康检查（含两款修正库 Build ID） =="
curl -fsS "$BASE/healthz" | j

echo
echo "== 原接口：混跑（A 先装），期望读数 20, 20, 12, 12 =="
curl -fsS -X POST "$BASE/api/runs" -H 'Content-Type: application/json' \
    --data-binary @"$HERE/../examples/mixed_a_first.json" | j

echo
echo "== 原接口：隔离，期望读数 20, 30, 12, 30 =="
curl -fsS -X POST "$BASE/api/runs" -H 'Content-Type: application/json' \
    --data-binary @"$HERE/../examples/isolated.json" | j

echo
echo "== 直载诊断：递进库（读10得13，卸库仍留映射，重装读10得14） =="
curl -fsS -X POST "$BASE/api/diagnostic" -H 'Content-Type: application/json' \
    --data-binary @"$HERE/../examples/direct_progressive.json" | j

echo
echo "== 直载诊断：清零库（读10得17，卸库无映射、零点归0，裸读10变20） =="
curl -fsS -X POST "$BASE/api/diagnostic" -H 'Content-Type: application/json' \
    --data-binary @"$HERE/../examples/direct_zero.json" | j

echo
echo "== 常驻会话：创建（A、B 各一个长驻 worker，零点隔离） =="
SID="$(curl -fsS -X POST "$BASE/api/sessions" -H 'Content-Type: application/json' \
    --data '{}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["session_id"])')"
echo "session_id=$SID"

curl -fsS -X POST "$BASE/api/sessions/$SID/ops" -H 'Content-Type: application/json' \
    --data '{"channel":"A","operation":"tare","raw_code":4}' | j

echo
echo "== 慢试挂递进库测 10（库内耗时 800ms，期望得 13，主态不变） =="
curl -fsS -X POST "$BASE/api/sessions/$SID/trials" -H 'Content-Type: application/json' \
    --data-binary @"$HERE/../examples/trial_slow.json" | j

echo
echo "== 在途后主会话立返：读 10 得 12，改 6 去皮 =="
curl -fsS -X POST "$BASE/api/sessions/$SID/ops" -H 'Content-Type: application/json' \
    --data '{"channel":"A","operation":"convert","raw_code":10}' | j
curl -fsS -X POST "$BASE/api/sessions/$SID/ops" -H 'Content-Type: application/json' \
    --data '{"channel":"A","operation":"tare","raw_code":6}' | j

echo
echo "== 采纳试挂（保住零点 6，递进库从 1 起算），连读 10 得 9、10 =="
curl -fsS -X POST "$BASE/api/sessions/$SID/accept" -H 'Content-Type: application/json' \
    --data '{"channel":"A","library":"progressive"}' | j
curl -fsS -X POST "$BASE/api/sessions/$SID/ops" -H 'Content-Type: application/json' \
    --data '{"channel":"A","operation":"convert","raw_code":10}' | j
curl -fsS -X POST "$BASE/api/sessions/$SID/ops" -H 'Content-Type: application/json' \
    --data '{"channel":"A","operation":"convert","raw_code":10}' | j

echo
echo "== 换清零库读 10 得 13，卸后无其映射，读 10 得 8 =="
curl -fsS -X POST "$BASE/api/sessions/$SID/unmount" -H 'Content-Type: application/json' \
    --data '{"channel":"A"}' | j
curl -fsS -X POST "$BASE/api/sessions/$SID/mount" -H 'Content-Type: application/json' \
    --data '{"channel":"A","library":"zero"}' | j
curl -fsS -X POST "$BASE/api/sessions/$SID/ops" -H 'Content-Type: application/json' \
    --data '{"channel":"A","operation":"convert","raw_code":10}' | j
curl -fsS -X POST "$BASE/api/sessions/$SID/unmount" -H 'Content-Type: application/json' \
    --data '{"channel":"A"}' | j
curl -fsS -X POST "$BASE/api/sessions/$SID/ops" -H 'Content-Type: application/json' \
    --data '{"channel":"A","operation":"convert","raw_code":10}' | j

echo
echo "== 会话状态（存活 PID、零点、映射库） =="
curl -fsS "$BASE/api/sessions/$SID" | j

echo
echo "== 关闭会话 =="
curl -fsS -X DELETE "$BASE/api/sessions/$SID" | j
