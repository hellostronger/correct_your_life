#!/bin/bash
# 101 本地薄层构建 + 换容器（承接 CI 传来的变更包）
#
# 为什么是「薄层」而不是完整构建：
#   * 101 从 GitHub 拉镜像只有 11.7 KB/s，runner 往 101 推也只有 6~13 KB/s
#     （2026-12-27 实测，两向都是跨境链路被掐）；
#   * 完整构建上下文（stock-advisor/ 跟踪文件 170MB）压缩后仍上百 MB ⇒ 跨境传不动；
#   * 但**变更文件**只有几百 KB ⇒ 唯一能跨过国境的东西就是「变更包」。
#   所以：GitHub 负责闸门 + 产出变更包，101 负责本地叠层构建 + 换容器。
#
# 用法：
#   bash build_101_local.sh <delta.tar.gz> <sha256> <新tag> [基础镜像tag]
#
# 环境变量（可选）：
#   DOMESTIC_REGISTRY / DOMESTIC_USER / DOMESTIC_PASSWORD
#     ⇒ 构建完把镜像 push 到国产源（101 同云内网 23MB/s，这条路是通的；
#       GitHub 往国内推不通，别搞混）。
#   PUSH_IMAGE=0 ⇒ 不 push（默认：有凭据就 push）
#   DEPLOYED_SHA   ⇒ 写进 $DATA/deployed_sha，给下一次 CI 算变更范围用
set -euo pipefail

DELTA="${1:?用法: build_101_local.sh <delta.tar.gz> <sha256> <tag> [base]}"
SHA="${2:?缺少 sha256}"
TAG="${3:?缺少目标 tag}"
BASE_OVERRIDE="${4:-}"

# ---- 国产源（腾讯云 TCR）凭据：环境变量优先，其次读 101 上的凭据文件 ----
# 凭据文件固定在 root-only 路径，**不进 git、不进镜像、不在命令行里出现**：
#   /opt/stock-advisor-data/domestic_registry.env
#   内容三行：DOMESTIC_REGISTRY / DOMESTIC_USER / DOMESTIC_PASSWORD
CRED_FILE=${DOMESTIC_CRED_FILE:-/opt/stock-advisor-data/domestic_registry.env}
if [ -z "${DOMESTIC_REGISTRY:-}" ] && [ -f "$CRED_FILE" ]; then
  # shellcheck disable=SC1090
  . "$CRED_FILE"
  echo "=== 已载入国产源凭据: $CRED_FILE ==="
fi
# 镜像在国产源里的路径：<实例域名>/<命名空间>/<仓库>
DOMESTIC_REPO_PATH=${DOMESTIC_REPO_PATH:-stockadvisor/app}

NAME=stock-advisor
BAK="${NAME}-bak-$(date +%m%d-%H%M)"
WORK=/tmp/_build_$(date +%s)
DATA=/opt/stock-advisor-data

echo "=== 变更包: $DELTA ==="
echo "=== 目标镜像: $TAG ==="

# ---- 1. 校验完整性 ----
if [ ! -f "$DELTA" ]; then echo "!!! 找不到变更包 $DELTA"; exit 1; fi
echo "$SHA  $DELTA" | sha256sum -c - || { echo "!!! sha256 不匹配，中止（现网未动）"; exit 1; }
SZ=$(stat -c %s "$DELTA")
echo "  校验通过，大小 $((SZ/1024)) KB"

# ---- 2. 解包 + 校验变更范围 ----
mkdir -p "$WORK/ctx"
tar -xzf "$DELTA" -C "$WORK/ctx"
echo "  变更文件:"
( cd "$WORK/ctx" && find . -type f | sed 's|^\./|    |' )

# 只允许 stock-advisor/ 下的文件：COPY 映射固定为 /opt/stock-advisor/
BAD=$( cd "$WORK/ctx" && find . -type f ! -path './stock-advisor/*' | head -5 || true )
if [ -n "$BAD" ]; then
  echo "!!! 变更包含 stock-advisor/ 之外的文件（薄层覆盖不到，需要完整构建）："
  echo "$BAD"
  echo "    完整构建在 101 上不可行（构建上下文 170MB，跨境 13KB/s）⇒ 改用人工叠层。"
  exit 1
