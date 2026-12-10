#!/usr/bin/env bash
# 把 Notebook 做成"和判题机同一套 CANN 环境"：
#   * CANN 9.1.0 装到判题机同款路径 /home/developer/Ascend/cann-9.1.0
#   * 所有 shell（login / non-login / sudo -i）默认就是这套
#   * /usr/local/Ascend/ascend-toolkit/latest 指向它（写死 latest 的构建脚本也跟着走）
#   * STRICT=1 时把镜像自带的 9.2.1 挪走并挂成指向 9.1.0 的软链（可回滚）
#   * STRIP=1 时删掉我为了远程访问装的额外组件
#
#   bash parity_env.sh              # 默认：装 9.1.0 对齐判题机
#   SKIP_JUDGE=1 bash parity_env.sh # 跳过 9.1.0/ops，直接用镜像自带 9.2.1（最省事）
#   STRICT=1 bash parity_env.sh     # 连 9.2.1 一起隐藏
#   STRICT=1 STRIP=1 bash parity_env.sh
set -uo pipefail

JUDGE_ROOT="${JUDGE_ROOT:-/home/developer/Ascend}"
JUDGE_HOME="$JUDGE_ROOT/cann-9.1.0"
PKG_URL="${CANN91_URL:-https://ascend-repo.obs.cn-east-2.myhuaweicloud.com/CANN/CANN%209.1.0/Ascend-cann-toolkit_9.1.0_linux-aarch64.run}"
STRICT="${STRICT:-0}"
STRIP="${STRIP:-0}"
LOG="/opt/atomgit/logs/parity.log"
mkdir -p "$(dirname "$LOG")"
exec >>"$LOG" 2>&1
echo "================ $(date -Is) parity strict=$STRICT strip=$STRIP ================"

as_root() { sudo -n "$@"; }
if ! sudo -n true 2>/dev/null; then
  echo "FATAL: sudo -n 不可用，无法安装到 /home/developer（后续步骤会失败）"
  exit 3
fi

touch /opt/atomgit/PROVISIONING
echo "provisioning started $(date -Is)"

# ---------- 0. dsh 并行安装（与 CANN 安装同时跑，省 ~2.5 分钟）----------
install_dsh() {
  local V=v24.19.0 DSH_VER="${DSH_VERSION:-0.2.2-rc.1}"
  command -v node >/dev/null || {
    cd /tmp || return 1
    curl -fsSL --max-time 180 -o node.tar.xz "https://npmmirror.com/mirrors/node/$V/node-$V-linux-arm64.tar.xz" || return 1
    as_root mkdir -p /usr/local/node-$V
    as_root tar -xJf node.tar.xz -C /usr/local/node-$V --strip-components=1
    for b in node npm npx; do as_root ln -sf /usr/local/node-$V/bin/$b /usr/local/bin/$b; done
  }
  command -v dsh >/dev/null || {
    as_root env PATH=/usr/local/bin:/usr/bin:/bin timeout 420 npm install -g "@deepseek-ai/dsh@$DSH_VER" "@deepseek-ai/dsh-web" >/dev/null 2>&1
  }
  # npm 不稳时的兜底：从仓库里的 9 个分片还原（177MB，ghfast 镜像）
  if [ ! -f "/usr/local/node-$V/lib/node_modules/@deepseek-ai/dsh/lib/bin.js" ]; then
    echo "npm 未成功，改用仓库分片还原 dsh"
    local d=/tmp/dshparts; rm -rf "$d"; mkdir -p "$d"
    local base="https://ghfast.top/https://raw.githubusercontent.com/supermeipork/cann_infinite/main/assets/dsh-parts"
    local ok=1
    for i in 00 01 02 03 04 05 06 07 08; do
      curl -fsSL --max-time 90 "$base/opt-dsh.part-$i" -o "$d/part-$i" || { ok=0; break; }
    done
    if [ "$ok" = "1" ]; then
      cat "$d"/part-* | tar -C / -xzpf - 2>/dev/null && echo "dsh 分片还原完成"
    else
      echo "!! 分片下载失败"
    fi
    rm -rf "$d"
  fi

  local binjs="/usr/local/node-$V/lib/node_modules/@deepseek-ai/dsh/lib/bin.js"
  if [ -f "$binjs" ] && { [ ! -x /usr/local/bin/dsh ] || ! /usr/local/bin/dsh --version >/dev/null 2>&1; }; then
    {
      echo '#!/bin/sh'
      echo "exec /usr/local/node-$V/bin/node $binjs \"\$@\""
    } | as_root tee /usr/local/bin/dsh >/dev/null
    as_root chmod 755 /usr/local/bin/dsh
    echo "dsh wrapper 已生成"
  fi
  # dsh 的插件管理器要调 pnpm
  command -v pnpm >/dev/null || {
    as_root env PATH=/usr/local/bin:/usr/bin:/bin npm install -g pnpm >/dev/null 2>&1
    as_root ln -sf /usr/local/node-$V/bin/pnpm /usr/local/bin/pnpm
  }
  command -v dsh >/dev/null && echo "dsh ready: $(readlink -f /usr/local/bin/dsh)"
}
if [ ! -x /usr/local/bin/dsh ]; then
  echo "dsh 缺失，后台安装（与 CANN 并行）"
  install_dsh &
  DSH_PID=$!
