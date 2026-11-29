#!/usr/bin/env bash
# 每次实例重启后由 supervisor 通过 Jupyter 终端注入执行。
# 目标：60 秒内把代码/依赖/数据/模型拉回来，并把长任务从 checkpoint 续上。
#
# 环境变量（config.yaml 的 bootstrap.env 会注入）：
#   BOOT_GEN      本代实例标识，写完 .boot_id 后 supervisor 就不再重复注入
#   GIT_REMOTE    私有仓库地址（带 token），例如 https://oauth2:TOKEN@gitcode.com/meipork/labstate.git
#   GIT_BRANCH    main
#   RCLONE_REMOTE oss:bucket/labstate       # 可选
#   JOB_CMD       "bash run_job.sh"          # 可选，长任务入口
set -uo pipefail

WORKSPACE="${WORKSPACE:-/opt/atomgit}"
LOG_DIR="$WORKSPACE/logs"
BOOT_GEN="${BOOT_GEN:-manual-$(date +%s)}"
GIT_BRANCH="${GIT_BRANCH:-main}"
REPO="$WORKSPACE/repo"
mkdir -p "$LOG_DIR" "$WORKSPACE/data" "$WORKSPACE/models" "$WORKSPACE/ckpt"
exec > >(tee -a "$LOG_DIR/bootstrap.log") 2>&1
echo "================ $(date -Is) boot_gen=$BOOT_GEN ================"

# 1) 代码：优先浅克隆，已有则强制对齐远端
if [ -n "${GIT_REMOTE:-}" ]; then
  if [ ! -d "$REPO/.git" ]; then
    timeout 180 git clone --depth 1 -b "$GIT_BRANCH" "$GIT_REMOTE" "$REPO" || echo "!! clone 失败"
  else
    git -C "$REPO" fetch --depth 1 origin "$GIT_BRANCH" && git -C "$REPO" reset --hard FETCH_HEAD || echo "!! fetch 失败"
  fi
  git -C "$REPO" config user.email "agent@lab.local" || true
  git -C "$REPO" config user.name "lab-agent" || true
else
  echo "!! 未配置 GIT_REMOTE，跳过代码恢复"
fi

# 2) rclone（可选，用于大文件/模型/checkpoint）
if [ -n "${RCLONE_REMOTE:-}" ] && ! command -v rclone >/dev/null 2>&1; then
  curl -fsSL https://downloads.rclone.org/rclone-current-linux-amd64.zip -o /tmp/rclone.zip \
    && (cd /tmp && unzip -oq rclone.zip && cp rclone-*/rclone /usr/local/bin/ && chmod +x /usr/local/bin/rclone) \
    || pip install -q rclone-python 2>/dev/null || echo "!! rclone 安装失败"
fi

# 3) Python 依赖：本地 wheel 缓存优先（断网/省时），退化到在线安装
if [ -f "$REPO/requirements.txt" ]; then
  if [ -d "$WORKSPACE/wheels" ] && [ -n "$(ls -A "$WORKSPACE/wheels" 2>/dev/null)" ]; then
    pip install -q --no-index --find-links "$WORKSPACE/wheels" -r "$REPO/requirements.txt" || \
    pip install -q -r "$REPO/requirements.txt" || echo "!! pip 安装失败"
  else
    pip install -q -r "$REPO/requirements.txt" || echo "!! pip 安装失败"
  fi
fi

# 4) 数据 / 模型 / checkpoint：并行拉，谁先到谁先用
pull() {  # pull <remote-subdir> <local-dir>
  [ -n "${RCLONE_REMOTE:-}" ] || return 0
  rclone copy "$RCLONE_REMOTE/$1" "$2" --transfers 16 --checkers 32 --fast-list --quiet \
    && echo "ok  $1 -> $2" || echo "!!  $1 拉取失败"
}
pull data   "$WORKSPACE/data"  &
pull models "$WORKSPACE/models" &
pull ckpt   "$WORKSPACE/ckpt"  &
wait

# 4.5) CANN 版本：镜像自带 9.2.1，想用 9.1.0 就现场装（OBS 37MB/s，约 3 分钟）
if [ -n "${CANN_VERSION:-}" ] && [ -f "$WORKSPACE/restore/cann91_install.sh" ]; then
  bash "$WORKSPACE/restore/cann91_install.sh" || echo "!! CANN $CANN_VERSION 安装失败"
  echo "CANN $CANN_VERSION 就绪（env: $WORKSPACE/restore/env.sh）"
fi

# 5) 长任务：tmux 里起，断线不影响；已有同名 session 则跳过
if [ -n "${JOB_CMD:-}" ] && [ -d "$REPO" ]; then
  if tmux has-session -t job 2>/dev/null; then
    echo "tmux session 'job' 已存在"
  else
    tmux new-session -d -s job "source $WORKSPACE/restore/env.sh 2>/dev/null; cd '$REPO' && $JOB_CMD 2>&1 | tee -a $LOG_DIR/job.log"
    echo "已启动长任务: $JOB_CMD"
  fi
fi

# 5.5) 远程访问（可选）：REMOTE_ACCESS=bore|pinggy|serveo|vps|code-server
if [ -n "${REMOTE_ACCESS:-}" ] && [ -f "$WORKSPACE/restore/remote_access.sh" ]; then
  ( REMOTE_ACCESS="$REMOTE_ACCESS" REPO="$REPO" bash "$WORKSPACE/restore/remote_access.sh" "$REMOTE_ACCESS" & )
  echo "远程访问隧道已后台启动: $REMOTE_ACCESS"
fi

# 6) 标记本代已完成恢复（supervisor 靠这个文件判重）
printf '%s' "$BOOT_GEN" > "$WORKSPACE/.boot_id"
echo "================ $(date -Is) bootstrap done ================"