fi
# 依赖变了 ⇒ 薄层不够（镜像里已装好的包不会跟着变）
DEPS=$( cd "$WORK/ctx" && find . -type f \( -name 'requirements*.txt' -o -name 'Dockerfile*' \) || true )
if [ -n "$DEPS" ]; then
  echo "!!! 变更涉及依赖/构建文件（$DEPS）⇒ 薄层不足以生效，需完整构建"
  exit 1
fi

# ---- 3. 基础镜像 = 当前正在跑的镜像 ----
# 关键：别的会话也会发版，基础镜像必须取**现网正在跑的那一个**，
# 否则会把别人已经上线的改动覆盖掉。
if [ -n "$BASE_OVERRIDE" ]; then
  BASE="$BASE_OVERRIDE"
else
  BASE=$(docker inspect -f '{{.Config.Image}}' "$NAME")
fi
echo "=== 基础镜像: $BASE ==="
docker image inspect "$BASE" >/dev/null 2>&1 || { echo "!!! 基础镜像不存在"; exit 1; }
BASE_LAYERS=$(docker inspect -f '{{len .RootFS.Layers}}' "$BASE")
echo "  基础镜像层数: $BASE_LAYERS / 128"

# ---- 4. 磁盘预检（薄层很轻，但要给 docker build 留落盘空间）----
AVAIL_MB=$(df -BM --output=avail / | tail -1 | tr -dc '0-9')
NEED_MB=$(( SZ / 1048576 * 4 + 300 ))
echo "  可用 ${AVAIL_MB}MB / 需要约 ${NEED_MB}MB"
if [ "${AVAIL_MB:-0}" -lt "$NEED_MB" ]; then
  echo "!!! 磁盘不足，中止（现网未动）"; exit 1
fi

# ---- 5. 构建薄层 ----
cat > "$WORK/ctx/Dockerfile.delta" <<EOF
FROM $BASE
COPY stock-advisor/ /opt/stock-advisor/
EOF
echo "=== docker build ==="
docker build -f "$WORK/ctx/Dockerfile.delta" -t "$TAG" "$WORK/ctx"

# ---- 6. 换容器前先验代码（语法级冒烟，避免把坏代码推上线）----
echo "=== 预检新镜像里的代码 ==="
docker run --rm --entrypoint python "$TAG" -c "
import ast, pathlib, sys
root = pathlib.Path('/opt/stock-advisor')
files = list(root.glob('*.py')) + list(root.glob('mcp/*.py')) + list(root.glob('scripts/*.py'))
bad = []
for p in files:
    try:
        # utf-8-sig：镜像里有些文件带 BOM（U+FEFF），直接 utf-8 读会报
        # invalid non-printable character —— 那是**误报**，不是语法错。
        src = p.read_text(encoding='utf-8-sig', errors='replace').lstrip('\ufeff')
        ast.parse(src)
    except SyntaxError as e:
        bad.append('%s: %s' % (p, e))
print('checked', len(files), 'files')
if bad:
    print(chr(10).join(bad)); sys.exit(1)
print('syntax OK')
"

# ---- 7. 换容器（参数与现网完全一致，只加不改）----
echo "=== 停旧容器并改名保留 ==="
docker stop "$NAME"
docker rename "$NAME" "$BAK"
echo "  备份容器：$BAK"

rollback() {
  echo "!!! 回滚到 $BAK !!!"
  docker rm -f "$NAME" 2>/dev/null || true
  docker rename "$BAK" "$NAME"
  docker start "$NAME"
  sleep 5
  docker ps --filter name=stock-advisor --format '{{.Names}} {{.Status}} {{.Image}}'
}

