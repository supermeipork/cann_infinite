#!/usr/bin/env bash
# 让本机 VS Code / ssh 直接连进 Notebook 容器。
#
# 平台没有公网 IP、没有 sshd、也不做端口映射，所以只能"从里面往外打洞"：
#   容器内起 sshd(2222) → 反向隧道到公网中继 → 本机 ssh -p <port> root@<relay>
#
#   bash remote_access.sh bore      # 零账号，bore.pub，随机端口（推荐先用这个）
#   bash remote_access.sh pinggy    # 纯 ssh 客户端，60 分钟一断
#   bash remote_access.sh serveo    # 纯 ssh 客户端
#   bash remote_access.sh vps       # 自己的 VPS，地址稳定（长期用这个）
#   bash remote_access.sh code-server  # 不装 sshd，浏览器里跑完整 VS Code
#
# 地址会写到 $REPO/.tunnel（JSON），agent.py 会 push 上去，本机 `labctl tunnel` 直接读。
set -uo pipefail

MODE="${1:-bore}"
WORKSPACE="${WORKSPACE:-/workspace}"
REPO="${REPO:-$WORKSPACE/repo}"
SSH_PORT="${SSH_PORT:-2222}"
LOG="$WORKSPACE/logs/remote-access.log"
TUNNEL_FILE="$REPO/.tunnel"
VPS_HOST="${VPS_HOST:-}"          # vps 模式：user@1.2.3.4
VPS_PORT="${VPS_PORT:-2222}"      # vps 上对外开放的端口
SSH_PUBKEY="${SSH_PUBKEY:-}"      # 你的本机公钥，粘进来即可免密

mkdir -p "$WORKSPACE/logs" "$(dirname "$TUNNEL_FILE")"
exec >>"$LOG" 2>&1
echo "================ $(date -Is) mode=$MODE ================"

log() { echo "[$(date +%H:%M:%S)] $*"; }

publish() {  # publish <kind> <connect-string> <extra-json>
  local kind="$1" addr="$2"
  printf '{"kind":"%s","addr":"%s","ts":%s,"host":"%s"}\n' \
    "$kind" "$addr" "$(date +%s)" "$(hostname)" > "$TUNNEL_FILE"
  log "PUBLISH $kind $addr"
  echo ">>> 连接串: $addr"
}

# ---------------- sshd ----------------
install_sshd() {
  if ! command -v /usr/sbin/sshd >/dev/null 2>&1; then
    log "安装 openssh-server ..."
    (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openssh-server) \
      || { log "apt 安装失败，尝试 dpkg 缓存"; ls /var/cache/apt/archives/openssh-server* 2>/dev/null; }
  fi
  [ -x /usr/sbin/sshd ] || { log "sshd 不可用，退出"; exit 1; }

  mkdir -p /root/.ssh /run/sshd
  chmod 700 /root/.ssh
  if [ -n "$SSH_PUBKEY" ]; then
    touch /root/.ssh/authorized_keys
    grep -qxF "$SSH_PUBKEY" /root/.ssh/authorized_keys || echo "$SSH_PUBKEY" >> /root/.ssh/authorized_keys
    chmod 600 /root/.ssh/authorized_keys
  fi
  ssh-keygen -A >/dev/null 2>&1

  mkdir -p /etc/ssh/sshd_config.d
  cat > /etc/ssh/sshd_config.d/99-lab.conf <<EOF
Port $SSH_PORT
ListenAddress 0.0.0.0
PermitRootLogin prohibit-password
PubkeyAuthentication yes
PasswordAuthentication no
X11Forwarding no
AllowTcpForwarding yes
ClientAliveInterval 30
ClientAliveCountMax 6
EOF

  pkill -f "sshd.*-D" >/dev/null 2>&1
  sleep 0.3
  /usr/sbin/sshd -D -e &
  sleep 1
  log "sshd 已启动 :$SSH_PORT"
}

# ---------------- 隧道 ----------------
run_bore() {
  local ver="0.5.3" arch bin="/usr/local/bin/bore"
  if [ ! -x "$bin" ]; then
    local tarball="bore-v${ver}-x86_64-unknown-linux-musl.tar.gz"
    for base in "https://github.com/ekzhang/bore/releases/download/v${ver}" \
                "https://ghfast.top/https://github.com/ekzhang/bore/releases/download/v${ver}" \
                "https://mirror.ghproxy.com/https://github.com/ekzhang/bore/releases/download/v${ver}"; do
      if curl -fsSL --max-time 60 "$base/$tarball" -o /tmp/bore.tgz; then
        tar xzf /tmp/bore.tgz -C /tmp && cp /tmp/bore "$bin" && chmod +x "$bin" && break
      fi
    done
  fi
  [ -x "$bin" ] || { log "bore 下载失败"; exit 1; }
  pkill -f "bore local" >/dev/null 2>&1
  nohup "$bin" local "$SSH_PORT" --to bore.pub > "$WORKSPACE/logs/bore.log" 2>&1 &
  for _ in $(seq 1 30); do
    local p
    p=$(grep -oE 'bore\.pub:[0-9]+' "$WORKSPACE/logs/bore.log" | head -1 | cut -d: -f2)
    [ -n "${p:-}" ] && { publish ssh "ssh -p $p root@bore.pub"; return; }
    sleep 1
  done
  log "bore 未拿到端口"; tail -5 "$WORKSPACE/logs/bore.log"
}

