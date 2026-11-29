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
CF_LOG="$STATE/cf.log"
LOOP_LOG="$STATE/stack.log"
URL_FILE="$HOME/dshweb.url"
CF_HOME="$HOME/.cloudflared"
CF_BIN="$HOME/tunnel/cloudflared"

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" >> "$LOOP_LOG"; }
alive_port() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

start_web() {
  if [ -s "$STATE/api-key" ]; then export DEEPSEEK_API_KEY="$(cat "$STATE/api-key")"; fi
  : > "$WEB_LOG"
  setsid nohup dsh --profile web --no-open --port "$PORT" \
    --public-url "https://$HOST/" \
    --trusted-host "$HOST" --trusted-host "127.0.0.1:$PORT" \
    > "$WEB_LOG" 2>&1 < /dev/null &
  for _ in $(seq 1 45); do
    if grep -q 'token=' "$WEB_LOG" 2>/dev/null; then
      grep -oE 'token=[A-Za-z0-9_-]+' "$WEB_LOG" | head -1 | cut -d= -f2 > "$TOKEN_FILE"
      echo "https://$HOST/" > "$URL_FILE"
      log "dsh web up (token $(cut -c1-8 "$TOKEN_FILE")…)"
      return 0
    fi
    sleep 1
  done
  log "dsh web 启动失败"; tail -3 "$WEB_LOG" >> "$LOOP_LOG"; return 1
}

start_gate() {
  local py=/opt/venv/bin/python
  [ -x "$py" ] || py=$(command -v python3)
  setsid env DSH_TRUSTED_HOST="$HOST" nohup "$py" "$HOME/cann_infinite/bin/dshgate.py" \
    --listen "$GATE_PORT" --upstream "$PORT" > "$GATE_LOG" 2>&1 < /dev/null &
  sleep 3
  alive_port "$GATE_PORT" && log "gateway up :$GATE_PORT" || log "gateway 启动失败"
}

ensure_tunnel() {
  if [ ! -x "$CF_BIN" ]; then
    mkdir -p "$(dirname "$CF_BIN")"
    curl -fsSL --max-time 200 -o "$CF_BIN" \
      https://ghfast.top/https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64 \
      && chmod +x "$CF_BIN" || { log "cloudflared 下载失败"; return 1; }
  fi
  [ -f "$CF_HOME/cert.pem" ] || { log "缺少 Cloudflare 凭据"; return 1; }
  [ -f "$CF_HOME/cf-config.yml" ] || { log "缺少 ingress 配置"; return 1; }
  setsid nohup "$CF_BIN" tunnel --config "$CF_HOME/cf-config.yml" run \
    > "$CF_LOG" 2>&1 < /dev/null &
  sleep 6
  grep -qi "Registered tunnel connection" "$CF_LOG" && log "tunnel up" || log "tunnel 尚未注册"
}

watch() {
  while true; do
    alive_port "$PORT"       || { log "dsh web 不在，拉起";        start_web || true; }
    alive_port "$GATE_PORT" || { log "gateway 不在，拉起";        start_gate || true; }
    pgrep -f "tunnel --config" >/dev/null 2>&1 || { log "tunnel 不在，拉起"; ensure_tunnel || true; }
    sleep 10
  done
}

case "${1:-start}" in
  start)
    if [ -f "$STATE/stack.pid" ] && kill -0 "$(cat "$STATE/stack.pid")" 2>/dev/null; then
      echo "已在运行"; exit 0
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
