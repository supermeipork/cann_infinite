#!/usr/bin/env bash
# 判题机 / 本机 环境对照自检
#   bash /home/developer/parity_check.sh
# 判题机规格取自实测表（910B4 / 20 AIC / 40 AIV / 32G / 168M / 192K / CANN 9.1.0 / Driver 25.5.1 / MindStudio 26.1.0）
set -uo pipefail

pass=0; diff=0
row() {  # row 名称 期望 实际
  local name="$1" exp="$2" got="$3" mark
  if [ "$exp" = "$got" ]; then mark="✅"; pass=$((pass+1)); else mark="⚠️ "; diff=$((diff+1)); fi
  printf '%-22s %-42s %-42s %s\n' "$name" "$exp" "$got" "$mark"
}

# 不信任继承来的 ASCEND_HOME_PATH（Jupyter kernel 里可能还是镜像的 9.2.1）
if [ -f /etc/profile.d/zzz-judge-cann.sh ]; then . /etc/profile.d/zzz-judge-cann.sh; fi
. /home/developer/Ascend/cann-9.1.0/set_env.sh 2>/dev/null || true
INI=$(find /home/developer/Ascend/cann-9.1.0 -name "Ascend910B4-1.ini" 2>/dev/null | head -1)
val() { grep -m1 "^$1=" "$INI" 2>/dev/null | cut -d= -f2; }

export LD_LIBRARY_PATH="/usr/local/Ascend/driver/lib64:/usr/local/Ascend/driver/lib64/common:/usr/local/Ascend/driver/lib64/driver:${LD_LIBRARY_PATH:-}"
NPU_NAME=$(npu-smi info 2>/dev/null | grep -oE "910B[0-9]?" | head -1)
DRV=""
for i in 0 1 2 3 4 5 6 7; do
  v=$(npu-smi info -t board -i "$i" 2>/dev/null | awk -F: '/Software Version/{gsub(/ /,"",$2);print $2}')
  [ -n "$v" ] && DRV="$v" && break
done
OS_VER=$(grep -oE "[0-9]+\.[0-9]+\.[0-9]+" /etc/os-release | head -1)
MS=$(pip list 2>/dev/null | awk '/mindstudio-kl /{print $2}')
CCEC=$(command -v ccec 2>/dev/null)

echo "================ 判题机 vs 本机 ================"
printf '%-22s %-42s %-42s %s\n' "项" "判题机" "本机" "结果"
echo "---------------- 硬件 ----------------"
row "NPU"            "910B4"            "${NPU_NAME:-?}"
row "AI Core"       "20"               "$(val ai_core_cnt)"
row "Vector Core"   "40"               "$(val vector_core_cnt)"
row "HBM(bytes)"    "34359738368"      "$(val memory_size)"
row "L2(bytes)"     "176160768"        "$(val l2_size)"
row "UB(bytes)"     "196608"           "$(val ub_size)"
row "CPU 核数"      "24"               "$(nproc)"
row "OS"            "22.04.4"          "${OS_VER:-?}"
echo "---------------- 软件 ----------------"
row "CANN"          "9.1.0"            "$(cat "$ASCEND_HOME_PATH/opp/version.info" 2>/dev/null | awk -F= '/^Version=/{print $2}')"
row "ASCEND_HOME"   "/home/developer/Ascend/cann-9.1.0" "$ASCEND_HOME_PATH"
row "Driver"        "25.5.1"           "${DRV:-?}"
row "MindStudio"    "26.1.0"           "${MS:-?}"
row "ccec 路径"     "/home/developer/Ascend/cann-9.1.0/bin/ccec" "$CCEC"
echo "------------------------------------------------"
echo "一致 $pass 项，差异 $diff 项（CPU 核数受 flavor 限制、OS 小版本属于镜像底包，容器内无法修改）"