run_pinggy() {
  command -v ssh >/dev/null || apt-get install -y -qq openssh-client
  pkill -f "a.pinggy.io" >/dev/null 2>&1
  nohup ssh -p 443 -R0:localhost:"$SSH_PORT" -o StrictHostKeyChecking=no \
      -o ServerAliveInterval=30 -o ExitOnForwardFailure=yes a.pinggy.io \
      > "$WORKSPACE/logs/pinggy.log" 2>&1 &
  for _ in $(seq 1 40); do
    local u
    u=$(grep -oE 'tcp://[^ ]+' "$WORKSPACE/logs/pinggy.log" | tail -1)
    if [ -n "${u:-}" ]; then
      local host port
      host=$(echo "$u" | sed -E 's#tcp://##; s#:[0-9]+$##')
      port=$(echo "$u" | grep -oE '[0-9]+$')
      publish ssh "ssh -p $port root@$host"
      return
    fi
    sleep 1
  done
  log "pinggy 未拿到地址"; tail -5 "$WORKSPACE/logs/pinggy.log"
}

run_serveo() {
  pkill -f "serveo.net" >/dev/null 2>&1
  nohup ssh -R 0:localhost:"$SSH_PORT" -o StrictHostKeyChecking=no \
      -o ServerAliveInterval=30 -o ExitOnForwardFailure=yes serveo.net \
      > "$WORKSPACE/logs/serveo.log" 2>&1 &
  for _ in $(seq 1 40); do
    local p
    p=$(grep -oE 'serveo\.net:[0-9]+' "$WORKSPACE/logs/serveo.log" | head -1 | cut -d: -f2)
    [ -n "${p:-}" ] && { publish ssh "ssh -p $p root@serveo.net"; return; }
    sleep 1
  done
  log "serveo 未拿到端口"; tail -5 "$WORKSPACE/logs/serveo.log"
}

run_vps() {
  [ -n "$VPS_HOST" ] || { log "vps 模式需要 VPS_HOST=user@ip"; exit 1; }
  pkill -f "ssh -N -R" >/dev/null 2>&1
  # 要求 VPS 的 sshd 开了 GatewayPorts clientspecified，否则只能从 VPS 本机连
  nohup ssh -N -R "${VPS_PORT}:localhost:${SSH_PORT}" -o StrictHostKeyChecking=no \
      -o ServerAliveInterval=30 -o ExitOnForwardFailure=yes "$VPS_HOST" \
      > "$WORKSPACE/logs/vps.log" 2>&1 &
  sleep 3
  publish ssh "ssh -p $VPS_PORT root@${VPS_HOST#*@}"
}

run_code_server() {
  local bindir="$WORKSPACE/.local/bin"
  if [ ! -x "$bindir/code-server" ]; then
    log "安装 code-server ..."
    curl -fsSL https://code-server.dev/install.sh | sh -s -- --method=standalone --prefix="$WORKSPACE/.local"
  fi
  nohup "$bindir/code-server" --bind-addr 127.0.0.1:8080 --auth none --disable-telemetry \
      --disable-update-check "$WORKSPACE/repo" > "$WORKSPACE/logs/code-server.log" 2>&1 &

  local cf="/usr/local/bin/cloudflared"
  if [ ! -x "$cf" ]; then
    for u in "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64" \
             "https://ghfast.top/https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"; do
      curl -fsSL --max-time 120 "$u" -o "$cf" && chmod +x "$cf" && break
    done
  fi
  pkill -f "cloudflared tunnel" >/dev/null 2>&1
  nohup "$cf" tunnel --url http://127.0.0.1:8080 --no-autoupdate \
      > "$WORKSPACE/logs/cloudflared.log" 2>&1 &
  for _ in $(seq 1 40); do
    local u
    u=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$WORKSPACE/logs/cloudflared.log" | head -1)
    [ -n "${u:-}" ] && { publish web "$u"; return; }
    sleep 1
  done
  log "cloudflared 未拿到地址"; tail -5 "$WORKSPACE/logs/cloudflared.log"
}

# ---------------- 入口 ----------------
case "$MODE" in
  bore)        install_sshd; run_bore ;;
  pinggy)      install_sshd; run_pinggy ;;
  serveo)      install_sshd; run_serveo ;;
  vps)         install_sshd; run_vps ;;
  code-server) run_code_server ;;
  *) echo "用法: bash remote_access.sh {bore|pinggy|serveo|vps|code-server}"; exit 2 ;;
esac