echo "=== 启动新容器 ==="
docker run -d --name "$NAME" --restart unless-stopped \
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
  "$TAG" sh -c 'python -m uvicorn app:app --host 0.0.0.0 --port 8686 --log-level info & APP=$!; /opt/nanobot-venv/bin/python -m nanobot serve --port 8900 & NANO=$!; wait $APP; echo app-exited; kill -TERM $NANO 2>/dev/null; exit 1'

echo "=== 等健康 ==="
for i in $(seq 1 40); do
  st=$(docker inspect "$NAME" --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}')
  echo "  [$i] $st"
  [ "$st" = "healthy" ] && break
  { [ "$st" = "unhealthy" ] || [ "$st" = "exited" ]; } && break
  sleep 5
done
st=$(docker inspect "$NAME" --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}')
if [ "$st" != "healthy" ]; then
  echo "!!! 状态=$st，回滚"
  docker logs --tail 80 "$NAME" 2>&1 | tail -80
  rollback
  exit 1
fi

# ---- 8. 冒烟：老端点 + 新端点 ----
echo "=== 冒烟 ==="
for u in "/api/health" "/api/watchlist" "/api/quotes" "/api/t/status" "/api/event-impacts?event_key=S.6088"; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' -m 60 "http://127.0.0.1:18686$u" || echo ERR)
  echo "  $code  $u"
done
echo "  agent 8900: $(docker exec "$NAME" sh -c 'curl -sS -o /dev/null -w "%{http_code}" -m 5 http://127.0.0.1:8900/' || echo 无响应)"

# ---- 9. 记录已部署版本（给下一次 CI 算变更范围用）----
if [ -n "${DEPLOYED_SHA:-}" ]; then
  printf '%s' "$DEPLOYED_SHA" > "$DATA/deployed_sha" 2>/dev/null || true
  printf '%s' "$TAG" > "$DATA/deployed_image" 2>/dev/null || true
  chmod 644 "$DATA/deployed_sha" "$DATA/deployed_image" 2>/dev/null || true
  echo "  已记录 deployed_sha=$DEPLOYED_SHA"
fi

# ---- 10. 可选：push 到国产源（101 同云内网，很快）----
if [ "${PUSH_IMAGE:-1}" = "1" ] && [ -n "${DOMESTIC_REGISTRY:-}" ]; then
  echo "=== push 到国产源: $DOMESTIC_REGISTRY/$DOMESTIC_REPO_PATH ==="
  if printf '%s' "${DOMESTIC_PASSWORD:-}" | docker login "$DOMESTIC_REGISTRY" -u "${DOMESTIC_USER:-}" --password-stdin >/dev/null 2>&1; then
    # ⚠️ TAG 形如 stock-advisor:1.0.73，push 到 registry 时**只能取版本号**
    # （两段冒号会让 docker 报 invalid reference format）
    VER="${TAG##*:}"
    REMOTE="$DOMESTIC_REGISTRY/$DOMESTIC_REPO_PATH:$VER"
    if docker tag "$TAG" "$REMOTE" && docker push "$REMOTE"; then
      echo "  已推送: $REMOTE"
      docker logout "$DOMESTIC_REGISTRY" >/dev/null 2>&1 || true
    else
      echo "  (push 失败，不影响现网)"
    fi
  else
    echo "  (登录失败，跳过 push；不影响现网)"
  fi
else
  echo "=== 未配置国产源凭据，跳过 push ==="
fi

# ---- 11. 清理旧备份容器（保留最近 2 个，便于回滚）----
echo "=== 清理旧备份容器 ==="
for c in $(docker ps -a --filter "name=^$NAME-bak-" --format "{{.Names}}" 2>/dev/null | sort | head -n -2); do
  docker rm -f "$c" >/dev/null 2>&1 || true
  echo "  移除 $c"
done

echo "=== 最终状态 ==="
docker ps --filter name=stock-advisor --format '{{.Names}} {{.Status}} {{.Image}}'
docker images --format '{{.Repository}}:{{.Tag}} {{.Size}}' | grep stock-advisor | head -6
df -h / | tail -1
echo "=== 完成：$TAG ==="
