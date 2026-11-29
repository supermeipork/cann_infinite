#!/usr/bin/env bash
# CANN 版本管理：镜像自带 9.2.1，想用 9.1.0 时不用重装系统，装第二份并列即可。
#
#   bash cann_version.sh list                 # 现在有哪些、驱动/torch_npu 什么版本
#   source <(bash cann_version.sh env 9.1.0)  # 当前 shell 切到 9.1.0
#   bash cann_version.sh install /workspace/pkgs   # 静默安装该目录下的 9.1.0 run 包
#   bash cann_version.sh pack 9.1.0           # 打包成 tar.zst，重启后秒恢复
#   bash cann_version.sh restore              # 从 /workspace/opt 解包
#
# 关键点：CANN 支持多版本共存（/usr/local/Ascend/ascend-toolkit/<ver>），
#        "降级"= 装第二份 + 切环境变量，不要删系统那份，否则 torch_npu 可能直接崩。
set -uo pipefail

ASCEND_ROOT="${ASCEND_ROOT:-/usr/local/Ascend}"
TK_ROOT="$ASCEND_ROOT/ascend-toolkit"
OPT_DIR="${OPT_DIR:-/workspace/opt}"
VERSION="${2:-}"

log() { echo "[cann] $*" >&2; }

installed() { ls -1 "$TK_ROOT" 2>/dev/null | grep -E '^[0-9]+\.[0-9]+' | sort -V; }

cmd_list() {
  echo "== CANN toolkit 安装目录: $TK_ROOT"
  installed | while read -r v; do
    printf '  %-10s %s\n' "$v" "$([ -f "$TK_ROOT/$v/version.cfg" ] && tr -d '\n' < "$TK_ROOT/$v/version.cfg" | head -c 80)"
  done
  echo "  latest -> $(readlink -f "$TK_ROOT/latest" 2>/dev/null || echo '(未设置)')"
  echo
  echo "== 驱动 / 固件"
  npu-smi info 2>/dev/null | sed -n '1,6p' || echo "  npu-smi 不可用（容器内常见，驱动在宿主机）"
  [ -f "$ASCEND_ROOT/driver/version.info" ] && cat "$ASCEND_ROOT/driver/version.info"
  echo
  echo "== Python 侧"
  python3 - <<'PY' 2>/dev/null || echo "  torch/torch_npu 未装"
import torch, torch_npu
print(f"  torch {torch.__version__}  torch_npu {torch_npu.__version__}")
print(f"  npu available: {torch.npu.is_available()}  count: {torch.npu.device_count()}")
PY
}

cmd_env() {
  local v="${1:-}"
  [ -n "$v" ] || { log "用法: env <version>"; return 2; }
  local dir="$TK_ROOT/$v"
  [ -d "$dir" ] || { log "没有 $dir，先 install"; return 1; }

  echo "# ---- CANN $v ----"
  # 先把上一份 CANN 的环境变量剥干净，避免两份 .so / opp 串味
  echo 'unset ASCEND_HOME_PATH ASCEND_OPP_PATH ASCEND_AICPU_PATH ASCEND_TOOLKIT_HOME ASCEND_CANN_PACKAGE_PATH ASCEND_CUSTOM_OPP_PATH 2>/dev/null'
  echo "if [ -n \"\${LD_LIBRARY_PATH:-}\" ]; then export LD_LIBRARY_PATH=\$(printf \"%s\" \"\$LD_LIBRARY_PATH\" | tr ':' '\\n' | grep -v '$ASCEND_ROOT' | paste -sd: -); fi"
  echo "if [ -n \"\${PYTHONPATH:-}\" ]; then export PYTHONPATH=\$(printf \"%s\" \"\$PYTHONPATH\" | tr ':' '\\n' | grep -v '$ASCEND_ROOT' | paste -sd: -); fi"
  echo "export ASCEND_TOOLKIT_HOME=$dir"
  if [ -f "$dir/set_env.sh" ]; then
    echo "source $dir/set_env.sh >/dev/null 2>&1"
  elif [ -f "$dir/setenv.bash" ]; then
    echo "source $dir/setenv.bash >/dev/null 2>&1"
  else
    log "$dir 下没有 set_env.sh/setenv.bash"
  fi
  echo 'echo "CANN $(basename "$ASCEND_TOOLKIT_HOME") | ASCEND_HOME_PATH=$ASCEND_HOME_PATH"'
}

