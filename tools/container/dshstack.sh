#!/usr/bin/env bash
# dsh 全家桶看门狗：dsh web(3081) + 根路径重定向器(3091) + Cloudflare 隧道
#   bash dshstack.sh start|stop|status
# 目标：实例重启后无需任何人工操作，https://<HOST>/ 直接可用。
set -uo pipefail
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH

PORT="${DSHWEB_PORT:-3081}"
GATE_PORT="${DSHGATE_PORT:-3090}"
HOST="${DSHWEB_HOST:-dsh.zhongmengdong.tech}"
STATE="$HOME/.dshweb"
mkdir -p "$STATE"
TOKEN_FILE="$STATE/token"
WEB_LOG="$STATE/web.log"
REDIR_LOG="$STATE/redir.log"
GATE_LOG="$STATE/gate.log"
CF_LOG="$STATE/cf.log"
LOOP_LOG="$STATE/stack.log"
URL_FILE="$HOME/dshweb.url"
CF_HOME="$HOME/cfstate"
CF_BIN="$HOME/tunnel/cloudflared"

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" >> "$LOOP_LOG"; }
alive_port() {
  # 统一用 python socket：HTTP 服务会返回非空 body 干扰，SSH 端口根本不回 HTTP
  /opt/venv/bin/python - "$1" <<'PY' 2>/dev/null
import socket, sys
s = socket.socket(); s.settimeout(1.5)
sys.exit(0 if s.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)
PY
}

# 仓库瘦身包若没解开（bootstrap 早于包上传/被打断），启动前补一次
ensure_repo() {
  local d="$HOME/cann_infinite"
  if [ ! -x "$d/bin/dshstack.sh" ] && [ -s "$HOME/cann_infinite_slim.tgz" ]; then
    mkdir -p "$d" && tar xzf "$HOME/cann_infinite_slim.tgz" -C "$d" 2>/dev/null && log "slim 包自动解压"
  fi
}

start_web() {
  if [ -s "$STATE/api-key" ]; then export DEEPSEEK_API_KEY="$(cat "$STATE/api-key")"; fi
  # CANN 9.1.0 缺 DVPP，用 9.2.1 的库兜底（详见 docs/notebook-dsh/12-cann-parity.md）
  export LD_LIBRARY_PATH="/home/developer/Ascend/cann-9.1.0/lib64:/usr/local/Ascend/cann-9.2.1/lib64:/usr/local/Ascend/driver/lib64:/usr/local/Ascend/driver/lib64/common:/usr/local/Ascend/driver/lib64/driver:${LD_LIBRARY_PATH:-}"
  if [ -s "$STATE/wb-key" ]; then export WB_API_KEY="$(cat "$STATE/wb-key")"; fi
  # 每次起 dsh 前先把 ~/.dsh 快照铺回去：凭据 grant 必须和本次实例一致
  # 启动前修一次注册表：会话文件在但 workspace.json 没登记时，UI 会显示"没有会话"
  if [ -f "$HOME/cann_infinite/bin/dsh-registry-repair.py" ] && [ -d "$HOME/.dsh/sessions" ]; then
    /opt/venv/bin/python "$HOME/cann_infinite/bin/dsh-registry-repair.py" >> "$LOOP_LOG" 2>&1 || true
  fi
  # 仅在 ~/.dsh 缺失时铺回快照；已存在就不要覆盖，否则每次重启都会把新配置冲掉
  if [ ! -d "$HOME/.dsh/profiles/web" ] && [ -f "$HOME/labstate/dsh-home.tgz" ]; then
    tar -C "$HOME" -xzpf "$HOME/labstate/dsh-home.tgz" 2>/dev/null && log "已从快照恢复 ~/.dsh"
  fi
  local attempt t code
  for attempt in 1 2 3; do
    pkill -f "bin.js --profile web" 2>/dev/null || true
    sleep 2
    : > "$WEB_LOG"
    setsid nohup dsh --profile web --no-open --port "$PORT" \
      --public-url "https://$HOST/" \
      --trusted-host "$HOST" --trusted-host "127.0.0.1:$PORT" \
      > "$WEB_LOG" 2>&1 < /dev/null &
    t=""
    for _ in $(seq 1 45); do
      t=$(grep -oE 'token=[A-Za-z0-9_-]+' "$WEB_LOG" 2>/dev/null | head -1 | cut -d= -f2)
      [ -n "$t" ] && alive_port "$PORT" && break
      sleep 1
    done
    [ -z "$t" ] && { log "第 $attempt 次：没拿到 token"; continue; }
    # 关键：用这个 token 真打一次，401 说明端口被别的进程占着，杀掉重来
    code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/?token=$t")
    if [ "$code" = "200" ] || [ "$code" = "302" ] || [ "$code" = "303" ]; then
      echo "$t" > "$TOKEN_FILE"
      echo "https://$HOST/" > "$URL_FILE"
      log "dsh web up (token ${t:0:8}…, 校验 $code)"
      return 0
    fi
    log "第 $attempt 次：token 校验失败 code=$code，清理重来"
  done
  log "dsh web 启动失败"; tail -3 "$WEB_LOG" >> "$LOOP_LOG"; return 1
}

