#!/bin/bash
# jq-memory 记忆层部署（101 生产）：网关容器 + nanobot 的 MCP 注册。
#
# 为什么单独一个脚本：
#   记忆层是**可选组件** —— 它挂了只是机器人少 5 个记忆工具（memory_mcp.py 报错），
#   机器人其它功能照常。所以它不该绑死在应用发版流程里，也不该让发版失败。
#   需要时单独跑它即可修好记忆层，不必重发整个应用。
#
# 用法：
#   bash memory_101.sh deploy [构建上下文目录]   # 建/换网关容器 + 写 nanobot-config + 自检
#   bash memory_101.sh verify                     # 只自检（不改动任何东西）
#
# 依赖（都在宿主上，不在镜像里、不在 git 里）：
#   /opt/stock-advisor-data/jq-memory/policy.yaml   授权策略
#   /opt/stock-advisor-data/jq-memory/auth.yaml     令牌 → 主体 绑定
#   /opt/stock-advisor-data/nanobot-config.json     agent 配置（要往里加 MCP 注册）
#
# 拓扑：网关跑在宿主（docker --network host），**只绑 docker0 的 IP** ——
#   容器 → 172.17.0.1:8787 通（机器人访问），公网 IP → 超时（不暴露公网）。
#   实测见 AGENTS.md「记忆层接进微信机器人」一节。
set -euo pipefail

ACTION="${1:-deploy}"
CTX="${2:-}"

MEM_DIR=/opt/stock-advisor-data/jq-memory
MEM_NAME=jq-memory
MEM_IMG="${MEM_IMG:-jq-memory:1.0.0}"
MEM_PORT="${MEM_PORT:-8787}"
NANOBOT_CFG=/opt/stock-advisor-data/nanobot-config.json
APP_NAME=stock-advisor
# 桥脚本在**容器内**的路径。
# 默认：应用镜像里那份（/opt/stock-advisor/mcp/memory_mcp.py）；
# 过渡期（先接记忆层、还没发版带镜像里的桥）：指向数据卷里的那份
#   MEM_BRIDGE=/opt/stock-advisor/data/mcp/memory_mcp.py
MEM_BRIDGE="${MEM_BRIDGE:-/opt/stock-advisor/mcp/memory_mcp.py}"
# 绑定地址：docker0 的 IP（容器能访问，公网访问不到）
MEM_BIND="${MEM_BIND:-$(ip -4 addr show docker0 2>/dev/null | awk '/inet/{print $2}' | cut -d/ -f1)}"
[ -n "$MEM_BIND" ] || MEM_BIND=172.17.0.1

log() { echo "[memory] $*"; }
fail() { echo "[memory] !!! $*" >&2; }

# ---------------------------------------------------------------- 工具

# 从 auth.yaml 里取某个主体的令牌（真令牌只存在这一份文件里）
token_for() {
  python3 - "$MEM_DIR/auth.yaml" "$1" <<'PY'
import re, sys
path, principal = sys.argv[1], sys.argv[2]
cur = None
for line in open(path, encoding='utf-8'):
    m = re.match(r'^\s{2}(\S+):\s*$', line)
    if m:
        cur = m.group(1)
        continue
    m = re.match(r'^\s+principal:\s*(\S+)\s*$', line)
    if m and m.group(1) == principal:
        print(cur)
        break
PY
}

# ---------------------------------------------------------------- 预检

preflight() {
  for f in policy.yaml auth.yaml; do
    if [ ! -f "$MEM_DIR/$f" ]; then
      fail "缺少 $MEM_DIR/$f"
      echo "  记忆层未安装：把 policy.yaml / auth.yaml 放到 $MEM_DIR/ 再跑本脚本。" >&2
      echo "  模板见仓库 memory/auth.example.yaml（真令牌不要入库）。" >&2
      exit 1
    fi
  done
  if [ ! -f "$NANOBOT_CFG" ]; then
    fail "缺少 agent 配置 $NANOBOT_CFG（nanobot 没有它就没有任何 MCP 工具）"
    exit 1
  fi
  log "预检通过：策略/令牌/agent 配置都在"
}

