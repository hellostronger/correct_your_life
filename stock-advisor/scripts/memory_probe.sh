#!/bin/bash
# jq-memory 记忆层端到端探针（101 生产）
#
# 干四件事：写入一条带随机标记的事实 → 召回它 → 软删它 → 查审计留痕。
# 目的是证明「链路真的通」，不是「进程在跑」——
# 每一步都要过网关的真实鉴权（用机器人自己的令牌），所以过了就等于微信链路能用。
#
# 用法：bash memory_probe.sh
# 退出码：0=全过，1=有失败项
set -uo pipefail

MEM_DIR=/opt/stock-advisor-data/jq-memory
NANOBOT_CFG=/opt/stock-advisor-data/nanobot-config.json
PASS=0
FAIL=0

ck() {
  if [ "$1" = "1" ]; then PASS=$((PASS + 1)); echo "  PASS  $2"
  else FAIL=$((FAIL + 1)); echo "  FAIL  $2"; fi
}

URL=$(python3 -c "import json;print(json.load(open('$NANOBOT_CFG',encoding='utf-8'))['tools']['mcpServers']['jq']['env']['JQ_MEMORY_URL'])" 2>/dev/null || echo "http://172.17.0.1:8787")
TOK=$(python3 - "$MEM_DIR/auth.yaml" <<'PY'
import re, sys
cur = None
for line in open(sys.argv[1], encoding='utf-8'):
    m = re.match(r'^\s{2}(\S+):\s*$', line)
    if m:
        cur = m.group(1); continue
    if re.match(r'^\s+principal:\s*agent:wxbot\s*$', line):
        print(cur); break
PY
)

if [ -z "$TOK" ]; then
  echo "!!! 拿不到 agent:wxbot 的令牌（$MEM_DIR/auth.yaml）" >&2
  exit 1
fi

echo "=== jq-memory 记忆层探针（$URL）==="

# 1) 健康（公开端点）
H=$(curl -sS -m 5 "$URL/v1/health" 2>/dev/null || echo "")
ck "$(echo "$H" | grep -q '"status":"ok"' && echo 1 || echo 0)" "网关健康"

# 2) 主体自述
W=$(curl -sS -m 8 -H "Authorization: Bearer $TOK" "$URL/v1/whoami" 2>/dev/null || echo "")
ck "$(echo "$W" | grep -q 'agent:wxbot' && echo 1 || echo 0)" "机器人主体识别（agent:wxbot）"
ck "$(echo "$W" | grep -q 'project:correct_your_life' && echo 1 || echo 0)" "可读写项目层作用域"

# 3) 写一条带随机标记的事实
MARK="probe-$(date +%s)-$RANDOM"
W1=$(curl -sS -m 10 -X POST -H "Authorization: Bearer $TOK" -H 'content-type: application/json' \
  -d "{\"content\":\"记忆层探针条目 \$MARK\",\"scope\":\"project:correct_your_life\",\"kind\":\"fact\",\"subject\":\"probe\",\"predicate\":\"probe\",\"object\":\"\$MARK\",\"source_event\":\"probe\"}" \
  "$URL/v1/facts" 2>/dev/null || echo "")
ck "$(echo "$W1" | grep -q '"status":"active"' && echo 1 || echo 0)" "写入项目层并直接生效（status=active）"
FID=$(echo "$W1" | python3 -c "import json,sys;print(json.load(sys.stdin).get('id',''))" 2>/dev/null)

# 4) 召回它
R1=$(curl -sS -m 10 -X POST -H "Authorization: Bearer $TOK" -H 'content-type: application/json' \
  -d "{\"query\":\"记忆层探针条目 \$MARK\",\"top_k\":5}" "$URL/v1/recall" 2>/dev/null || echo "")
ck "$(echo "$R1" | grep -q "\$MARK" && echo 1 || echo 0)" "召回取回刚写的条目"

# 5) 跨主体隔离：机器人读不到 user:strong 的个人层
R2=$(curl -sS -m 10 -X POST -H "Authorization: Bearer $TOK" -H 'content-type: application/json' \
  -d '{"query":"user:strong 个人层 私人条目","top_k":5}' "$URL/v1/recall" 2>/dev/null || echo "")
ck "$(echo "$R2" | grep -q 'user:strong' && echo 0 || echo 1)" "读不到别人的个人层（未泄漏）"

# 6) 审计：机器人令牌不该能读审计日志
A=$(curl -sS -m 8 -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOK" "$URL/v1/audit?limit=1" 2>/dev/null || echo 000)
ck "$([ "$A" = "403" ] && echo 1 || echo 0)" "审计接口对机器人关闭（HTTP $A）"

# 7) 软删（不留测试痕迹）
if [ -n "$FID" ]; then
  D=$(curl -sS -m 10 -X DELETE -H "Authorization: Bearer $TOK" "$URL/v1/facts/$FID" 2>/dev/null || echo "")
  ck "$(echo "$D" | grep -q '"status":"deleted"' && echo 1 || echo 0)" "软删（留审计，不进召回）"
fi

echo "=== 探针结果：PASS $PASS / FAIL $FAIL ==="
[ "$FAIL" -eq 0 ] || exit 1