start_gate() {
  local py=/opt/venv/bin/python
  [ -x "$py" ] || py=$(command -v python3)
  pkill -f "bin/dshgate.py" 2>/dev/null || true
  sleep 1
  setsid env DSH_TRUSTED_HOST="$HOST" nohup "$py" "$HOME/cann_infinite/bin/dshgate.py" \
    --listen "$GATE_PORT" --upstream "$PORT" > "$GATE_LOG" 2>&1 < /dev/null &
  for _ in $(seq 1 15); do
    alive_port "$GATE_PORT" && { log "gateway up :$GATE_PORT"; return 0; }
    sleep 1
  done
  log "gateway 启动失败"; tail -3 "$GATE_LOG" >> "$LOOP_LOG"
}

start_ttyd() {
  local bin="$HOME/bin/ttyd"
  [ -x "$bin" ] || return 0
  alive_port 7681 && return 0
  (cd "$HOME" && setsid nohup "$bin" -p 7681 -W bash > "$STATE/ttyd.log" 2>&1 &)
  sleep 2
  alive_port 7681 && log "ttyd(web terminal) up :7681" || log "ttyd 启动失败"
}

ensure_paramiko() {
  /opt/venv/bin/python -c "import paramiko" 2>/dev/null && return 0
  log "安装 paramiko ..."
  sudo -n /opt/venv/bin/pip install -q --no-warn-script-location paramiko 2>&1 | tail -1
  /opt/venv/bin/python -c "import paramiko" 2>/dev/null && log "paramiko ok" || log "paramiko 安装失败"
}

start_sshd() {
  local py=/opt/venv/bin/python
  [ -x "$py" ] || py=$(command -v python3)
  [ -f "$HOME/cann_infinite/bin/sshd-paramiko.py" ] || return 0
  alive_port 2222 && return 0
  ensure_paramiko
  # 端口可能被上一个僵死的 sshd 占着（进程在但没监听），先清理
  if ! alive_port 2222; then
    pkill -9 -f sshd-paramiko 2>/dev/null || true
    sleep 1
  fi
  # sshd 的 ssh-pass 若丢失（快照未恢复），补一个默认值，避免"进程在但认证失败"
  if [ ! -s "$STATE/ssh-pass" ]; then
    printf 'atom' > "$STATE/ssh-pass" && chmod 600 "$STATE/ssh-pass"
    log "ssh-pass 缺失，已写入默认密码"
  fi
  (setsid nohup "$py" "$HOME/cann_infinite/bin/sshd-paramiko.py" > "$STATE/sshd.log" 2>&1 &)
  sleep 3
  alive_port 2222 && log "sshd(paramiko) up :2222" || log "sshd 启动失败"
}

start_agentapi() {
  local py=/opt/venv/bin/python
  [ -x "$py" ] || py=$(command -v python3)
  [ -f "$HOME/cann_infinite/bin/agent-api.py" ] || return 0
  alive_port 7788 && return 0
  (setsid nohup "$py" "$HOME/cann_infinite/bin/agent-api.py" > "$STATE/agent-api.log" 2>&1 &)
  sleep 2
  alive_port 7788 && log "agent-api up :7788" || log "agent-api 启动失败"
}