fi

SKIP_JUDGE="${SKIP_JUDGE:-0}"

# ---------- 1. 安装到判题机路径 ----------
if [ "$SKIP_JUDGE" = "1" ]; then
  echo "SKIP_JUDGE=1：跳过 9.1.0 toolkit 与 910b ops，直接使用镜像自带 CANN 9.2.1"
fi

if [ "$SKIP_JUDGE" != "1" ] && [ ! -f "$JUDGE_HOME/opp/version.info" ]; then   # 用文件判断，防止半截安装被当成成功
  as_root mkdir -p "$JUDGE_ROOT"
  # 关键：sudo 下 PATH 被重置，找不到 python3，安装器会直接失败。
  # 所以目录交给当前用户，安装器用普通用户身份跑。
  # 目录里可能有上一次 root 安装的残留（METADATA PermissionError），先整体清掉。
  as_root chown -R "$(id -u):$(id -g)" "$JUDGE_ROOT" 2>/dev/null || true
  if [ -d "$JUDGE_ROOT/cann-9.1.0" ] && [ ! -f "$JUDGE_ROOT/cann-9.1.0/opp/version.info" ]; then
    echo "检测到半截安装，清理后重装"
    as_root rm -rf "$JUDGE_ROOT/cann-9.1.0"
  fi
  cd /tmp || exit 1
  [ -s cann91.run ] || curl -fsSL --retry 3 --max-time 300 -o cann91.run "$PKG_URL" || { echo "下载失败"; exit 1; }
  chmod +x cann91.run
  t0=$(date +%s)
  ./cann91.run --install --quiet --install-path="$JUDGE_ROOT" || { echo "安装失败"; exit 1; }
  echo "install $(( $(date +%s) - t0 ))s -> $JUDGE_HOME"
fi

# ---------- 1b. 910b ops 算子包（9.1.0，与判题机一致） ----------
# 关键：不能预先建软链或占位目录。安装器见到同名目录会走"升级/卸载"路径，
# 而它要找的是 share/info/ops_*/script/opp_uninstall.sh，缺失就报
# ERR_NO:0x0080 并整体失败（实测踩过）。所以：先清干净，再装，装完校验 7 个子包。
OPS_RUN=/opt/atomgit/artifacts/cann910b-ops.run
KERNEL_DIR="$JUDGE_HOME/opp/built-in/op_impl/ai_core/tbe/kernel/ascend910b"
OPS_OK=1
for d in ops_legacy ops_math ops_nn ops_transformer ops_ras ops_cv ops_oam; do
  [ -d "$KERNEL_DIR/$d" ] && [ ! -L "$KERNEL_DIR/$d" ] || { OPS_OK=0; break; }
done

if [ "$SKIP_JUDGE" = "1" ]; then
  echo "SKIP_JUDGE=1：跳过 910b ops"
