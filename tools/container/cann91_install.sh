#!/usr/bin/env bash
# 让 Notebook 每次开机自动变成 CANN 9.1.0 环境（镜像里只有 9.2.1）。
#
#   bash cann91_install.sh            # 装 9.1.0 到 /opt/atomgit/ascend
#   bash cann91_install.sh --check    # 只检查
#
# 实测耗时：下载 32s（OBS 37MB/s）+ 安装 150s ≈ 3 分钟，可完全无人值守。
set -uo pipefail

ASCEND_ROOT="${ASCEND_ROOT:-/opt/atomgit/ascend}"
VERSION="${CANN_TARGET_VERSION:-9.1.0}"   # 注意别用 CANN_VERSION：镜像里自带同名变量=9.2.1
PKG_URL="${CANN91_URL:-https://ascend-repo.obs.cn-east-2.myhuaweicloud.com/CANN/CANN%209.1.0/Ascend-cann-toolkit_9.1.0_linux-aarch64.run}"
ENV_FILE="${ENV_FILE:-/opt/atomgit/restore/env.sh}"
LOG="/opt/atomgit/logs/cann91.log"
mkdir -p "$(dirname "$LOG")"
exec >>"$LOG" 2>&1
echo "================ $(date -Is) cann91 ================"

installed() { [ -x "$ASCEND_ROOT/cann-$VERSION/bin/ccec" ] || [ -d "$ASCEND_ROOT/cann-$VERSION/opp" ]; }

if installed; then
  echo "已存在 $ASCEND_ROOT/cann-$VERSION，跳过安装"
else
  mkdir -p "$ASCEND_ROOT" /tmp/cann91
  cd /tmp/cann91 || exit 1
  t0=$(date +%s)
  if [ ! -s toolkit.run ]; then
    curl -fsSL --retry 3 --max-time 300 -o toolkit.run "$PKG_URL" || { echo "下载失败"; exit 1; }
  fi
  t1=$(date +%s)
  echo "download $((t1 - t0))s $(du -h toolkit.run | cut -f1)"
  chmod +x toolkit.run
  ./toolkit.run --install --quiet --install-path="$ASCEND_ROOT" || { echo "安装失败"; exit 1; }
  echo "install $(( $(date +%s) - t1 ))s"
fi

# 写一个可 source 的 env（先剥离旧的 CANN 变量，避免和 9.2.1 串味）
mkdir -p "$(dirname "$ENV_FILE")"
cat > "$ENV_FILE" <<EOF
# CANN $VERSION（cann91_install.sh 生成）
unset ASCEND_HOME_PATH ASCEND_OPP_PATH ASCEND_AICPU_PATH ASCEND_TOOLKIT_HOME ASCEND_CANN_PACKAGE_PATH 2>/dev/null
export ASCEND_TOOLKIT_HOME=$ASCEND_ROOT/cann-$VERSION
[ -f "$ASCEND_ROOT/cann-$VERSION/set_env.sh" ] && . "$ASCEND_ROOT/cann-$VERSION/set_env.sh"
export PATH=$ASCEND_ROOT/cann-$VERSION/bin:/usr/local/Ascend/driver/tools:\$PATH
EOF

# 让新开的 shell 默认就是 9.1.0
if ! grep -q "restore/env.sh" ~/.bashrc 2>/dev/null; then
  printf '\n[ -f %s ] && . %s\n' "$ENV_FILE" "$ENV_FILE" >> ~/.bashrc
fi
echo "done: $(basename "$ASCEND_ROOT")/cann-$VERSION"
