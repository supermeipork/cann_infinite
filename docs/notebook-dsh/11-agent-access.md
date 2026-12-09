# 11 · 原生 SSH 与「给别的 AI 调用」

两个独立入口，都跑在同一个 Cloudflare 命名隧道上。

```
dsh.zhongmengdong.tech   → 3090  dsh web（人用）
nb.zhongmengdong.tech    → 7681  ttyd  Web 终端（浏览器）
api.zhongmengdong.tech   → 7788  agent-api（程序/AI 用，HTTP+JSON）
ssh.zhongmengdong.tech   → 2222  sshd-paramiko（原生 ssh 协议）
```

---

## 一、原生 SSH

### 为什么不是 openssh-server

容器镜像的 apt 源里没有该包：

```
$ sudo apt-get install -y openssh-server
E: Package 'openssh-server' has no installation candidate
```

Alpine 的 `dropbear` 是 musl 动态链接，追下去要 `libz.so.1` + `libutmps.so.0.1` + musl loader
一整串（实测仍报 `Error relocating: deflateEnd symbol not found`），维护成本高。

**最终方案：paramiko 写一个 SSH 服务器**（`bin/sshd-paramiko.py`，约 180 行）。

- 纯 Python，无系统依赖，装进现有 `/opt/venv`
- 支持密码认证、`exec` 通道、交互式 PTY（`vim`/`top` 可用）
- host key 自动生成在 `~/.dshweb/ssh_host_rsa_key`，随快照保留（客户端不会每次告警换 key）

### 客户端配置

隧道是**出站**的，所以公网 SSH 需要客户端做一次 TCP 转发（免费、一次性）：

```bash
# 1. 装一次 cloudflared（各平台都有二进制）
# 2. 写进 ~/.ssh/config
Host nb
  HostName ssh.zhongmengdong.tech
  User atom
  ProxyCommand cloudflared access ssh --hostname %h
  ServerAliveInterval 30
```

然后：

```bash
ssh nb 'uname -a'          # 非交互式命令
ssh nb                     # 交互式 shell
```

实测输出：

```
NATIVE_SSH_OK
atomgit
aarch64
```

### 备选：不装 cloudflared

```bash
# 客户端跑一个本地监听，再用普通 ssh 连本地端口
cloudflared access tcp --hostname ssh.zhongmengdong.tech --url 127.0.0.1:2222
ssh -p 2222 atom@127.0.0.1
```

### 凭据

| 项 | 位置（容器内） |
|---|---|
| 用户名 | `atom` |
| 密码 | `atom`（`~/.dshweb/ssh-pass`；清空该文件即免密） |
| host key | `~/.dshweb/ssh_host_rsa_key` |

三者都会随快照恢复（`state_sync.sh restore`）。

---

## 二、给别的 AI / 程序调用（HTTP API）

SSH 对 AI 不方便（要交互、要装客户端）。所以另开一个 **JSON API**：

```bash
BASE=https://api.zhongmengdong.tech
# 无鉴权，直接调用
```

| 端点 | 方法 | 作用 |
|---|---|---|
| `/health` | GET | 存活探测 |
| `/exec` | POST | 执行命令 `{cmd, cwd?, timeout?}` → `{rc, stdout, stderr, ms}` |
| `/write` | POST | 写文件 `{path, content_b64, mode?}` |
| `/read` | GET | 读文件 `?path=&max_bytes=` → base64 |
| `/list` | GET | 列目录 `?path=` |

### 示例

```bash
curl -s $BASE/exec \
  -H 'Content-Type: application/json' \
  -d '{"cmd":"uname -m; ls ~/work | head"}'
```

```json
{"ok": true, "rc": 0, "stdout": "aarch64\n...", "stderr": "", "truncated": false, "ms": 113}
```

写文件（Python 侧）：

```python
import base64, requests
requests.post(f"{BASE}/write",
  headers={"Authorization": f"Bearer {TOKEN}"},
  json={"path": "~/work/a.py",
        "content_b64": base64.b64encode(b"print('hi')").decode()})
```

### 设计取舍

- **只有 4 个动作**：执行 / 读 / 写 / 列目录。够 AI 干活，攻击面小。
- **超时 + 输出截断**：单次最多返回 200KB，命令默认 120s 超时，防打爆内存。
- **不暴露 shell 会话**：每次调用独立 `bash -lc`，无状态，适合 AI 反复调用。
- **只在隧道内**：8080 级别端口不直接对公网开放，全部经命名隧道。

