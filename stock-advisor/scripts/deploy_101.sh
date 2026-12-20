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
# - **拉镜像之前必须先腾磁盘**：101 常年只剩 ~1G，而镜像 ~2.1GB，
#   直接 pull 必然 "no space left on device"。
set -euo pipefail

IMG="${1:?用法: deploy_101.sh <镜像引用>}"
TOKEN_FILE=/tmp/.ghtoken
NAME=stock-advisor
BAK="stock-advisor-bak-$(date +%m%d-%H%M)"

echo "=== 目标镜像: $IMG ==="

# ---- 磁盘预检 + 清理 ----
# 旧备份容器（stock-advisor-bak-*）的唯一用途是回滚；每次部署都会新建一个，
# 老的留着只会把磁盘吃光（旧镜像 2.1GB/个，101 只剩 ~1G）。
echo "=== 清理旧备份容器（本次部署会新建一个）==="
for c in $(docker ps -a --filter "name=^@{NAME}-bak-" --format "{{.Names}}" 2>/dev/null); do
  echo "  移除: $c"
  docker rm -f "$c" >/dev/null 2>&1 || true
done
docker image prune -a -f >/dev/null 2>&1 || true
docker builder prune -af >/dev/null 2>&1 || true
echo "  清理后磁盘："
df -h / | tail -1

AVAIL_GB=$(df -BG --output=avail / | tail -1 | tr -dc '0-9')
if [ "${AVAIL_GB:-0}" -lt 4 ]; then
  echo "!!! 磁盘不足 4GB（当前 ${AVAIL_GB}GB），拉不动 ~2.1GB 的镜像；中止（现网未动）"
  exit 1
fi

# ---- 登录 ghcr（token 由 CI 传入，用完即删）----
if [ -f "$TOKEN_FILE" ]; then
  # 用 stdin 传密码，避免令牌出现在进程参数里
  if ! printf '%s' "$(cat $TOKEN_FILE)" | docker login ghcr.io -u "${GHCR_USER:-hello_stronger}" --password-stdin >/dev/null 2>&1; then
    echo "!! ghcr 登录失败（尝试匿名拉取）"
  fi
  rm -f $TOKEN_FILE
fi

echo "=== 拉取镜像 ==="
docker pull "$IMG"
docker logout ghcr.io >/dev/null 2>&1 || true

echo "=== 磁盘 ==="
df -h / | tail -1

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

docker ps --filter name=stock-advisor --format '{{.Names}} {{.Status}} {{.Image}}'
df -h / | tail -1
echo "=== 部署完成：$IMG ==="