elif [ "$OPS_OK" != "1" ]; then
  if [ -s "$OPS_RUN" ]; then
    echo "安装 910b ops（本地缓存，先清理占位目录）"
    # 清掉软链/半截目录，避免安装器走卸载分支
    for d in ops_legacy ops_math ops_nn ops_transformer ops_ras ops_cv ops_oam; do
      if [ -L "$KERNEL_DIR/$d" ]; then
        as_root rm -f "$KERNEL_DIR/$d"
      fi
    done
    t0=$(date +%s)
    chmod +x "$OPS_RUN"
    "$OPS_RUN" --install --quiet --install-path="$JUDGE_ROOT" 2>&1 | tail -3
    echo "ops install $(( $(date +%s) - t0 ))s"
    # 校验
    OPS_CNT=0
    for d in ops_legacy ops_math ops_nn ops_transformer ops_ras ops_cv ops_oam; do
      [ -d "$KERNEL_DIR/$d" ] && [ ! -L "$KERNEL_DIR/$d" ] && OPS_CNT=$((OPS_CNT+1))
    done
    echo "ops 子包到位: $OPS_CNT/7"
    [ "$OPS_CNT" -lt 7 ] && echo "!! ops 不完整（见 /opt/atomgit/var/log/ascend_seclog/ascend_ops_910b_install.log）"
  else
    echo "!! 缺少 $OPS_RUN（2.3GB），跳过 ops 安装"
  fi
else
  echo "910b ops 已完整，跳过"
fi

# ---------- 2. 全局默认 ----------
if [ "$SKIP_JUDGE" = "1" ]; then
  JUDGE_HOME=/usr/local/Ascend/cann-9.2.1
  JUDGE_ROOT=/usr/local/Ascend
fi

ENV_BODY="# CANN 环境（parity_env.sh 生成，JUDGE=$SKIP_JUDGE）
unset ASCEND_HOME_PATH ASCEND_OPP_PATH ASCEND_AICPU_PATH ASCEND_TOOLKIT_HOME ASCEND_CANN_PACKAGE_PATH 2>/dev/null
export ASCEND_HOME_PATH=$JUDGE_HOME
export ASCEND_TOOLKIT_HOME=$JUDGE_HOME
export ASCEND_OPP_PATH=$JUDGE_HOME/opp
# 9.1.0 的 aarch64 toolkit 缺 libacl_dvpp*（DVPP 整套），用镜像自带的 9.2.1 库兜底。
# 顺序很关键：9.1.0 自己的库在前，9.2.1 只补缺失的那几个，实测 aclInit 返回 0。
export LD_LIBRARY_PATH="$JUDGE_HOME/lib64:/usr/local/Ascend/cann-9.2.1/lib64:/usr/local/Ascend/driver/lib64:/usr/local/Ascend/driver/lib64/common:/usr/local/Ascend/driver/lib64/driver:$LD_LIBRARY_PATH"
. $JUDGE_HOME/set_env.sh 2>/dev/null
export PATH=$JUDGE_HOME/bin:/usr/local/Ascend/driver/tools:\$PATH
"
# 清掉之前版本留下的 profile.d 片段（zz- 排序在 99 之后，会把 9.1.0 覆盖回去）
as_root rm -f /etc/profile.d/zz-cann91.sh /etc/profile.d/cann91.sh /etc/profile.d/zzz-judge-cann.sh 2>/dev/null

printf '%s' "$ENV_BODY" | as_root tee /etc/profile.d/zzz-judge-cann.sh >/dev/null
as_root chmod 644 /etc/profile.d/zzz-judge-cann.sh

# 清掉旧版本留下的 env 引用，避免后 source 的把 9.1.0 覆盖回去
sed -i '/restore\/env.sh/d;/cann91_install/d' ~/.bashrc /root/.bashrc 2>/dev/null

# 非登录 shell / 非交互（bash -c）也要生效
grep -q "zzz-judge-cann" ~/.bashrc 2>/dev/null || \
  printf '\n[ -f /etc/profile.d/zzz-judge-cann.sh ] && . /etc/profile.d/zzz-judge-cann.sh\n' >> ~/.bashrc