---

## 三、四种入口怎么选

| 场景 | 用哪个 |
|---|---|
| 你自己敲命令、跑 vim | Web 终端 `nb.`（零安装）或 SSH `ssh nb` |
| 另一个 AI 批量执行/读写文件 | HTTP API `api.` |
| 需要 scp/sftp/端口转发 | 当前不支持（sshd-paramiko 未实现），用 API 的 /read /write 代替 |
| 只在局域网/本机调 | `labctl exec`（走 Jupyter 内核通道） |

---

## 四、安全提示

- `api-token` / `ssh-pass` 存在容器内 `~/.dshweb/`，**不会进 Git 仓库**（仓库是公开的）
- 密码是 basic/明文口令，靠 HTTPS 与隧道保护；建议用长随机串
- 终端即容器本体，`rm -rf` 会生效

---

## 五、性能实测（2026-12-09）

| 场景 | 延迟 | 说明 |
|---|---|---|
| API 首次调用（新建 TLS） | **1.05 s** | 含 TCP+TLS 握手 |
| API keep-alive 复用 | **0.45 s** | 推荐：AI 侧用 `requests.Session` |
| 容器内执行耗时 | **1~2 ms** | 已从 115ms 优化：`bash -c` → `bash -lc` |
| 并发 10 请求 | 总 1.13 s | 服务端可并发，瓶颈在隧道往返 |

关键优化：
```python
# 之前：bash -lc 会加载 login profile，115ms
# 现在：bash -c 只有 2ms
subprocess.run(["/bin/bash", "-c", cmd])
```
需要 profile 环境时传 `{"cmd": ..., "login": true}`。

网络那 ~450ms 是「中国 → Cloudflare 边缘 → 隧道 → 容器」的固有往返，除非上 Cloudflare Argo Smart Routing（付费）或自建国内中转。

---

## 六、SSH 与 API 的延迟对比（实测 2026-12-09）

| 场景 | SSH（paramiko） | HTTP API |
|---|---|---|
| 新建连接 + 1 条命令 | **3.8 s** | **1.05 s** |
| 复用连接，单条命令 | **0.98 s** | **0.52 s** |

结论：**AI 调用一律走 API，不要走 SSH。**

原因（为什么 SSH 慢 2 倍）：

1. SSH 握手要做密钥交换（curve25519 + 对称加密协商），paramiko 是**纯 Python 实现**，比 OpenSSL 慢一个量级；
2. 每个 session channel 有额外窗口/流控开销；
3. 隧道那段往返（约 450ms）两边一样。

### 对 AI 的实际影响

| AI 的使用方式 | 用 SSH 的代价 | 建议 |
|---|---|---|
| 一次调用跑一条命令 | 3.8s/次（每次新建） | ❌ 用 API，1.05s |
| 一次调用跑一条命令（保持连接） | 0.98s/次 | ⚠️ 可用但慢一倍 |
| 连续跑 20 条命令 | 20 × 0.98 = 19.6s | ❌ 用 API 10.4s；或合成一条脚本 |
| 读文件 / 写文件 | 同上 + 传输开销 | ✅ 用 API 的 /read /write |
| 人工敲命令、跑 vim | 0.98s 无感 | ✅ SSH 合适 |

### 已修复的缺陷

早期 sshd 实现**每条连接只处理一个 session 就断开**，客户端复用连接时会 `EOFError`。
现已支持同一 transport 上多 channel（每个 channel 独立线程），复用连接可用。

### 进一步提速的空间

| 手段 | 收益 | 代价 |
|---|---|---|
| AI 侧用 `requests.Session()` | 1.05s → 0.52s | 一行代码 |
| 把多条命令合成一条 `bash -c 'a; b; c'` | N 次往返 → 1 次 | 需自己拼命令 |
| Cloudflare Argo Smart Routing | 边缘选路优化 | 付费 |
| 自建国内中转机 | 隧道往返从 450ms 降到 <50ms | 需一台服务器 |

---

## 七、HTTP 的边界与「有状态会话」

### 先说结论：无状态 `/exec` 覆盖 AI 的绝大部分需求

实测（2026-12-09）：

| 能力 | `/exec` | 说明 |
|---|---|---|
| 跑任意 shell 命令 | ✅ | `bash -c` |
| 长命令（分钟级） | ✅ | `timeout` 参数 |
| 后台进程 | ✅ | `setsid nohup ... &` 后查 `pgrep` |
| 多行脚本 / heredoc | ✅ | 直接写进 cmd |
| 读写文件 | ✅ | `/read` `/write` |
| **cd / export 保持** | ❌ | 每次都是新 shell |
| **交互式程序**（REPL、需要逐行喂输入） | ❌ | 没有 PTY |