cmd_latest() {
  local v="${1:-}"
  [ -n "$v" ] || { log "用法: latest <version>"; return 2; }
  [ -d "$TK_ROOT/$v" ] || { log "没有 $TK_ROOT/$v"; return 1; }
  ln -sfn "$TK_ROOT/$v" "$TK_ROOT/latest"
  log "latest -> $(readlink -f "$TK_ROOT/latest")（全局生效，注意别的脚本可能读这个软链）"
}

cmd_install() {
  local pkgdir="${1:-}"
  [ -n "$pkgdir" ] && [ -d "$pkgdir" ] || { log "用法: install <放 run 包的目录>"; return 2; }
  local tk
  tk=$(ls "$pkgdir"/Ascend-cann-toolkit_*_linux-*.run 2>/dev/null | head -1)
  [ -n "$tk" ] || { log "目录里没有 Ascend-cann-toolkit_*.run"; return 1; }

  chmod +x "$pkgdir"/*.run 2>/dev/null
  log "安装 $(basename "$tk") → $ASCEND_ROOT"
  "$tk" --install --quiet --install-path="$ASCEND_ROOT" || { log "toolkit 安装失败"; return 1; }

  # 算子二进制包（910B 等），有就装，没有不报错
  for k in "$pkgdir"/Ascend-cann-kernels-*.run; do
    [ -e "$k" ] || continue
    log "安装 $(basename "$k")"
    "$k" --install --quiet --install-path="$ASCEND_ROOT" || log "kernels 安装失败（可忽略）"
  done

  installed
  log "完成。切换：source <(bash $0 env $(installed | tail -1))"
}

cmd_pack() {
  local v="${1:-}"
  [ -n "$v" ] || { log "用法: pack <version>"; return 2; }
  [ -d "$TK_ROOT/$v" ] || { log "没有 $TK_ROOT/$v"; return 1; }
  mkdir -p "$OPT_DIR"
  local out="$OPT_DIR/cann-$v.tar.zst"
  log "打包 $TK_ROOT/$v → $out"
  tar -C "$ASCEND_ROOT" -I 'zstd -T0 -3' -cpf "$out" "ascend-toolkit/$v" || \
  tar -C "$ASCEND_ROOT" -cpf "${out%.zst}" "ascend-toolkit/$v"
  ls -lh "$OPT_DIR"/cann-"$v".tar* 2>/dev/null
}

cmd_restore() {
  local f
  f=$(ls -1 "$OPT_DIR"/cann-*.tar.zst "$OPT_DIR"/cann-*.tar 2>/dev/null | sort -V | tail -1)
  [ -n "$f" ] || { log "$OPT_DIR 下没有 cann-*.tar[.zst]"; return 1; }
  log "解包 $f → $ASCEND_ROOT"
  case "$f" in
    *.zst) tar -C "$ASCEND_ROOT" -I zstd -xpf "$f" ;;
    *)     tar -C "$ASCEND_ROOT" -xpf "$f" ;;
  esac
  installed
}

case "${1:-list}" in
  list)    cmd_list ;;
  env)     cmd_env "$VERSION" ;;
  install) cmd_install "${2:-}" ;;
  pack)    cmd_pack "$VERSION" ;;
  latest)  cmd_latest "$VERSION" ;;
  restore) cmd_restore ;;
  *) echo "用法: bash $0 {list|env <ver>|latest <ver>|install <dir>|pack <ver>|restore}"; exit 2 ;;
esac
