#!/usr/bin/env bash
# dsh 全家桶看门狗：保证 dsh web(3081) 和网关(3090) 一直活着。
#   bash dshstack.sh start|stop|status
# 设计：每 10 秒体检一次，缺谁补谁；token 变化自动写回 ~/.dshweb/token，网关每次请求现读。
set -uo pipefail
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH

PORT="${DSHWEB_PORT:-3081}"
GATE_PORT="${DSHGATE_PORT:-3091}"
NID="${DSHWEB_NID:-a2806ac0991d466f81a2875795850efa}"
HOST="${DSHWEB_HOST:-dsh.zhongmengdong.tech}"
STATE="$HOME/.dshweb"
mkdir -p "$STATE"
TOKEN_FILE="$STATE/token"
WEB_LOG="$STATE/web.log"
GATE_LOG="$STATE/gate.log"
LOOP_LOG="$STATE/stack.log"
URL_FILE="$HOME/dshweb.url"

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" >> "$LOOP_LOG"; }

alive_port() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

start_web() {
  local url="https://$HOST/"
  setsid nohup dsh --profile web --no-open --port "$PORT" \
    --public-url "$url" --trusted-host "$HOST" --trusted-host "127.0.0.1:$PORT" \
    > "$WEB_LOG" 2>&1 < /dev/null &
  for _ in $(seq 1 40); do
    if grep -q 'token=' "$WEB_LOG" 2>/dev/null; then
      grep -oE 'token=[A-Za-z0-9_-]+' "$WEB_LOG" | head -1 | cut -d= -f2 > "$TOKEN_FILE"
      echo "https://$HOST/" > "$URL_FILE"
      log "dsh web up, token $(cut -c1-8 "$TOKEN_FILE")..., 固定入口写 $URL_FILE"
      return 0
    fi
    sleep 1
  done
  log "dsh web 启动失败"
  return 1
}

start_gate() {
  local py=/opt/venv/bin/python
  [ -x "$py" ] || py=/usr/local/python3.11/bin/python3
  setsid nohup "$py" "$HOME/cann_infinite/bin/dshredirect.py" --listen "$GATE_PORT" --upstream "$PORT" \
    --prefix "https://$HOST/online-action/$NID/proxy/" > "$GATE_LOG" 2>&1 < /dev/null &
  sleep 2
  alive_port "$GATE_PORT" && log "gateway up :$GATE_PORT" || log "gateway 启动失败"
}

ensure_tunnel() {
  local cf=/opt/atomgit/tunnel/cloudflared
  [ -x "$cf" ] || {
    mkdir -p /opt/atomgit/tunnel
    curl -fsSL --max-time 200 -o "$cf" \
      https://ghfast.top/https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64 \
      && chmod +x "$cf" || { log "cloudflared 下载失败"; return 1; }
  }
  [ -f "$HOME/.cloudflared/cert.pem" ] || { log "缺少 Cloudflare 凭据（.cloudflared）"; return 1; }
  pgrep -f "tunnel --url" >/dev/null 2>&1 && return 0
  setsid nohup "$cf" tunnel --url "http://127.0.0.1:$PORT" run dsh1 \
    > "$STATE/cf.log" 2>&1 < /dev/null &
  sleep 3
  log "cloudflared 隧道已启动"
}

watch() {
  while true; do
    if ! alive_port "$PORT"; then
      log "dsh web 不在，拉起"
      start_web || true
    fi
    ensure_tunnel || true
    if ! alive_port "$GATE_PORT"; then
      log "gateway 不在，拉起"
      start_gate || true
    fi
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
    [ -f "$STATE/stack.pid" ] && kill "$(cat "$STATE/stack.pid")" 2>/dev/null; rm -f "$STATE/stack.pid"
    P2="dsh""gate"; pkill -f "$P2" 2>/dev/null; P2b="dsh""redirect"; pkill -f "$P2b" 2>/dev/null
    P3="profile ""web"; pkill -f "$P3" 2>/dev/null
    echo stopped
    ;;
  status)
    alive_port "$PORT" && echo "dsh web :$PORT UP" || echo "dsh web :$PORT DOWN"
    alive_port "$GATE_PORT" && echo "gateway :$GATE_PORT UP" || echo "gateway :$GATE_PORT DOWN"
    [ -f "$URL_FILE" ] && echo "URL: $(cat "$URL_FILE")"
    ;;
  *) echo "用法: dshstack {start|stop|status}"; exit 2 ;;
esac
