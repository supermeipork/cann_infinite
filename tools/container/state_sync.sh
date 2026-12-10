#!/usr/bin/env bash
# 把"用户态"打成一个快照，或从快照恢复。
#   bash state_sync.sh collect     # 生成 /opt/atomgit/labstate/*
#   bash state_sync.sh restore     # 解包 + 补装 pip + 跑 restore.d 里的钩子
#
# 采集范围（刻意排除 CANN 安装目录、缓存、日志）：
#   ~/.bashrc ~/.profile ~/.config ~/.local/bin ~/bin
#   /opt/atomgit 下除 Ascend / labstate / logs / .cache / var 之外的所有文件
#   pip freeze
set -uo pipefail

HOME_DIR="${HOME_DIR:-/opt/atomgit}"
STATE="$HOME_DIR/labstate"
TAR="$STATE/userdata.tar.gz"
MAX_MB="${MAX_MB:-512}"
mkdir -p "$STATE"

collect() {
  rm -f "$STATE"/userdata.tar*
  # ---- 工作区 + dsh 用户态：始终采集（小体积、关键） ----
  tar -C "$HOME_DIR" -czf "$STATE/dsh-home.tgz" .dsh 2>/dev/null || true
  WORKSPACE_DIRS="fiftyevaluation test_fjnu test_persubmit work workspace"
  local ws_list=""
  for d in $WORKSPACE_DIRS; do [ -d "$HOME_DIR/$d" ] && ws_list="$ws_list $d"; done
  if [ -n "$ws_list" ]; then
    tar -C "$HOME_DIR" -czf "$STATE/workspace.tgz" \
      --exclude='*/build' --exclude='*/node_modules' --exclude='*/.git' \
      --exclude='*.o' --exclude='*.so' --exclude='*.run' --exclude='*.tgz' \
      $ws_list 2>/dev/null || true
    WCK=$(stat -c%s "$STATE/workspace.tgz" 2>/dev/null || echo 0)
    if [ "$WCK" -gt 52428800 ]; then
      echo "!! workspace 快照 ${WCK} 字节 >50MB，已跳过"
      rm -f "$STATE/workspace.tgz"
    else
      echo "workspace 快照 $(( WCK / 1024 ))KB（$ws_list）"
    fi
  fi

  if [ "${SNAPSHOT_FULL:-0}" != "1" ]; then
    echo "跳过 userdata 大包（SNAPSHOT_FULL=1 可开启）"
    return 0
  fi
  tar --exclude='./Ascend' --exclude='./labstate/userdata.tar*' --exclude='./labstate/opt-dsh.tar.gz' --exclude='./labstate/opt-dsh.part-*' --exclude='./labstate/*.bin' --exclude='./labstate/opt-dsh.part-*' --exclude='./labstate/*.zz' --exclude='./labstate/*.txt' --exclude='./labstate/*.json' --exclude='./labstate/state_sync.sh' --exclude='./logs' \
      --exclude='./.cache' --exclude='./var' --exclude='./log' --exclude='./cann_infinite/assets/dsh-parts' \
      --exclude='*.tar.gz' --exclude='*.run' --exclude='*.whl' \
      --exclude='./.local/lib' --exclude='./.local/share' --exclude='./selfgz*' --exclude='./.npm' --exclude='./.node-gyp' --exclude='./.cache' \
      -C "$HOME_DIR" -czf "$TAR" . 2>/dev/null


  local mb=$(( $(stat -c%s "$TAR" 2>/dev/null || echo 0) / 1048576 ))
  if [ "$mb" -gt "$MAX_MB" ]; then
    echo "!! 快照 ${mb}MB 超过硬上限 ${MAX_MB}MB，跳过（检查是不是把模型/数据集放进 HOME 了）"
    rm -f "$TAR"
  fi

  # /usr/local 里的 dsh + node 单独打一个包（不放进 HOME 快照）
  local ver=""
  [ -f /usr/local/node-v20.18.0/lib/node_modules/@deepseek-ai/dsh/package.json ] && \
    ver=$(python3 -c "import json;print(json.load(open('/usr/local/node-v20.18.0/lib/node_modules/@deepseek-ai/dsh/package.json'))['version'])" 2>/dev/null)
  if [ -n "$ver" ] && [ "$(cat "$STATE/dsh.version" 2>/dev/null)" != "$ver" -o ! -f "$STATE/opt-dsh.tar.gz" ]; then
    echo "打包 dsh $ver ..."
    tar -C / -czf "$STATE/opt-dsh.tar.gz" usr/local/node-v20.18.0 usr/local/lib/node_modules/@deepseek-ai 2>/dev/null
    # Jupyter 单请求有 ~100MB 上限（实测 177MB 直接 413），所以切成 20MB 分片
    rm -f "$STATE"/opt-dsh.part-*
    split -b 20m -d "$STATE/opt-dsh.tar.gz" "$STATE/opt-dsh.part-"
    rm -f "$STATE/opt-dsh.tar.gz"
    echo "$ver" > "$STATE/dsh.version"
  fi

  pip freeze > "$STATE/pip.txt" 2>/dev/null || true
  # 基线由 parity_env.sh 在开机时固化，这里绝不覆盖
  {
    echo "{\"ts\": $(date +%s), \"host\": \"$(hostname)\","
    echo " \"tar\": \"$(basename "$TAR")\","
    echo " \"tar_bytes\": $(stat -c%s "$TAR" 2>/dev/null || echo 0),"
    echo " \"pip_count\": $(wc -l < "$STATE/pip.txt" 2>/dev/null || echo 0)}"
  } > "$STATE/meta.json"
  ls -lh "$TAR" "$STATE/pip.txt" 2>/dev/null | awk '{print $5, $9}'
}