# ---------------------------------------------------------------- 镜像

ensure_image() {
  if docker image inspect "$MEM_IMG" >/dev/null 2>&1; then
    if [ "${MEM_REBUILD:-0}" = "1" ]; then
      log "MEM_REBUILD=1 —— 删掉旧镜像重建（改了 Dockerfile/启动器时用）"
      docker rm -f "$MEM_NAME" >/dev/null 2>&1 || true
      docker rmi -f "$MEM_IMG" >/dev/null 2>&1 || true
    else
      log "镜像已存在：$MEM_IMG（要重建加 MEM_REBUILD=1）"
      return 0
    fi
  fi
  if [ -z "$CTX" ] || [ ! -d "$CTX/jq-memory" ]; then
    fail "没有镜像 $MEM_IMG，构建上下文里也没有 jq-memory/ 源码目录"
    echo "  构建上下文需含：jq-memory/（jq-memory 源码）+ memory/Dockerfile.gateway" >&2
    echo "  例：bash memory_101.sh deploy /tmp/ctx" >&2
    exit 1
  fi
  log "构建镜像 $MEM_IMG（上下文 $CTX）"
  # npm 源用国内镜像（宿主 registry.npmjs.org 走不通；npmmirror 实测 200）
  docker build -f "$CTX/memory/Dockerfile.gateway" -t "$MEM_IMG" "$CTX"
}

# ---------------------------------------------------------------- 容器

deploy_container() {
  log "重建网关容器（--network host，只绑 $MEM_BIND）"
  docker rm -f "$MEM_NAME" >/dev/null 2>&1 || true
  docker run -d --name "$MEM_NAME" --restart unless-stopped \
    --network host \
    -v "$MEM_DIR:/data" \
    -e JQ_MEMORY_POLICY=/data/policy.yaml \
    -e JQ_MEMORY_AUTH=/data/auth.yaml \
    -e JQ_MEMORY_DB=/data/memory.db \
    -e JQ_MEMORY_PORT="$MEM_PORT" \
    -e JQ_MEMORY_BIND="$MEM_BIND" \
    --log-opt max-size=10m --log-opt max-file=3 \
    "$MEM_IMG" >/dev/null

  for i in $(seq 1 30); do
    sleep 1
    if curl -fsS -m 3 "http://$MEM_BIND:$MEM_PORT/v1/health" >/dev/null 2>&1; then
      log "网关就绪：http://$MEM_BIND:$MEM_PORT"
      return 0
    fi
    if [ "$(docker inspect -f '{{.State.Status}}' "$MEM_NAME" 2>/dev/null || echo gone)" = "exited" ]; then
      fail "网关容器退出了，日志："
      docker logs --tail 40 "$MEM_NAME" 2>&1 | tail -40
      exit 1
    fi
  done
  fail "网关 30 秒内没就绪，日志："
  docker logs --tail 40 "$MEM_NAME" 2>&1 | tail -40
  exit 1
}

# ---------------------------------------------------------------- nanobot 注册

patch_nanobot_config() {
  local token
  token="$(token_for agent:wxbot)"
  if [ -z "$token" ]; then
    fail "auth.yaml 里没有 principal: agent:wxbot 的令牌"
    exit 1
  fi
  log "给 nanobot-config.json 加 tools.mcpServers.jq（令牌取自 auth.yaml，不落 git）"
  cp -a "$NANOBOT_CFG" "$NANOBOT_CFG.bak.$(date +%m%d-%H%M%S)"
  TOKEN="$token" MEM_URL="http://$MEM_BIND:$MEM_PORT" MEM_BRIDGE="$MEM_BRIDGE" python3 - "$NANOBOT_CFG" <<'PY'
import json, os, sys

path = sys.argv[1]
token = os.environ['TOKEN']
url = os.environ['MEM_URL']
bridge = os.environ['MEM_BRIDGE']

with open(path, encoding='utf-8') as fh:
    cfg = json.load(fh)

tools = cfg.setdefault('tools', {})
servers = tools.setdefault('mcpServers', {})
servers['jq'] = {
    'command': '/opt/nanobot-venv/bin/python',
    'args': [os.environ['MEM_BRIDGE']],
    'env': {
        'JQ_MEMORY_URL': url,
        'JQ_MEMORY_TOKEN': token,
        'NO_PROXY': '*',
        'no_proxy': '*',
        'PYTHONIOENCODING': 'utf-8',
    },
    'toolTimeout': 30,
}

tmp = path + '.tmp'
with open(tmp, 'w', encoding='utf-8') as fh:
    json.dump(cfg, fh, ensure_ascii=False, indent=2)
os.replace(tmp, path)
print('  已写入 tools.mcpServers.jq ->', url)
PY
}