前 5 项覆盖 AI 90%+ 的活：读代码、改代码、编译、跑测试、git、grep。

### 补上剩下的 10%：`/session` 有状态会话

用 PTY 维持一个长驻 bash，通过 HTTP 逐条发送命令：

```bash
SID=$(curl -s -X POST $BASE/session -d '{}' | jq -r .session_id)

curl -s -X POST $BASE/session/$SID/send -d '{"input":"cd /tmp"}'
curl -s -X POST $BASE/session/$SID/send -d '{"input":"pwd"}'        # → /tmp
curl -s -X POST $BASE/session/$SID/send -d '{"input":"export FOO=bar"}'
curl -s -X POST $BASE/session/$SID/send -d '{"input":"echo $FOO"}'  # → bar
curl -s -X POST $BASE/session/$SID/send -d '{"input":"python3"}'    # 进 REPL
curl -s -X POST $BASE/session/$SID/send -d '{"input":"print(6*7)"}' # → 42
curl -s -X DELETE $BASE/session/$SID
```

实测输出：

```
cd /tmp && pwd      → /tmp
pwd                 → /tmp          ← 状态保持
export FOO=bar
echo $FOO           → bar           ← 状态保持
python3             → REPL 提示符
print(6*7)          → 42            ← 交互式可用
```

延迟：**0.85 ~ 1.2 s/条**（含 0.35s 静默判定的等待）。

### 三种方式的选择

| 需求 | 用哪个 | 延迟 |
|---|---|---|
| 一次性命令、批处理 | `/exec` | 0.52 s |
| 需要 cd/变量保持、REPL、需要 PTY 的程序 | `/session` | ~0.9 s |
| 人肉交互、vim/top | SSH 或 Web 终端 | ~0.98 s |

### 实现要点

- 每个会话是独立 `bash -l` + `pty.openpty()`，`setsid` + `TIOCSCTTY` 保证 `tty` 可用
- 后台线程持续读 master fd，追加到缓冲
- `/send` 写入后**等「静默 0.35 秒」**判定命令结束，返回这一轮的增量输出
- 会话用 `session_id` 索引，`DELETE` 时 `killpg(SIGHUP)` 回收

---

## 八、SSH 延迟的本质与最优用法

结论：**SSH 完全可用，但延迟 ≈ 往返次数 × 450ms**，所以用法决定体验。

### 8.1 延迟拆解（实测）

```
单次往返（中国 → Cloudflare 边缘 → 隧道 → 容器）    ≈ 450 ms
```

| 环节 | 往返次数 | 实测耗时 |
|---|---|---|
| TCP 建连到本地 relay | 0 | 0.002 s |
| SSH KEX（密钥交换） | 3~4 | 1.95 ~ 2.38 s |
| 认证 | 2 | 0.83 ~ 1.19 s |
| **新建连接合计** | 5~6 | **2.8 ~ 3.6 s** |
| 单条命令（复用连接） | 2 | **0.95 s** |

后量子 KEX `mlkem768x25519` 在 paramiko（纯 Python）下比 `curve25519-sha256` 多约 0.4 s，
已在服务端排除（`opts.kex` 过滤掉 `mlkem*`），客户端可用
`KexAlgorithms curve25519-sha256` 进一步强制。

### 8.2 必配：连接复用（ControlMaster）

```sshconfig
Host nb
  HostName ssh.zhongmengdong.tech
  User atom
  ProxyCommand cloudflared access ssh --hostname %h
  ControlMaster auto
  ControlPath ~/.ssh/cm-%r@%h-%p
  ControlPersist 30m
  KexAlgorithms curve25519-sha256
```

实测对比：

| 方式 | 单条命令 |
|---|---|
| 不复用（每次新建） | **4.3 s** |
| **复用（ControlMaster）** | **0.95 s**（快 4.5 倍） |

### 8.3 更关键：合并命令

| 做法 | 总耗时 |
|---|---|
| 10 次独立 `ssh nb 'cmd'` | 9.5 s |
| **1 次 `ssh nb 'cmd1; cmd2; ... cmd10'`** | **0.95 s** |
| HTTP API 10 次（复用） | 5.3 s |

