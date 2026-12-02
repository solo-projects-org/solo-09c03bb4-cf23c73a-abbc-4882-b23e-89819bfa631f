#!/usr/bin/env bash
# 换序重启 + 跨组更正 试跑（依赖 curl 与 docker compose，jq 可选）。
# 用法：
#   bash scripts/reorder_correction_demo.sh
#
# 演示修复点：
#   1) 以 COMMON_QUESTIONS="q1,q2" 启动并录入 44 人样本，试算出数；
#   2) 只调换题号顺序（"q2,q1"）重启、沿用原数据卷，试算结果不变、不误报缺样；
#   3) 换序后补录同组成绩，汇总归入同一组，试算使用全部样本；
#   4) 跨卷跨组更正只移动该考生的一份计数，成绩与汇总一起生效。
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
jqf() { if command -v jq >/dev/null; then jq .; else cat; fi; }
post() { curl -sS -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"; }
get()  { curl -sS "$BASE$1"; }

wait_healthy() {
  for _ in $(seq 1 60); do
    if curl -sf "$BASE/health" >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  echo "服务未在 60s 内就绪" >&2
  exit 1
}

rec() { # rec <exam_id> <paper> <total> <q1> <q2>
  post /records "$(printf '{"exam_id":"%s","paper":"%s","total_score":%s,"common_scores":{"q1":%s,"q2":%s}}' "$1" "$2" "$3" "$4" "$5")" >/dev/null
}

trial() {
  post /trials/equate '{
    "paper_a_cutoff": 100,
    "reference_groups": [
      {"common_scores": {"q1": 60, "q2": 70}, "reference_count": 1000},
      {"common_scores": {"q1": 80, "q2": 90}, "reference_count": 2000}
    ]
  }'
}

seed() {
  # 甲卷 g(60,70)：90×4、110×6；g(80,90)：100×9、120×3
  for id in A01 A02 A03 A04; do rec "$id" A 90 60 70; done
  for id in A05 A06 A07 A08 A09 A10; do rec "$id" A 110 60 70; done
  for id in A11 A12 A13 A14 A15 A16 A17 A18 A19; do rec "$id" A 100 80 90; done
  for id in A20 A21 A22; do rec "$id" A 120 80 90; done
  # 乙卷 g(60,70)：80×3、100×7；g(80,90)：90×6、110×6
  for id in B01 B02 B03; do rec "$id" B 80 60 70; done
  for id in B04 B05 B06 B07 B08 B09 B10; do rec "$id" B 100 60 70; done
  for id in B11 B12 B13 B14 B15 B16; do rec "$id" B 90 80 90; done
  for id in B17 B18 B19 B20 B21 B22; do rec "$id" B 110 80 90; done
}

echo "== 1. 以 COMMON_QUESTIONS=q1,q2 启动（构建镜像） =="
COMMON_QUESTIONS="q1,q2" docker compose up -d --build
wait_healthy
get /health | jqf

echo "== 2. 录入 44 人样本并试算（预期乙卷对应分 100，F_A(100)=19/30≈0.6333） =="
seed
trial | jqf

echo "== 3. 只调换题号顺序重启：COMMON_QUESTIONS=q2,q1，沿用原数据卷 =="
COMMON_QUESTIONS="q2,q1" docker compose up -d
wait_healthy
get /health | jqf

echo "== 4. 换序后再试算：应与第 2 步完全一致（修复前此处 409 误报缺样） =="
trial | jqf

echo "== 5. 换序后补录同组成绩 A23（甲卷 105，q1=60,q2=70）：归入同一组 =="
post /records '{"exam_id":"A23","paper":"A","total_score":105,"common_scores":{"q1":60,"q2":70}}' | jqf
echo "-- 汇总中甲卷 g(60,70) 应为 90×4、105×1、110×6（修复前会被拆成两组） --"
get /summary | jqf
echo "-- 再试算：F_A(100)=1/3×4/11+2/3×9/12=41/66≈0.6212，乙卷对应分仍为 100 --"
trial | jqf

echo "== 6. 跨卷跨组更正：A23 由 (甲卷, g(60,70), 105) 改为 (乙卷, g(80,90), 115) =="
post /records '{"exam_id":"A23","paper":"B","total_score":115,"common_scores":{"q1":80,"q2":90}}' | jqf
echo "-- 汇总只移动这一份计数：甲卷 g(60,70) 105 分格 -1，乙卷 g(80,90) 115 分格 +1 --"
get /summary | jqf
echo "-- 更正后再试算：F_A(100) 回到 19/30，乙卷对应分仍为 100 --"
trial | jqf

echo "== 7. 查单个考生（更正后的 A23） =="
get /records/A23 | jqf

echo "试跑完成。恢复单题默认配置：docker compose up -d"
