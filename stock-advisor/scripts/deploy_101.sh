#!/bin/bash
# 101 生产部署：从 ghcr 拉镜像 -> 换容器 -> 健康检查 -> 失败自动回滚
#
# 用法（由 GitHub Actions 的 deploy job 调用）：
#   scp deploy_101.sh + token 文件到 101，然后
#   bash /tmp/deploy_101.sh ghcr.io/hellostronger/stock-advisor:<sha>
#
# 纪律：
# - 只加不改：容器只换 image，挂载/端口/env 与现网完全一致
# - 旧容器改名保留（不删），出问题一条命令回滚
# - 健康检查不过就自动回滚，不留半死不活的服务
# - **拉镜像之前必须先算磁盘**：101 只有 40G 且常年 97% 满
#   （容器 RW 层 + 别人的服务占了 36G），写死阈值要么放行拉不动的部署，
#   要么把「其实拉得动」的部署挡在门外。正确做法是按镜像**实际体积**算。
set -euo pipefail

IMG="${1:?用法: deploy_101.sh <镜像引用>}"
TOKEN_FILE=/tmp/.ghtoken
NAME=stock-advisor
BAK="stock-advisor-bak-$(date +%m%d-%H%M)"

echo "=== 目标镜像: $IMG ==="

# ---- 清理旧备份容器 + 悬空镜像/构建缓存 ----
# 旧备份容器（stock-advisor-bak-*）的唯一用途是回滚；每次部署都会新建一个，
# 老的留着只会把磁盘吃光（旧镜像 2.1GB/个，101 只剩 1~2G）。
echo "=== 清理旧备份容器（本次部署会新建一个）==="
for c in $(docker ps -a --filter "name=^${NAME}-bak-" --format "{{.Names}}" 2>/dev/null); do
  echo "  移除: $c"
  docker rm -f "$c" >/dev/null 2>&1 || true
done
docker image prune -a -f >/dev/null 2>&1 || true
docker builder prune -af >/dev/null 2>&1 || true
echo "  清理后磁盘："
df -h / | tail -1

# ---- 登录 ghcr（token 由 CI 传入，用完即删）----
if [ -f "$TOKEN_FILE" ]; then
  # 用 stdin 传密码，避免令牌出现在进程参数里
  if ! printf '%s' "$(cat $TOKEN_FILE)" | docker login ghcr.io -u "${GHCR_USER:-hello_stronger}" --password-stdin >/dev/null 2>&1; then
    echo "!! ghcr 登录失败（尝试匿名拉取）"
  fi
  rm -f $TOKEN_FILE
fi