> **一条命令里做完所有事，延迟只算一次往返。**
> 这是 SSH 跑赢 API 的唯一场景：批量操作（10 条命令 0.95s vs 5.3s）。

### 8.4 结论表

| 场景 | 最优选择 | 延迟 |
|---|---|---|
| 交互式操作、vim/top、REPL | `ssh nb`（ControlMaster） | 0.95 s/条，无感 |
| 批量脚本（一次跑很多命令） | `ssh nb 'cmd1; cmd2; ...'` | **0.95 s 总计** |
| AI 单条命令、需要结构化返回 | HTTP `/exec` | 0.52 s |
| AI 需要 cd/env 保持 | HTTP `/session` 或 `ssh nb` | 0.9 s |

### 8.5 想再快只能改物理路径

| 手段 | 效果 | 代价 |
|---|---|---|
| Cloudflare Argo Smart Routing | 边缘选路优化（约 -100ms） | 付费 |
| 自建国内中转机 | 450ms → <50ms（握手 0.3s，命令 0.1s） | 一台服务器 |
| 直接在内网跑 | 无隧道 | 需公网 IP |

---

## 九、SSH 提速与稳定化（最终形态）

### 9.1 三个层次的加速

| 层次 | 手段 | 效果 |
|---|---|---|
| **握手** | 排除后量子 KEX、ed25519 host key | 3.6s → 2.8s |
| **连接** | `ControlMaster`（复用） | **4.3s → 0.97s/条** |
| **并发** | 同一连接多 channel（多线程） | **10 条 1.5s（串行 9.7s）** |

实测（经 ControlMaster）：

```
单条            0.97 s
并发 10 个      1.25 s
同一连接 50 channel 3.35 s
```

**结论：SSH 的延迟 = 往返次数 × 450ms。**
- 串行 N 条 = N × 0.97s
- **并发 N 条 ≈ 1.5s（往返被并行化）**

### 9.2 服务端已做的稳定化

| 项 | 值 | 作用 |
|---|---|---|
| `transport.set_keepalive(15)` | 15 s | 隧道抖动时不至于被判死 |
| `TCP_NODELAY` | 开 | 关掉 Nagle，交互式小包不攒 |
| ed25519 host key | 387 B | 签名快、体积小、客户端不告警 |
| 多 channel 支持 | 每 channel 独立线程 | 并发、ControlMaster 复用都能用 |
| 密码空 = 免密 | `check_auth_none` | 可选 |

### 9.3 客户端（WSL）已做的稳定化

relay 从"手动 nohup"改成 **systemd 用户服务**：

```ini
~/.config/systemd/user/cf-ssh-relay.service
[Service]
ExecStart=/home/meipo/.local/bin/cloudflared access tcp   --hostname ssh.zhongmengdong.tech --url 127.0.0.1:22222
Restart=always
RestartSec=3
```

好处：
- 开机自启（`enable`）
- 进程挂了 3 秒自动重启
- 不用再手动 `nohup`

### 9.4 完整的 ssh 配置（已写入 ~/.ssh/config）

```sshconfig
Host nb
  HostName ssh.zhongmengdong.tech
  User atom
  ProxyCommand /home/meipo/.local/bin/cloudflared access ssh --hostname %h
  StrictHostKeyChecking accept-new
  ServerAliveInterval 30
  ServerAliveCountMax 3
  ControlMaster auto
  ControlPath ~/.ssh/cm-%r@%h-%p
  ControlPersist 30m
  KexAlgorithms curve25519-sha256,curve25519-sha256@libssh.org
```

### 9.5 用法建议（按延迟排序）

| 用法 | 耗时 |
|---|---|
| `ssh nb 'cmd1; cmd2; ... cmd20'`（一次往返） | **0.97 s 总计** |
| 并发：`for i in ...; do ssh nb ... & done; wait` | **1.25 s 总计** |
| 串行 20 条 | 19.4 s |

> 12 字口诀：**要么合并，要么并发，别串行。**

### 9.6 还能更快的只有物理路径

| 手段 | 预期 | 代价 |
|---|---|---|
| 自建国内中转机（`ssh -R` 反连） | 450ms → <50ms，命令 0.1s 级 | 一台服务器 |
| Cloudflare Argo Smart Routing | -100ms | 付费 |

---

## 十、其他机器（含局域网）如何连

### 10.1 三种路径