grep -q "zzz-judge-cann" /root/.bashrc 2>/dev/null || \
  printf '\n[ -f /etc/profile.d/zzz-judge-cann.sh ] && . /etc/profile.d/zzz-judge-cann.sh\n' | as_root tee -a /root/.bashrc >/dev/null

# Jupyter kernel 的环境来自 Jupyter 服务进程（镜像启动时是 9.2.1），
# 用 IPython startup 在 kernel 里覆盖，保证 notebook 里也是判题机环境
mkdir -p ~/.ipython/profile_default/startup
cat > ~/.ipython/profile_default/startup/00_cann91.py <<'PY'
import os
HOME = "/home/developer/Ascend/cann-9.1.0"
os.environ["ASCEND_HOME_PATH"] = HOME
os.environ["ASCEND_TOOLKIT_HOME"] = HOME
os.environ["ASCEND_OPP_PATH"] = HOME + "/opp"
for var, sub in (("PATH", "bin"), ("LD_LIBRARY_PATH", "lib64"), ("PYTHONPATH", "python/site-packages")):
    parts = [p for p in os.environ.get(var, "").split(":") if p and "/usr/local/Ascend/cann-9.2.1" not in p]
    os.environ[var] = ":".join([f"{HOME}/{sub}"] + parts)
PY

# /etc/environment（ssh / cron / 非 shell 进程）
as_root sed -i '/^ASCEND_HOME_PATH=/d;/^ASCEND_TOOLKIT_HOME=/d' /etc/environment 2>/dev/null
printf 'ASCEND_HOME_PATH=%s\nASCEND_TOOLKIT_HOME=%s\n' "$JUDGE_HOME" "$JUDGE_HOME" | as_root tee -a /etc/environment >/dev/null

# 安装器在 CWD 解压出的临时目录，别让它进快照
rm -rf /opt/atomgit/selfgz* /tmp/selfgz* 2>/dev/null

# ---------- 3. latest / 9.2.1 ----------
# CANN_MODE:
#   parity(默认)  env/OPP 指 9.1.0，latest 留 9.2.1 给 torch_npu
#   strict        latest 也指 9.1.0，彻底不用 9.2.1（torch_npu 会 import 失败）
#   purge         把 9.2.1 移走并挂成指向 9.1.0 的软链（最彻底，torch 不可用）
MODE="${CANN_MODE:-parity}"
case "$MODE" in
  strict)
    as_root ln -sfn "$JUDGE_HOME" /usr/local/Ascend/ascend-toolkit/latest ;;
  purge)
    if [ -d /usr/local/Ascend/cann-9.2.1 ] && [ ! -L /usr/local/Ascend/cann-9.2.1 ]; then
      as_root mv /usr/local/Ascend/cann-9.2.1 /usr/local/Ascend/.cann-9.2.1.off
      as_root ln -sfn "$JUDGE_HOME" /usr/local/Ascend/cann-9.2.1
    fi
    as_root ln -sfn "$JUDGE_HOME" /usr/local/Ascend/ascend-toolkit/latest ;;
  *)
    : ;;
esac
echo "CANN_MODE=$MODE latest -> $(readlink -f /usr/local/Ascend/ascend-toolkit/latest 2>/dev/null)"

# ---------- 5. STRIP：删掉额外组件 ----------
if [ "$STRIP" = "1" ]; then
  pkill -x code-server 2>/dev/null
  pkill -x cloudflared 2>/dev/null
  as_root rm -rf /opt/atomgit/cs /opt/atomgit/.local /tmp/cf /tmp/bore /tmp/cann91 /tmp/cs.tgz
  as_root apt-get -qq purge -y openssh-server >/dev/null 2>&1
  echo "已删除 code-server / cloudflared / bore / openssh-server"
fi

