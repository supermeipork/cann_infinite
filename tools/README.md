# GitCode Notebook 续命系统（labctl）

把 `https://gitcode.com/user/meipork/notebook/lab` 这种"2 小时一刀、关机清盘"的
免费算力，做成**接近不停机**的连续开发环境：关机后 60–120 秒自动重新拉起，
起来后自动恢复代码/依赖/数据/checkpoint，并把长任务从断点续上。

---

## 0. 先把话说清楚

| 问题 | 事实 |
|---|---|
| 2 小时是前端计时器吗？ | 不是。[官方文档](https://docs.gitcode.com/docs/help/home/ai-community/ai-notebook) 写死"一次启动 2 小时"，服务端控制面到点直接释放 Pod，容器内改时钟、改进程、保活 Jupyter 都没用 |
| 能不能从容器里"续命"？ | 不能。Pod 被删，里面所有进程一起没 |
| 那这套东西做到什么？ | **自动续接**：检测关机 → 重放"激活"请求 → 等实例起来 → 注入恢复脚本。实测停机窗口 = 轮询间隔 + 实例启动时间，通常 60–120 秒，占比 < 2% |
| 磁盘清空怎么办？ | 三层外置：git（代码/脚本）、rclone→OSS/S3（数据/模型）、checkpoint（训练断点）。恢复脚本 60 秒内拉回 |
| 能直接 ssh / VS Code Remote 连吗？ | 平台没有公网端口也没有 sshd，直连不行；容器往外打反向隧道后可以，见[第 10 节](#10-本机-vs-code--ssh-直连不走平台-ui) |

换句话说：**单实例不可能无限，但"会话链"可以无限**。2 小时 × N 段，中间只掉 1 分钟。

```
        ┌────────────── 外部守护（WSL / VPS / GitHub Actions）──────────────┐
        │  labctl supervise                                                  │
        │   每 15s GET /aihub/api/v1/notebook/detail                          │
        │   status=2(closed) ──► 回放 POST /aihub/api/v1/notebook             │
        │   status=1(open)   ──► 读 /workspace/.boot_id，不等于本代就注入：   │
        │                        BOOT_GEN=<gen> bash /workspace/restore/...   │
        └───────────────┬────────────────────────────────────────────────────┘
                        │ HTTPS + 你的 Cookie
        ┌───────────────▼────────────────────────────────────────────────────┐
        │  GitCode Notebook（2h 后必死）                                      │
        │   bootstrap.sh: git clone → pip(wheels) → rclone data/models → tmux │
        │   agent.py: 每 120s git push，每 10min rclone ckpt                  │
        └────────────────────────────────────────────────────────────────────┘
```

---

## 1. 目录

```
labctl/
  client.py       AIHub 接口封装（detail / replay / pause / enable_operation）
  supervisor.py   状态机：检测关机 → 拉起 → 注入 bootstrap（bootstrap 在后台线程，不阻塞轮询）
  jupyter.py      Jupyter REST + 终端 WebSocket，往新实例里塞命令
  capture.py      Playwright 抓一次真实"激活"请求 + Cookie + Jupyter 地址
  cli.py          status / capture / supervise / probe / start / stop / stats
container/
  bootstrap.sh    重启后 60 秒恢复现场（幂等）
  agent.py        容器内自动存档（git push + rclone，SIGTERM 兜底）
  first_boot.sh   第一次在新实例里手动跑一遍，搭骨架
  keepalive.js    浏览器端保活（绕后台节流 + 保 Jupyter WS + 自动点激活）
  train_resume_template.py  断点续训模板（原子落盘 + 轮换）
deploy/           systemd / GitHub Actions / setup.sh
tests/            mock_aihub.py + test_supervisor.py（端到端验证）
```

---

## 2. 五步跑起来

```bash
cd gitcode-lab-keepalive
bash deploy/setup.sh                 # 装依赖 + playwright chromium + 生成 config.yaml
```

**① 抓登录态和激活请求**（只需要做一次，浏览器会弹出来，手动登录并点一次"激活 Notebook"）

```bash
python3 -m labctl.cli capture --url https://gitcode.com/user/meipork/notebook/lab
```

产出：

- `state/cookies.json` —— `.gitcode.com` 的登录 Cookie
- `state/start_request.json` —— 原始 `POST /aihub/api/v1/notebook`（method/headers/body 全都有）
- `state/lab_endpoint.json` —— 实例的 Jupyter 地址（带 token）

**② 改 `config.yaml`**：把 `bootstrap.command` 里的 `GIT_REMOTE` / `RCLONE_REMOTE` / `JOB_CMD` 换成你的。

**③ 启守护**

```bash
python3 -m labctl.cli supervise -v            # 前台跑，先看它工作
```

看到这样就算通了：

```
状态 closed -> open (gen=notebook_id=...|start_time=...)
注入 bootstrap: BOOT_GEN='...' bash /workspace/restore/bootstrap.sh
```

**④ 挂成服务**（三选一，见第 6 节）

**⑤ 在 Notebook 里跑一次 `container/first_boot.sh`**，把骨架和 agent 建好。

---

## 3. 为什么能判重、不会重复灌脚本

`gen` = `notebook_id + start_time + instance_id...` 里能拿到的字段拼起来。
实例每次重启 `start_time` 必然变化 → `gen` 变化 → supervisor 重新注入一次；
注入的脚本最后写 `/workspace/.boot_id = <gen>`，下一轮读到相同值就跳过。

bootstrap 在**后台线程**里跑：`15s` 的轮询绝不被"等 Jupyter 就绪"卡住，
否则实例 12 秒前就被关了，你还在 sleep，白白多掉一个周期。

---

## 4. 数据零丢失的三层

| 层 | 工具 | 频率 | 恢复耗时 |
|---|---|---|---|
| 代码/配置/脚本 | `agent.py` → `git push` | 120s（SIGTERM 再抢一次） | 5–20s（浅克隆） |
| 数据/模型/ckpt | `rclone copy` → OSS/S3/B2 | 600s | 看你带宽 |
| 训练进度 | `train_resume_template.py` 原子落盘 | 每 200 step | 秒级，从 latest 续 |

第一次跑 `first_boot.sh` 会把 `pip download` 的 wheel 存到 `/workspace/wheels`；
把它一起同步到对象存储，之后 `pip install --no-index --find-links` 装依赖是秒级，
不用每次重启都去 PyPI 拉 torch_npu 那几百 MB。

---

## 5. 验证过什么

`tests/test_supervisor.py` 用一个假 AIHub（2 小时 TTL 缩成 12 秒，同样会"清盘"）
跑端到端：

```
START accepted #1 → OPEN → bootstrap → boot_id 写入
CLOSED (disk wiped, gen=1) → 1 秒内 START #2 → OPEN → bootstrap
CLOSED (disk wiped, gen=2) → 1 秒内 START #3 → OPEN → bootstrap
检测到关机 3 次，全部在下一轮被发现并拉起
RESULT: PASS
```

```bash
python3 tests/test_supervisor.py        # 42 秒跑完
python3 tests/mock_aihub.py             # 单独看假服务端日志
```

真实环境先用 `probe` 摸一遍规律（只观察不干预）：

```bash
python3 -m labctl.cli probe --interval 30 --duration 10800
```

它会记录每次 `closed → open` 的时长。如果发现明显短于 2 小时，说明还有"空闲回收"，
那就在容器里挂 `keepalive.js`（浏览器）或让 `agent.py` 的心跳更密。

---

## 6. 守护进程放哪

**A. WSL / 本机常开（推荐，最快）**

```bash
mkdir -p ~/.config/systemd/user
cp deploy/labctl.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now labctl
journalctl --user -u labctl -f
```

**B. cron（每 5 分钟一次，够用且零依赖）**

```cron
*/5 * * * * cd $HOME/gitcode-lab-keepalive && /usr/bin/python3 -m labctl.cli supervise --once >> state/cron.log 2>&1
```

**C. GitHub Actions 兜底**（本机不可能常开时）

`deploy/relaunch.yml` 拷到 `.github/workflows/`，加 Secret `GITCODE_COOKIES`。
代价：GitHub 定时任务最密 5 分钟且经常延迟，停机窗口会拉到 5–15 分钟。

---

## 7. 想更"无限"一点

1. **多 Space 轮换**：不同模型项目各建一个 Notebook，守护进程按 `space_id` 队列轮流拉起，
   单账号也能把墙钟时间铺满（`config.yaml` 里 `payload.space_id` 换着传）。
2. **多账号池**：`state/cookies.json` 换成目录，每个文件一份 Cookie，`enable_operation`
   返回不允许时切下一个。注意风控会看设备/IP，别在同一出口 IP 上高频轮换。
3. **把重活挪出去**：真正要求进程 100% 不断（长训练、常驻服务），Notebook 只当开发环境，
   训练丢给常驻机器或按量 GPU；这里只管"开发不掉线"。
4. **预热**：supervisor 检测到 `remaining < 5min` 就提前发一次新实例请求？不行——
   平台同一时间只允许一个实例。所以只能在关机后立刻抢，`poll_interval` 别大于 20s。

---

## 8. 排错

| 现象 | 原因 | 处理 |
|---|---|---|
| `登录态失效（302）` | Cookie 过期 / 换设备 | 重跑 `capture` |
| `业务错误 code=...` | 回放的 body 里带了过期字段（如旧 space_id） | 重新 capture 一次；或用 `start_payload.json` 手改 |
| `平台不允许激活` | 免费时长耗尽 / 资源紧张 | 看 `enable_operation` 返回的 message；换 Space 或等 |
| 一直 `starting` | NPU 资源排队 | 正常，`start_timeout` 默认 600s |
| `拿不到 Jupyter 地址` | detail 里没带 URL | capture 后再跑；或手填 `bootstrap.lab_base_url` + `token` |
| bootstrap 报 pip 错 | 镜像源/网络 | 用 wheel 缓存；或 `PIP_INDEX_URL` 换清华源 |
| `/workspace` 还是空的 | Jupyter 根不是 `/workspace` | 改 `bootstrap.marker`（试 `workspace/.boot_id`）|

## 9. 安全

`state/cookies.json` 等于账号凭证，`state/start_request.json` 里也可能带 token。
`.gitignore` 已经把 `state/` 排掉了，别手动 commit；GitHub Actions 用 Secret 注入。

---

## 10. 本机 VS Code / SSH 直连（不走平台 UI）

### 先分清两个产品

| | GitCode Notebook（你现在这个） | CANNLab dev space（`devenvc_*`） |
|---|---|---|
| 入口 | `gitcode.com/user/<u>/notebook/lab` | 题目详情页 → 云上开发环境 |
| SSH | **没有**原生 SSH | **有**，平台自动写 `~/.atomgitdevenv/.ssh/config` |
| 别名形态 | — | `devenvc_xxx.<32hex>.atomgit.0`，配 `ProxyCommand` 走本地 forwarder |
| 镜像/版本 | 固定 4 个 tag（cann9.2.1 / cann8.5 ×3） | 建环境时选规格 + **CANN 版本** + 框架镜像，还能"CANN 包升级" |
| 时长 | 2 小时硬 TTL，清盘 | NPU 4 小时未用回收，CPU 3 天未用回收 |

CANNLab 的连接方式弹窗就是三个：`Web IDE` / `SSH（本地终端）` / `Visual Studio Code（本地）`，
所以 `devenvc_*` 是**产品自带**的，不是野路子。

`devenvc_...atomgit.0` 那个别名是 **dev space 的网关**，靠本地
`forward-bootstrap/vscode/<hash>.cmd` 起一个 `127.0.0.1:47470` 的端口，再 `ProxyCommand` 转发进去。
网关按 dev space ID 路由，**Notebook 没有这套东西，也没法伪造出来**。

所以：要原生 `ssh devenvc_xxx` + 选 9.1.0，回 CANNLab 开 dev space；
要在 Notebook 上要 SSH，就用下面的反向隧道——两条路互不通用。

### 能不能直接 ssh 过去？

**不能。** 三个硬条件全都不满足：

| 条件 | 实际 |
|---|---|
| 公网 IP / 端口映射 | 没有。实例只在平台的反向代理后面，对外只有 `https://…gitcode.com` 的 443 |
| 容器里有 sshd | 没有。镜像是 jupyter 系，只跑 Jupyter Server（8888）和 Web IDE |
| 入站放行 | 平台不给你开端口，安全组也不在你的控制里 |

所以 `ssh root@<某个IP>` 这条路走不通。**但出站是通的**（`git clone` 能跑就是证明），
于是可以反过来：**容器主动往外打一条反向隧道**，你从隧道另一端登进来。

### 四条路线

| 方式 | 依赖 | 地址 | 适合 |
|---|---|---|---|
| `bore` | 一个静态二进制，零账号 | `bore.pub:<随机端口>`，每次重启变 | 立刻能用 |
| `pinggy` / `serveo` | 只要 ssh 客户端 | 随机域名:端口，60 分钟一断 | 临时调试 |
| 自建 VPS（frp 或 `ssh -R`） | 一台 ¥10/月 的小机器 | `vps:2222`，**永久固定** | 天天用 |
| `code-server` + cloudflared | 无 | `https://xxx.trycloudflare.com` | 想要完整 VS Code 但不想折腾 sshd |

### 最短路径（三条命令）

```bash
# ① 容器里（Jupyter Terminal）
bash /workspace/restore/remote_access.sh bore
# ② 本机：读地址 + 写 ~/.ssh/config
python3 -m labctl.cli ssh --repo https://oauth2:<TOKEN>@gitcode.com/meipork/labstate.git
# ③ 直接跑命令
ssh gitcode-lab 'npu-smi info'
```

`labctl ssh --watch 120` 常驻，每 2 分钟把最新端口写回 `~/.ssh/config`，
之后 `ssh gitcode-lab` 永远是通的，VS Code Remote-SSH 也一直指向这个别名。

### 容器侧：一条命令

```bash
# 在 Notebook 的 Terminal 里（root）
export SSH_PUBKEY='ssh-ed25519 AAAA... me@local'   # 你的本机公钥，免密用
bash /workspace/restore/remote_access.sh bore
# 输出：>>> 连接串: ssh -p 41234 root@bore.pub
```

它做了四件事：装 `openssh-server` → 写 `sshd_config.d/99-lab.conf`（2222 端口、仅公钥、
禁密码）→ 拉 `bore` 二进制 → 起隧道并把地址写进 `$REPO/.tunnel`。

`agent.py` 会把 `.tunnel` 一起 push。本机读地址：

```bash
python3 -m labctl.cli tunnel --repo https://oauth2:<TOKEN>@gitcode.com/meipork/labstate.git
```

输出直接是能粘的配置：

```
Host gitcode-lab
  HostName bore.pub
  Port 41234
  User root
  StrictHostKeyChecking no
  ServerAliveInterval 30
```

### 本机 VS Code

1. 装 **Remote - SSH** 扩展
2. `F1` → `Remote-SSH: Connect to Host` → `gitcode-lab`
3. 连上后 `File > Open Folder` → `/workspace/repo`

首次连接 VS Code 会往容器里下 `~/.vscode-server`（约 120MB）。磁盘每次重置都会重下，
把它挂进同步集合就免了：

```bash
# bootstrap.sh 里加一行
rclone copy "$RCLONE_REMOTE/vscode-server" /root/.vscode-server --quiet || true
# agent.py 的 --sync-dirs 里加 /root/.vscode-server
```

### 自动化：重启后隧道自动重建

`bootstrap.sh` 已经留了钩子，config 的 `bootstrap.command` 带上 `REMOTE_ACCESS` 即可：

```bash
BOOT_GEN='{gen}' REMOTE_ACCESS=bore GIT_REMOTE='...' bash /workspace/restore/bootstrap.sh
```

每次 2 小时重启后：实例起来 → bootstrap 恢复现场 → 隧道重连 → 新端口写进 `.tunnel` → push。
你本机只要 `labctl tunnel` 重新读一次端口（或写个 5 分钟跑一次的 cron 自动改 `~/.ssh/config`）。

### 不想装 sshd：code-server

```bash
bash /workspace/restore/remote_access.sh code-server
# 输出：https://random-words.trycloudflare.com
```

浏览器打开就是完整 VS Code（终端、扩展、Git 全都有），连 VS Code Server 下载都省了。
缺点是 `--auth none`，谁拿到 URL 谁能进；要加密码就 `--auth password` 并设 `PASSWORD` 环境变量。

### 连 sshd 都不想装：VS Code 直连远端 Jupyter

`state/lab_endpoint.json` 里的地址本身就能当"远端内核"用（浏览器能打开，VS Code 也能）：

1. VS Code 装 **Jupyter** 扩展
2. `F1` → `Jupyter: Specify Jupyter Server for Connections` → `Existing`
3. 粘 `https://<lab-host>/user/.../lab?token=<token>`
4. 本地写 `.ipynb`，内核跑在 NPU 机器上

限制：只能跑 notebook 内核，不能像 Remote-SSH 那样直接编辑远端文件系统。
要编辑远端文件就用 `sshfs`（隧道通了以后 `sshfs -p PORT root@bore.pub:/workspace ~/lab`）。

### 两个额度提醒

- 免费版**每月 1000 核时**（4 vCPU 规格 ≈ 250 小时/月），同时只能跑 1 个 Notebook；
  隧道开着不额外消耗，但实例开着就一直在扣。
- 免费文档里还写了"空闲 30 分钟自动停止"，所以 `keepalive.js` 的心跳别关。

---

## 11. 镜像自带 CANN 9.2.1，想用 9.1.0

先分清楚你说的"9.2.1"是哪一个：

| 层 | 看哪里 | 能不能换 |
|---|---|---|
| Notebook **镜像 tag** | 启动页的镜像下拉 / `labctl images` | 能，平台侧直接选 |
| 镜像里的 **CANN toolkit** | `/usr/local/Ascend/ascend-toolkit/latest/version.cfg` | 能，装第二份并列 |
| **驱动/固件** | `npu-smi info`、`/usr/local/Ascend/driver/version.info` | **不能**，在宿主机，容器没权限 |
| **torch_npu** | `python -c "import torch_npu; print(torch_npu.__version__)"` | 能，pip 换版本 |

### 路线 A：换镜像 —— 走不通

Notebook 镜像列表只有四个 tag（2026-11 实测）：

```
ubuntu22-cann9.2.1-python3.11-jupyter:v1.1.0-notebook
ubuntu22-cann8.5-python3.11-jupyter:v1.1.0-notebook
ubuntu22-cann8.5-python3.11-vllm-jupyter:v1.1.0-notebook
ubuntu22-cann8.5-python3.11-sglang-jupyter:v1.1.0-notebook
```

没有 `cann9.1.0`。CANN 版本可选（8.5.0/9.0.0/9.1.0）的是 **CANNLab dev space**，不是 Notebook。
`python3 -m labctl.cli images` 可以再确认一次；确认没有就只能走路线 B。

### 路线 B：容器内并列安装 9.1.0（镜像只有 9.2.1 时）

CANN 天生支持多版本共存，装在 `/usr/local/Ascend/ascend-toolkit/<version>/` 下，
`latest` 只是软链。**不要删系统那份**，删了 `torch_npu` 很可能直接 import 失败。

```bash
# 1) 下载安装包（华为 OBS 公共仓，免登录，实测可直接下）
mkdir -p /workspace/pkgs && cd /workspace/pkgs
curl -O https://ascend-repo.obs.cn-east-2.myhuaweicloud.com/CANN/CANN%209.1.0/Ascend-cann-toolkit_9.1.0_linux-x86_64.run   # 1.30 GB
curl -O https://ascend-repo.obs.cn-east-2.myhuaweicloud.com/CANN/CANN%209.1.0/Ascend-cann-nnal_9.1.0_linux-x86_64.run     # 573 MB，可选
ls -lh /workspace/pkgs/

# 2) 静默安装（不覆盖 9.2.1）
bash /workspace/restore/cann_version.sh install /workspace/pkgs

# 3) 当前 shell 切过去（会先剥掉上一份的 LD_LIBRARY_PATH/OPP，再 source）
source <(bash /workspace/restore/cann_version.sh env 9.1.0)

# 4) 让写死 /usr/local/Ascend/ascend-toolkit/latest 的脚本也跟着走
bash /workspace/restore/cann_version.sh latest 9.1.0
```

`cann_version.sh` 的四个动作：

```bash
bash cann_version.sh list                 # 装了哪些 + 驱动 + torch_npu 版本
source <(bash cann_version.sh env 9.1.0)  # 切当前 shell
bash cann_version.sh pack 9.1.0           # 打 tar.zst 到 /workspace/opt（约 1.5–2GB）
bash cann_version.sh restore              # 重启后 30 秒解回来
```

**盘每 2 小时清一次，所以第 4 步必须接进 bootstrap**（已经接好了，config 里给 `CANN_VERSION` 就行）：

```bash
BOOT_GEN='{gen}' CANN_VERSION=9.1.0 GIT_REMOTE='...' bash /workspace/restore/bootstrap.sh
```

bootstrap 会 `restore` → 生成 `/workspace/restore/env.sh` → 长任务启动前 `source` 它。

> 算子二进制包（`Ascend-cann-kernels-910b_9.1.0_*.run`）不在这个公共路径上。
> 如果只是编译对齐，toolkit 够了；真要 9.1.0 的 opp，最快的办法是在 CANNLab 开一个
> 9.1.0 的 dev space，把 `/home/developer/Ascend/cann-9.1.0` 打包（约 2–3GB）传回来，
> `cann_version.sh restore` 直接解压，比装 run 包还快。

### 路线 C：只换算子包，不换 toolkit

如果只是评测要求 9.1.0 编出来的算子二进制，可以保留 9.2.1 的编译器，把 9.1.0 的
`custom_opp_*.run` 装到 `vendors/` 下，用 `ASCEND_CUSTOM_OPP_PATH` 指过去：

```bash
./custom_opp_linux-x86_64.run --install-path=/workspace/opp-910
export ASCEND_CUSTOM_OPP_PATH=/workspace/opp-910/vendors/customize
```

但**编译期**的头文件/接口差异救不了（比如 9.2.1 里没有 `aclnn_rotate_quant_v2.h` 这类情况），
要对齐接口还是得用 9.1.0 的 toolkit 编译。

### 版本配套（别只换一半）

| 组件 | 规则 |
|---|---|
| toolkit ↔ kernels | 必须同版本号，9.1.0 的 toolkit 配 9.1.0 的 kernels 包 |
| toolkit ↔ torch_npu | 按官方兼容表；换完 toolkit 立刻 `pip install torch-npu==<对应版本>`，否则报 `libascend_hal.so` / `_C` 符号错 |
| toolkit ↔ driver | 驱动向后兼容，9.1.0 跑在 9.2.1 的驱动上通常没问题；反过来（新 toolkit + 老驱动）才容易挂 |
| toolkit ↔ 编译器 | `ascendc`/`msopgen` 跟着 toolkit 走，`which ascendc` 要在新版本目录下 |

### 验证

```bash
cat /usr/local/Ascend/ascend-toolkit/latest/version.cfg
echo $ASCEND_HOME_PATH $ASCEND_OPP_PATH
python -c "import torch, torch_npu; print(torch.__version__, torch_npu.__version__, torch.npu.is_available())"
npu-smi info | head -12
# 编译冒烟：随便找个算子工程
bash build.sh --pkg --soc=ascend910b --ops=add -j8
```

### 四个坑

1. **两份环境变量串味**：只 `source` 新的没用，旧的 `LD_LIBRARY_PATH` 还在最前面，
   加载到的还是 9.2.1 的 `libascendcl.so`。`cann_version.sh env` 已经做了剥离，别手抄 export。
2. **删旧版本**：`torch_npu` 按 soname 找库，删了 9.2.1 而 torch_npu 又是给它编的，直接崩。
3. **装到 `/usr/local` 需要 root**：这些镜像一般就是 root；不是的话装到 `/workspace/opt/ascend` 并改 `ASCEND_ROOT`。
4. **安装包 3–4GB**：别每次重启都装，`pack` 成 tar.zst 放 OSS，`restore` 解压 30 秒。