# ---- 磁盘预检：按镜像实际体积算 ----
# 为什么不写死阈值：
#   * 写死 4GB  => 101 只剩 2.5G 时会把「其实拉得动」的部署直接挡掉；
#   * 写死 2GB  => 拉层中途 no space，留一地半截层。
# 101 实测：镜像压缩 819MB、落盘约 2.05GB、拉层峰值约 2.33GB ⇒ 需要 ≥2.4GB。
# 正确做法：从 manifest 读出各层**压缩**总体积（精确值），按实测压缩比换算成
# 落盘（解压后）体积，再加上「最大层压缩包与解压结果短暂并存」的临时空间。
# 实测压缩比：镜像压缩 819MB -> 落盘约 2.05GB（比值 2.5）。
COMPRESSED_MB=$(docker manifest inspect --verbose "$IMG" 2>/dev/null | python3 -c '
import json,sys
try:
    d=json.load(sys.stdin)
except Exception:
    print(0); raise SystemExit
tot=0
for it in (d if isinstance(d,list) else [d]):
    m = it.get("SchemaV2Manifest") or it.get("manifest") or it
    for l in (m.get("layers") or []):
        tot += int(l.get("size",0) or 0)
print(tot//1048576)
' 2>/dev/null || echo 0)
COMPRESSED_MB=${COMPRESSED_MB:-0}
if [ "${COMPRESSED_MB}" -lt 1 ]; then
  # 读不到 manifest（网络/权限）时用保守默认值，别把闸门开成摆设
  COMPRESSED_MB=900
  echo "  (读不到 manifest 压缩体积，按默认 ${COMPRESSED_MB}MB 计算)"
fi
RATIO_NUM="${RATIO_NUM:-25}"   # 压缩比 2.5（实测 819MB 压缩 -> 2050MB 落盘）
RATIO_DEN="${RATIO_DEN:-10}"
MARGIN_MB="${MARGIN_MB:-350}"  # 拉层临时空间（最大层压缩包 278MB 与解压结果短暂并存）
REQUIRED_MB="${REQUIRED_MB:-$(( COMPRESSED_MB * RATIO_NUM / RATIO_DEN + MARGIN_MB ))}"
AVAIL_MB=$(df -BM --output=avail / | tail -1 | tr -dc '0-9')
echo "  镜像压缩体积: ${COMPRESSED_MB}MB | 落盘需要(含临时): ${REQUIRED_MB}MB | 当前可用: ${AVAIL_MB}MB"
if [ "${AVAIL_MB:-0}" -lt "${REQUIRED_MB:-999999}" ]; then
  echo "!!! 磁盘不足（需要 ${REQUIRED_MB}MB，可用 ${AVAIL_MB}MB）；中止（现网未动）"
  exit 1
fi

echo "=== 拉取镜像 ==="
docker pull "$IMG"
docker logout ghcr.io >/dev/null 2>&1 || true

echo "=== 磁盘 ==="
df -h / | tail -1

# ---- agent 配置预检 ----
# nanobot 的配置（模型凭据 + 3 个 MCP server）**不在镜像里**，也不在 git 里，
# 生产口径是烤进旧镜像；新镜像从源码自建，所以只能由宿主挂载进去。
# 缺了它，agent 就没有模型凭据和全部 MCP 工具（微信机器人直接失效）。
NANOBOT_CFG=/opt/stock-advisor-data/nanobot-config.json
if [ ! -f "$NANOBOT_CFG" ]; then
  echo "!!! 缺少 agent 配置 $NANOBOT_CFG（nanobot 会没有模型凭据与 MCP 工具）；中止（现网未动）"
  exit 1
fi
echo "  agent 配置: $NANOBOT_CFG"

# ---- 记忆层（jq-memory）：可选组件，装了就保证在位 ----
# 记忆层挂了只影响机器人那 5 个记忆工具（mcp/memory_mcp.py 报错），
# 机器人其它功能照常 —— 所以它**不挡发版**，但装了就要保证网关与 MCP 注册都在位。
# 单独成脚本（scripts/memory_101.sh）是为了记忆层能独立修，不必重发整个应用。
MEM_DIR=/opt/stock-advisor-data/jq-memory
MEM_SCRIPT="$(dirname "$0")/memory_101.sh"
if [ -f "$MEM_DIR/auth.yaml" ] && [ -f "$MEM_DIR/policy.yaml" ]; then
  echo "=== 记忆层：部署/校验 jq-memory 网关 ==="
  if [ -f "$MEM_SCRIPT" ]; then
    bash "$MEM_SCRIPT" deploy "${MEM_CTX:-}" || echo "  (记忆层部署失败；不挡发版，机器人会少 5 个记忆工具)"
  else
    echo "  (没找到 $MEM_SCRIPT，跳过；把仓库 scripts/memory_101.sh 一起上传即可)"
  fi
else
  echo "=== 记忆层：未安装（缺 $MEM_DIR/{policy,auth}.yaml），本次跳过 ==="
fi

echo "=== 停旧容器并改名保留 ==="
docker stop $NAME
docker rename $NAME $BAK
echo "备份容器：$BAK"

rollback() {
  echo "!!! 回滚到 $BAK !!!"
  docker rm -f $NAME 2>/dev/null || true
  docker rename $BAK $NAME
  docker start $NAME
  sleep 5
  docker ps --filter name=stock-advisor --format '{{.Names}} {{.Status}} {{.Image}}'
}

echo "=== 启动新容器 ==="
docker run -d --name $NAME --restart unless-stopped \
  -p 18686:8686 -p 8900:8900 \
  -v /opt/stock-advisor-data:/opt/stock-advisor/data \
  -v /opt/sa.env:/opt/.env \
  -v /opt/stock-advisor-data/config.yaml:/opt/stock-advisor/config.yaml \
  -v /opt/stock-advisor-data/nanobot-config.json:/home/svc/.nanobot/config.json \
  -e TZ=Asia/Shanghai -e PYTHONPATH=/app -e 'NO_PROXY=*' -e 'no_proxy=*' \
  -e PYTHONUNBUFFERED=1 -e PYTHONDONTWRITEBYTECODE=1 \
  -e HOME=/home/svc -e NANOBOT_SKIP_WEBUI_BUILD=1 \
  --health-cmd='curl -fsS http://127.0.0.1:8686/ || exit 1' \
  --health-interval=60s --health-timeout=15s --health-start-period=40s --health-retries=3 \
  --log-opt max-size=10m --log-opt max-file=3 --user root --workdir /opt/stock-advisor \
  "$IMG" sh -c 'python -m uvicorn app:app --host 0.0.0.0 --port 8686 --log-level info & APP=$!; /opt/nanobot-venv/bin/python -m nanobot serve --port 8900 & NANO=$!; wait $APP; echo app-exited; kill -TERM $NANO 2>/dev/null; exit 1'

echo "=== 等健康 ==="
for i in $(seq 1 40); do
  st=$(docker inspect $NAME --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}')
  echo "  [$i] $st"
  [ "$st" = "healthy" ] && break
  [ "$st" = "unhealthy" ] || [ "$st" = "exited" ] && break
  sleep 5
done

st=$(docker inspect $NAME --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}')
if [ "$st" != "healthy" ]; then
  echo "!!! 状态=$st，回滚"
  docker logs --tail 80 $NAME 2>&1 | tail -80
  rollback
  exit 1
fi

echo "=== 冒烟：新端点 + 老端点 ==="
for u in "/api/health" "/api/chip-distribution?code=600519" "/api/holder-research?code=600519" "/api/chip-pattern-backtest?code=02513" "/api/share-capital?code=02513" "/api/valuation-anchor?code=02513" "/api/t/status"; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' -m 120 "http://127.0.0.1:18686$u")
  echo "  $code  $u"
done

echo "=== agent 自检（配置挂载 + MCP 脚本 + 8900 存活）==="
docker exec $NAME sh -c 'test -f /home/svc/.nanobot/config.json && echo "  agent 配置已挂载" || echo "  !!! 缺 agent 配置"'
docker exec $NAME sh -c 'for p in /opt/stock-advisor/mcp/trading_mcp.py /opt/stock-advisor/mcp/config_mcp.py /opt/stock-advisor/mcp/demand_mcp.py; do if [ -f "$p" ]; then echo "  ok  $p"; else echo "  !!! 缺 $p"; fi; done'
echo -n "  nanobot 8900 响应码: "
docker exec $NAME sh -c 'curl -sS -o /dev/null -w "%{http_code}" -m 5 http://127.0.0.1:8900/' || echo "无响应"
echo ""

echo "=== 记忆层自检（网关 + nanobot 注册 + 容器可达）==="
if [ -f "$MEM_SCRIPT" ]; then
  bash "$MEM_SCRIPT" verify || echo "  (记忆层自检没过；机器人会少 5 个记忆工具，不影响其它功能)"
else
  echo "  -- 没找到 $MEM_SCRIPT，跳过"
fi

echo "=== 镜像 ==="
docker images --format '{{.Repository}}:{{.Tag}} {{.Size}}' | grep stock-advisor
docker ps --filter name=stock-advisor --format '{{.Names}} {{.Status}} {{.Image}}'
df -h / | tail -1
echo "=== 部署完成：$IMG ==="
echo "=== 提示：旧镜像链（2.1GB）仍被备份容器 $BAK 引用，确认稳定后执行 docker rm $BAK && docker image prune -a -f 可回收 2.1GB ==="