| 从哪台机器连 | 方式 | 需要什么 |
|---|---|---|
| **本机 WSL**（192.168.141.128） | `Host nb` + ProxyCommand | 已配好 ✅ |
| **任意能上网的机器**（含 192.168.1.122） | 该机装 cloudflared + 同样配置 | 一个 20~40MB 二进制 |
| **局域网内、不想装任何东西** | 连本机 relay 的 TCP 端口 | 本机 relay + 端口转发 |

### 10.2 在 192.168.1.122 上直接用（推荐）

```bash
# 1) 看架构
uname -m
#   x86_64  → cloudflared-linux-amd64
#   aarch64 → cloudflared-linux-arm64

# 2) 装 cloudflared
mkdir -p ~/.local/bin
curl -fsSL -o ~/.local/bin/cloudflared \
  https://ghfast.top/https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
chmod +x ~/.local/bin/cloudflared
~/.local/bin/cloudflared --version

# 3) 写 ~/.ssh/config（内容与本机一致，只改 ProxyCommand 路径）
cat >> ~/.ssh/config <<'CFG'
Host nb
  HostName ssh.zhongmengdong.tech
  User atom
  ProxyCommand /home/<你的用户名>/.local/bin/cloudflared access ssh --hostname %h
  StrictHostKeyChecking accept-new
  ServerAliveInterval 30
  ServerAliveCountMax 3
  ControlMaster auto
  ControlPath ~/.ssh/cm-%r@%h-%p
  ControlPersist 30m
  KexAlgorithms curve25519-sha256
CFG

# 4) 连
ssh nb        # 密码 atom
```

> 换机器只需要改 `ProxyCommand` 的路径，其余一行都不用动 —— 因为隧道认的是域名，不认来源 IP。

### 10.3 局域网内零安装（连本机 relay）

本机已开两个 relay（systemd 用户服务，开机自启）：

| 服务 | 监听 | 用途 |
|---|---|---|
| `cf-ssh-relay` | 127.0.0.1:22222 | 给 ProxyCommand 用 |
| `cf-lan-relay` | **0.0.0.0:2222** | 给局域网其他机器直连 |

客户端只需：

```bash
ssh -p 2222 atom@192.168.141.128     # 密码 atom
```

如果目标机是 Windows（WSL 端口默认不对外），在 Windows 管理员 PowerShell 里加一条转发：

```powershell
netsh interface portproxy add v4tov4 listenport=2222 listenaddress=0.0.0.0 `
  connectport=2222 connectaddress=192.168.141.128
netsh advfirewall firewall add rule name="wsl-ssh-2222" dir=in action=allow protocol=TCP localport=2222
```

之后局域网任意机器：`ssh -p 2222 atom@192.168.1.122`

### 10.4 顺带：把 192.168.1.122 当国内中转（延迟可降到 0.1s 级）

如果该机器**有公网 IP**（或能被外网访问），可以让容器主动反连：

```bash
# 在 192.168.1.122 上
ssh -R 0.0.0.0:2223:127.0.0.1:2222 atom@<容器可达的跳板>
```

这属于进阶用法，需要中转机常开。当前 450ms 的往返是 Cloudflare 边缘的地理距离决定的。

### 10.5 已配置的第二台机器：Orange Pi AI Pro（192.168.1.122）

2026-12-09 已实际配置完成：

| 项 | 值 |
|---|---|
| 机器 | `orangepiaipro-20t`（aarch64，Orange Pi AI Pro 20T） |
| 登录 | `ssh -i ~/.ssh/id_rsa HwHiAiUser@192.168.1.122` |
| cloudflared | `~/.local/bin/cloudflared`（37,846,263 B，v2026.12.0） |
| 配置文件 | `~/.ssh/config` 内的 `Host nb` |
| 实测 | `ssh nb` → `ORANGE_OK / atomgit / aarch64` ✅ |
| 延迟 | **1.16 s**/条（WSL 是 0.99 s） |

**注意**：Orange Pi 上是较老的 OpenSSH，不支持 `curve25519-sha256`（不带后缀），
必须写成：

```sshconfig
KexAlgorithms curve25519-sha256@libssh.org,ecdh-sha2-nistp256,diffie-hellman-group14-sha256
```

否则报：
```
Unable to negotiate ... no matching key exchange method found
```

**传二进制比下载快 100 倍**：Orange Pi 直接下载 cloudflared 只有 ~50KB/s（118s 只下了 6MB / 37MB），
从 WSL 局域网 `scp` 过去秒级完成。以后装任何大文件都走局域网传。
