#!/usr/bin/env bash
# 首次在新 Notebook 里跑一次，把"可自愈"的骨架搭好。
# 之后每次重启都由外部 supervisor 自动执行 /workspace/restore/bootstrap.sh。
#
#   export GIT_REMOTE='https://oauth2:<TOKEN>@gitcode.com/meipork/labstate.git'
#   export RCLONE_REMOTE='oss:mybucket/labstate'
#   bash first_boot.sh
set -euo pipefail

WORKSPACE="${WORKSPACE:-/workspace}"
REPO="$WORKSPACE/repo"
RESTORE="$WORKSPACE/restore"

mkdir -p "$RESTORE" "$WORKSPACE/logs" "$WORKSPACE/data" "$WORKSPACE/models" "$WORKSPACE/ckpt"

# 1) 代码仓库
if [ ! -d "$REPO/.git" ]; then
  git clone --depth 1 "${GIT_REMOTE:?先 export GIT_REMOTE=...}" "$REPO"
fi
git -C "$REPO" config user.email "agent@lab.local"
git -C "$REPO" config user.name "lab-agent"

# 2) 恢复脚本 + 存档 agent 放进仓库，保证下次重启有东西可拉
cp -f "$(dirname "$0")/bootstrap.sh" "$REPO/bootstrap.sh" 2>/dev/null || true
cp -f "$(dirname "$0")/agent.py" "$REPO/agent.py" 2>/dev/null || true
cp -f "$(dirname "$0")/remote_access.sh" "$REPO/remote_access.sh" 2>/dev/null || true
cp -f "$(dirname "$0")/cann_version.sh" "$REPO/cann_version.sh" 2>/dev/null || true
mkdir -p "$REPO/restore"
cp -f "$(dirname "$0")/bootstrap.sh" "$RESTORE/bootstrap.sh"
cp -f "$(dirname "$0")/remote_access.sh" "$RESTORE/remote_access.sh" 2>/dev/null || true
cp -f "$(dirname "$0")/cann_version.sh" "$RESTORE/cann_version.sh" 2>/dev/null || true
chmod +x "$RESTORE/bootstrap.sh" || true

# 3) 依赖（requirements.txt 里写死版本，重启后装得快）
[ -f "$REPO/requirements.txt" ] && pip install -q -r "$REPO/requirements.txt" || true

# 4) wheel 缓存：只下一次，之后 bootstrap 用 --no-index 秒装
mkdir -p "$WORKSPACE/wheels"
[ -f "$REPO/requirements.txt" ] && \
  pip download -q -d "$WORKSPACE/wheels" -r "$REPO/requirements.txt" || true

# 5) 起存档 agent（每 2 分钟 push，磁盘被清也不丢代码）
if ! tmux has-session -t agent 2>/dev/null; then
  tmux new-session -d -s agent \
    "python $REPO/agent.py --repo $REPO --interval 120 --sync-ckpt 2>&1 | tee -a $WORKSPACE/logs/agent.log"
fi

echo "骨架就绪："
echo "  repo    : $REPO"
echo "  restore : $RESTORE/bootstrap.sh"
echo "  agent   : tmux attach -t agent"
echo "下一步把 restore/bootstrap.sh + run_job.sh 提交到 $GIT_REMOTE"