# ---------------------------------------------------------------- 自检

verify() {
  local rc=0
  log "自检："
  if curl -fsS -m 5 "http://$MEM_BIND:$MEM_PORT/v1/health" >/dev/null 2>&1; then
    echo "  ok   网关健康 http://$MEM_BIND:$MEM_PORT"
  else
    echo "  !!! 网关不可达 http://$MEM_BIND:$MEM_PORT"
    rc=1
  fi

  # 公网不该能访问（只绑 docker0 IP 的意义就在这）。
  # ⚠️ curl 连不上时自己会打印 000 并返回非 0 —— 用 || true 收尾，
  #    别再 || echo 000，否则拼成 "000000"，把「不通」误判成「绑定地址不对」。
  local pub
  pub="$(curl -sS -m 3 -o /dev/null -w '%{http_code}' "http://$(hostname -I | awk '{print $1}'):$MEM_PORT/v1/health" 2>/dev/null || true)"
  pub="${pub:-000}"
  if [ "$pub" = "000" ]; then
    echo "  ok   公网访问不通（只绑 docker0 IP）"
  else
    echo "  !!! 公网访问返回 $pub —— 绑定地址不对？"
    rc=1
  fi

  if python3 -c "
import json,sys
c=json.load(open('$NANOBOT_CFG',encoding='utf-8'))
s=c.get('tools',{}).get('mcpServers',{}).get('jq')
assert s and s['args'][0].endswith('memory_mcp.py') and s['env']['JQ_MEMORY_TOKEN']
assert s['env']['JQ_MEMORY_URL'].startswith('http://')
" 2>/dev/null; then
    echo "  ok   nanobot-config.json 已注册 jq MCP"
  else
    echo "  !!! nanobot-config.json 缺 tools.mcpServers.jq"
    rc=1
  fi

  if docker ps --format '{{.Names}}' | grep -qx "$APP_NAME"; then
    if docker exec "$APP_NAME" sh -c "test -f $MEM_BRIDGE" 2>/dev/null; then
      echo "  ok   容器里桥脚本在位（$MEM_BRIDGE）"
    else
      echo "  !!! 容器里缺 $MEM_BRIDGE（应用镜像还没带上这次改动？）"
      rc=1
    fi
    if docker exec "$APP_NAME" sh -c "curl -fsS -m 5 http://$MEM_BIND:$MEM_PORT/v1/health" >/dev/null 2>&1; then
      echo "  ok   容器能访问网关"
    else
      echo "  !!! 容器访问不到网关（网络/绑定地址问题）"
      rc=1
    fi
  else
    echo "  --   $APP_NAME 没在跑，跳过容器侧检查"
  fi
  return $rc
}

# ---------------------------------------------------------------- 主流程

case "$ACTION" in
  deploy)
    preflight
    ensure_image
    deploy_container
    patch_nanobot_config
    verify || true
    log "记忆层部署完成（改动 nanobot-config.json 后要重启 $APP_NAME 才生效）"
    ;;
  verify)
    verify
    ;;
  *)
    echo "用法: bash memory_101.sh [deploy|verify] [构建上下文目录]" >&2
    exit 2
    ;;
esac