ensure_tunnel() {
  if [ ! -x "$CF_BIN" ] || [ "$(stat -c%s "$CF_BIN" 2>/dev/null || echo 0)" -lt 20000000 ]; then
    mkdir -p "$(dirname "$CF_BIN")"
    local tmp="$CF_BIN.new" ok=0
    for url in \
      "https://ghfast.top/https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64" \
      "https://gh-proxy.com/https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64" \
      "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64"; do
      rm -f "$tmp"
      curl -fsSL --max-time 240 -o "$tmp" "$url" 2>/dev/null || true
      if [ "$(stat -c%s "$tmp" 2>/dev/null || echo 0)" -ge 20000000 ]; then ok=1; break; fi
    done
    if [ "$ok" = "1" ]; then
      chmod +x "$tmp" && mv -f "$tmp" "$CF_BIN"
      log "cloudflared 下载完成 $(stat -c%s "$CF_BIN") 字节"
    else
      log "!! cloudflared 下载失败（全部镜像）"; rm -f "$tmp"; return 1
    fi
  fi
  [ -f "$CF_HOME/cert.pem" ] || { log "缺少 Cloudflare 凭据"; return 1; }
  export TUNNEL_ORIGIN_CERT="$CF_HOME/cert.pem"
  [ -f "$CF_HOME/cf-config.yml" ] || { log "缺少 ingress 配置"; return 1; }
  pkill -f "tunnel --config" 2>/dev/null || true
  sleep 1
  setsid nohup "$CF_BIN" tunnel --config "$CF_HOME/cf-config.yml" run \
    > "$CF_LOG" 2>&1 < /dev/null &
  sleep 8
  grep -qi "Registered tunnel connection" "$CF_LOG" && log "tunnel up" || log "tunnel 尚未注册"
}

# SSH_ONLY=1：只保 sshd，不起 dsh/网关/ttyd/agent-api（窗口期最短）
SSH_ONLY="${SSH_ONLY:-0}"

watch() {
  ensure_repo
  if [ "$SSH_ONLY" = "1" ]; then
    # 快路径：ssh 只需要 4 个东西 —— 仓库、python、paramiko、ssh-pass
    start_sshd
    while true; do
      alive_port 2222 || { log "sshd 不在，拉起"; start_sshd || true; }
      sleep 10
    done
  fi
  while true; do
    alive_port "$PORT"       || { log "dsh web 不在，拉起";        start_web || true; }
    alive_port "$GATE_PORT" || { log "gateway 不在，拉起";        start_gate || true; }
    # dsh 起来了但环境里没有 key（快照恢复晚于启动）→ 重启一次把 key 带上
    if alive_port "$PORT" && [ -s "$STATE/api-key" ]; then
      wp=$(ps -eo pid,cmd | awk '$2 ~ /node$/ && /bin.js --profile web/ {print $1}' | head -1)
      if [ -n "$wp" ] && ! tr '\0' '\n' < "/proc/$wp/environ" 2>/dev/null | grep -q DEEPSEEK_API_KEY; then
        log "dsh 缺少 API key，重启以注入"
        kill "$wp" 2>/dev/null; sleep 3; start_web || true
      fi
    fi
    pgrep -f "tunnel --config" >/dev/null 2>&1 || { log "tunnel 不在，拉起"; ensure_tunnel || true; }
    start_ttyd
    start_sshd
    start_agentapi
    sleep 10
  done
}

case "${1:-start}" in
  start)
    if [ -f "$STATE/stack.pid" ]; then
      local oldpid; oldpid=$(cat "$STATE/stack.pid")
      # 必须是本脚本的进程，否则是上一代 Pod 留下的陈旧 pidfile
      if kill -0 "$oldpid" 2>/dev/null && tr "\0" " " < "/proc/$oldpid/cmdline" 2>/dev/null | grep -q dshstack; then
        echo "已在运行"; exit 0
      fi
      rm -f "$STATE/stack.pid"
    fi
    setsid nohup bash "$0" _loop > /dev/null 2>&1 < /dev/null &
    echo $! > "$STATE/stack.pid"
    echo "watchdog started pid=$(cat "$STATE/stack.pid")"
    ;;
  _loop) watch ;;
  stop)
    [ -f "$STATE/stack.pid" ] && kill "$(cat "$STATE/stack.pid")" 2>/dev/null
    rm -f "$STATE/stack.pid"
    echo stopped
    ;;
  status)
    alive_port "$PORT" && echo "dsh web :$PORT UP" || echo "dsh web :$PORT DOWN"
    alive_port "$GATE_PORT" && echo "gateway :$GATE_PORT UP" || echo "gateway :$GATE_PORT DOWN"
    pgrep -f "tunnel --config" >/dev/null && echo "tunnel UP" || echo "tunnel DOWN"
    [ -f "$URL_FILE" ] && echo "URL: $(cat "$URL_FILE")"
    ;;
  *) echo "用法: dshstack {start|stop|status}"; exit 2 ;;
esac