if [ -n "${DSH_PID:-}" ]; then
  echo "等待 dsh 安装完成 ..."
  for _ in $(seq 1 96); do
    [ -x /usr/local/bin/dsh ] && /usr/local/bin/dsh --version >/dev/null 2>&1 && break
    sleep 5
  done
  /usr/local/bin/dsh --version >/dev/null 2>&1 && echo "dsh ready" || echo "!! dsh 安装失败（不影响 CANN 环境）"
  unset DSH_PID
fi


# 兜底：npm 有时不生成 bin 链接，这里强制写一个包装脚本
if [ ! -x /usr/local/bin/dsh ] && [ -f /usr/local/node-v24.19.0/lib/node_modules/@deepseek-ai/dsh/lib/bin.js ]; then
  printf '#!/bin/sh\nexec /usr/local/node-v24.19.0/bin/node /usr/local/node-v24.19.0/lib/node_modules/@deepseek-ai/dsh/lib/bin.js "$@"\n' \
    | as_root tee /usr/local/bin/dsh >/dev/null
  as_root chmod 755 /usr/local/bin/dsh
  echo "dsh wrapper 已补建"
fi

# ---------- Jupyter 反代 + dsh 全家桶 ----------
JID=4ea8662499034ec1955e7f8cc6453d26
proxy_loaded() {
  local code
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://127.0.0.1:8888/online-action/$JID/proxy/3091/" 2>/dev/null)
  # 404 = 扩展没加载；其它（500/502/503）说明 /proxy/ 路由已经在了
  [ -n "$code" ] && [ "$code" != "404" ] && [ "$code" != "000" ]
}

ensure_proxy_ext() {
  /opt/venv/bin/python -c "import jupyter_server_proxy" 2>/dev/null || \
    sudo -n /opt/venv/bin/pip install -q jupyter-server-proxy || return 1
  sudo -n mkdir -p /usr/local/etc/jupyter
  local cfg=/usr/local/etc/jupyter/jupyter_server_config.py
  grep -q jupyter_server_proxy "$cfg" 2>/dev/null || \
    printf 'c.ServerApp.jpserver_extensions = {"jupyter_server_proxy": True}\n' | sudo -n tee "$cfg" >/dev/null
}

fetch_repo() {
  local d="$HOME/cann_infinite"
  [ -x "$d/bin/dshstack.sh" ] && return 0
  rm -rf "$d"; mkdir -p "$d"
  curl -fsSL --max-time 60 \
    "https://ghfast.top/https://github.com/supermeipork/cann_infinite/archive/refs/heads/main.tar.gz" \
    | tar xz -C "$d" --strip-components=1 2>/dev/null && [ -x "$d/bin/dshstack.sh" ] && return 0
  timeout 120 git clone -q --depth 1 https://github.com/supermeipork/cann_infinite.git "$d" && return 0
  return 1
}

start_stack() {
  fetch_repo || { echo "!! 拉取 cann_infinite 失败"; return 1; }
  bash "$HOME/cann_infinite/bin/dshstack.sh" start >/dev/null 2>&1
}

ensure_proxy_ext || echo "!! proxy 扩展安装失败"
if ! proxy_loaded; then
  echo "Jupyter 还没加载 /proxy/，重启一次 Jupyter"
  ( sleep 3; sudo -n kill -TERM 1 ) >/dev/null 2>&1 &
  exit 0
fi
start_stack && echo "dsh stack started" || echo "!! dsh stack 启动失败"

# 固化"镜像基线"：此刻还没装用户包，之后的 pip 差异都相对它算
mkdir -p /opt/atomgit/labstate
[ -s /opt/atomgit/labstate/baseline.txt ] || pip freeze > /opt/atomgit/labstate/baseline.txt 2>/dev/null || true

# ---------- 6. 落地自检脚本并跑一遍 ----------
cat > /tmp/parity_check.sh <<'CHECK_EOF'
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
CHECK_EOF
as_root cp /tmp/parity_check.sh /home/developer/parity_check.sh
as_root chmod 755 /home/developer/parity_check.sh
bash /home/developer/parity_check.sh 2>&1 | as_root tee /opt/atomgit/parity_report.txt
rm -f /opt/atomgit/PROVISIONING
echo "provisioning done $(date -Is)"