restore_workspace() {
  [ -f "$STATE/workspace.tgz" ] || return 0
  echo "恢复工作区代码（$(du -h "$STATE/workspace.tgz" | cut -f1)）"
  tar -C "$HOME_DIR" -xzpf "$STATE/workspace.tgz" 2>/dev/null || true
}

restore_dsh_home() {
  [ -f "$STATE/dsh-home.tgz" ] || return 0
  echo "恢复 ~/.dsh（凭据 / profiles / 插件）"
  tar -C "$HOME_DIR" -xzpf "$STATE/dsh-home.tgz" 2>/dev/null || true
}

restore() {
  restore_dsh_home
  restore_workspace
  if [ -s "$STATE/ttyd-pass" ]; then
    mkdir -p "$HOME_DIR/.dshweb" && cp -f "$STATE/ttyd-pass" "$HOME_DIR/.dshweb/ttyd-pass" && chmod 600 "$HOME_DIR/.dshweb/ttyd-pass"
    echo "已恢复 ttyd 密码"
  fi
  if [ -s "$STATE/ttyd.bin" ]; then
    mkdir -p "$HOME_DIR/bin" && cp -f "$STATE/ttyd.bin" "$HOME_DIR/bin/ttyd" && chmod +x "$HOME_DIR/bin/ttyd"
    echo "已恢复 ttyd 二进制"
  fi
  for f in ssh-pass ssh-user api-token ttyd-pass; do
    if [ -s "$STATE/$f" ]; then
      mkdir -p "$HOME_DIR/.dshweb" && cp -f "$STATE/$f" "$HOME_DIR/.dshweb/$f" && chmod 600 "$HOME_DIR/.dshweb/$f"
      echo "已恢复 $f"
    fi
  done
  if [ -s "$STATE/ssh_host_rsa_key" ]; then
    mkdir -p "$HOME_DIR/.dshweb" && cp -f "$STATE/ssh_host_rsa_key" "$HOME_DIR/.dshweb/" && chmod 600 "$HOME_DIR/.dshweb/ssh_host_rsa_key"
    echo "已恢复 ssh host key"
  fi
  if [ -s "$STATE/api-key" ]; then
    mkdir -p "$HOME_DIR/.dshweb" && cp -f "$STATE/api-key" "$HOME_DIR/.dshweb/api-key" && chmod 600 "$HOME_DIR/.dshweb/api-key"
    echo "已恢复 api-key"
  fi
  [ -f "$TAR" ] || { echo "没有快照: $TAR"; return 0; }
  echo "restore $(du -h "$TAR" | cut -f1) -> $HOME_DIR"
  tar -C "$HOME_DIR" -xzpf "$TAR"
  if [ -s "$STATE/delta.txt" ]; then
    echo "补装增量 pip 包：$(grep -c . "$STATE/delta.txt") 个"
    sudo -n "$(command -v pip)" install -q -r "$STATE/delta.txt" 2>&1 | tail -3 || echo "!! pip 补装有失败项"
  elif [ -s "$STATE/pip.txt" ]; then
    local base="$STATE/baseline.txt"
    [ -f "$base" ] || : > "$base"
    local delta
    delta=$(comm -13 <(sort "$base") <(sort "$STATE/pip.txt") 2>/dev/null)
    if [ -n "$delta" ]; then
      echo "补装增量 pip 包：$(echo "$delta" | wc -l) 个"
      echo "$delta" > /tmp/pip-delta.txt
      sudo -n "$(command -v pip)" install -q -r /tmp/pip-delta.txt 2>&1 | tail -3 || echo "!! pip 补装有失败项"
    else
      echo "pip 无增量"
    fi
  fi
  for hook in "$STATE"/restore.d/*.sh; do
    [ -e "$hook" ] || continue
    echo "hook: $hook"
    bash "$hook" || echo "!! hook 失败: $hook"
  done
  touch "$STATE/.restored"
  echo "restore done"
}

case "${1:-collect}" in
  collect) collect ;;
  restore) restore ;;
  *) echo "用法: bash state_sync.sh {collect|restore}"; exit 2 ;;
esac
