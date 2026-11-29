#!/usr/bin/env bash
# 开机自动拉起 dsh web（含隧道）。仓库不在就先 clone。
set -uo pipefail
REPO="$HOME/cann_infinite"
if [ ! -x "$REPO/bin/dshweb" ]; then
  timeout 120 git clone -q --depth 1 https://github.com/supermeipork/cann_infinite.git "$REPO" || {
    echo "!! clone cann_infinite 失败"; exit 0; }
fi
bash "$REPO/bin/dshweb" start || echo "!! dshweb start 失败"
