#!/usr/bin/env bash
# CANN 无限环境 · 一键部署
#
#   bash install.sh            # 装 Node LTS + dsh + dsh-web + pnpm，并恢复 ~/.dsh（会话/插件）
#   bash install.sh --force    # 覆盖已有 ~/.dsh
#   bash install.sh --no-dsh   # 只装 Node 和工具链
#
# 设计前提：容器每 2 小时被回收、磁盘全清，所以所有东西都从本仓库 + 公网源重装。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
NODE_MAJOR="${NODE_MAJOR:-24}"          # LTS 大版本；需要最新 Node 时改 25/26/27
DSH_VERSION="${DSH_VERSION:-0.2.2-rc.1}"
FORCE=0
WITH_DSH=1
for a in "$@"; do
  case "$a" in
    --force) FORCE=1 ;;
    --no-dsh) WITH_DSH=0 ;;
    *) echo "未知参数: $a"; exit 2 ;;
  esac
done

log() { printf '\033[36m[install]\033[0m %s\n' "$*"; }

# ---------- 1. Node（取该大版本下最新 release）----------
arch="$(uname -m)"
case "$arch" in
  aarch64|arm64) node_arch="arm64" ;;
  x86_64|amd64)  node_arch="x64" ;;
  *) echo "不支持的架构: $arch"; exit 1 ;;
esac

latest_node() {
  python3 - <<PY
import json, urllib.request
major = int("$NODE_MAJOR")
try:
    data = json.load(urllib.request.urlopen("https://nodejs.org/dist/index.json", timeout=20))
except Exception:
    data = json.load(urllib.request.urlopen("https://registry.npmmirror.com/-/binary/node/index.json", timeout=20))
for rel in data:
    v = rel["version"]
    if v.startswith(f"v{major}.") and "-" not in v:
        print(v); break
PY
}

if ! command -v node >/dev/null || [ "$(node -v 2>/dev/null | cut -d. -f1 | tr -d v)" != "$NODE_MAJOR" ]; then
  V="$(latest_node)"; [ -n "$V" ] || { echo "拿不到 Node v$NODE_MAJOR 版本号"; exit 1; }
  log "安装 Node $V ($node_arch)"
  cd /tmp
  curl -fsSL --retry 3 --max-time 300 -o node.tar.xz \
    "https://npmmirror.com/mirrors/node/$V/node-$V-linux-$node_arch.tar.xz" \
  || curl -fsSL --retry 3 --max-time 300 -o node.tar.xz \
    "https://nodejs.org/dist/$V/node-$V-linux-$node_arch.tar.xz"
  sudo -n mkdir -p "/usr/local/node-$V"
  sudo -n tar -xJf node.tar.xz -C "/usr/local/node-$V" --strip-components=1
  for b in node npm npx corepack; do sudo -n ln -sf "/usr/local/node-$V/bin/$b" "/usr/local/bin/$b"; done
  log "Node $(node -v) / npm $(npm -v)"
else
  log "已有 Node $(node -v)，跳过"
fi

# ---------- 2. dsh + dsh-web + pnpm ----------
if [ "$WITH_DSH" = "1" ]; then
  npm config set registry https://registry.npmmirror.com --location=global >/dev/null 2>&1 || true
  log "安装 @deepseek-ai/dsh@$DSH_VERSION + dsh-web + pnpm"
  sudo -n env PATH=/usr/local/bin:/usr/bin:/bin npm install -g \
    "@deepseek-ai/dsh@$DSH_VERSION" @deepseek-ai/dsh-web pnpm
  for b in dsh pnpm; do
    src="$(find /usr/local -maxdepth 4 -path "*/bin/$b" -type l 2>/dev/null | head -1)"
    [ -n "$src" ] && sudo -n ln -sf "$src" "/usr/local/bin/$b"
  done
  dsh --version
fi

# ---------- 3. 恢复 ~/.dsh（会话历史 + 插件 + 配置）----------
if [ "$WITH_DSH" = "1" ]; then
  if [ -d "$HOME/.dsh" ] && [ "$FORCE" != "1" ]; then
    log "~/.dsh 已存在，跳过恢复（要覆盖加 --force）"
  else
    log "恢复 ~/.dsh（含 sessions / profiles / 已装插件）"
    tar -C "$HOME" -xzpf "$ROOT/assets/dsh-home.tgz"
  fi
fi

# ---------- 4. 完成 ----------
cat <<EOF

========================================
 完成
 Node : $(node -v 2>/dev/null)  npm: $(npm -v 2>/dev/null)
 dsh  : $(dsh --version 2>/dev/null)
 pnpm : $(pnpm -v 2>/dev/null)
 ~/.dsh: $(du -sh "$HOME/.dsh" 2>/dev/null | cut -f1)

 启动 web：
   bash $ROOT/bin/dshweb start
 环境（CANN 9.1.0 等）：
   see docs/DEEP_REVIEW.md 与 tools/README.md
========================================
EOF
