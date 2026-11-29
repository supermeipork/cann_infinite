#!/usr/bin/env bash
# 开机钩子：确保仓库在、dsh 可用，然后拉起 dsh web + 网关 + 看门狗
set -uo pipefail
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
D="$HOME/cann_infinite"
if [ ! -x "$D/bin/dshstack.sh" ]; then
  rm -rf "$D"; mkdir -p "$D"
  curl -fsSL --max-time 60 "https://ghfast.top/https://github.com/supermeipork/cann_infinite/archive/refs/heads/main.tar.gz" \
    | tar xz -C "$D" --strip-components=1 2>/dev/null \
  || timeout 120 git clone -q --depth 1 https://github.com/supermeipork/cann_infinite.git "$D"
fi
BINJS=/usr/local/node-v24.19.0/lib/node_modules/@deepseek-ai/dsh/lib/bin.js
if [ -f "$BINJS" ] && { [ ! -x /usr/local/bin/dsh ] || ! /usr/local/bin/dsh --version >/dev/null 2>&1; }; then
  { echo '#!/bin/sh'; echo "exec /usr/local/node-v24.19.0/bin/node $BINJS \"\$@\""; } | sudo -n tee /usr/local/bin/dsh >/dev/null
  sudo -n chmod 755 /usr/local/bin/dsh
fi
[ -x "$D/bin/dshstack.sh" ] && bash "$D/bin/dshstack.sh" start >/dev/null 2>&1
