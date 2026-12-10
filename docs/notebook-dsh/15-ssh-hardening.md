# 15 · SSH 稳定性重构（paramiko → OpenSSH）

## 1. 问题陈述

`ssh nb` 反复出现 `bad handshake` / `Connection closed`，修了 10 次仍不稳定。
用户判断："重启脚本问题很大，多重防护没做好"——判断正确。

## 2. 根因分层（五个独立缺陷叠加）

### 缺陷 1 · 代码更新不生效（最致命）

```
/opt/atomgit  →  PVC 挂载，重启不清空
ensure_repo() →  if [ ! -x bin/dshstack.sh ]   ← 已存在就跳过
```

**结果**：slim 包更新了，容器里跑的还是 PVC 上的旧代码。
**我改了 10 次代码，运行中的进程一次都没更新过。**

修法：加 `VERSION` 文件比对，不一致就 `rm -rf` 重解。

```bash
want=$(tar -xzOf "$pkg" ./VERSION | head -1)
have=$([ -f "$d/VERSION" ] && head -1 "$d/VERSION")
[ "$want" = "$have" ] || { rm -rf "$d"; tar xzf "$pkg" -C "$d"; }
```

### 缺陷 2 · pkill 杀掉执行者自己

```bash
pkill -f sshd-paramiko      # shell 命令行含该字符串 → 自己也被杀
```

实测 `rc=-15`（SIGTERM）。`pkill -f '[s]shd'` 技巧**在此场景无效**——
因为 pkill 是在同一 shell 进程内执行，该进程的命令行包含脚本全文。

修法：**pidfile 精确 kill**。

```bash
[ -f "$STATE/sshd.pid" ] && kill -9 "$(cat "$STATE/sshd.pid")"
```

### 缺陷 3 · paramiko 会丢 listen socket

现象：进程活着（有心跳）、日志打过 `listening`，但：

```
/proc/net/tcp  →  state=06 (TIME_WAIT)，没有 0A (LISTEN)
pgrep          →  进程在
connect        →  connection refused
```

尝试过的修法（全部无效）：
- 忽略 SIGPIPE
- 异常隔离（try/except 包住 handle）
- accept 加 timeout
- 换 `select.select` 等待
- 每个连接 fork 子进程（**反而破坏父进程 listen socket**）
- 每个连接 spawn subprocess
- banner 预读拦截（**消费了数据，导致 paramiko 读不到**）

**结论：paramiko 纯 Python 实现在 Cloudflare 隧道 + 高并发场景下不可用。**

### 缺陷 4 · 隧道与 sshd 强耦合

`SSH_ONLY` 分支最初只起 sshd、不起隧道 → 一定 `bad handshake`。
`cfstate/`（凭据）、`tunnel/cloudflared`（二进制）任一缺失 → 隧道起不来。

### 缺陷 5 · 客户端用户名不匹配

容器里 sshd 用户是 `atomgit`，两个客户端的 `~/.ssh/config` 写的是 `User atom`
→ `Permission denied (none,password)`。

## 3. 最终方案：系统 OpenSSH

```bash
sudo apt-get install -y openssh-server     # 首次约 40s
```

**质变**：连测 10 次 10/10（本机 + 192.168.1.3 各 10/10）。

### 3.1 配置

```sshconfig
Port 2222
ListenAddress 0.0.0.0
HostKey /opt/atomgit/.dshweb/ssh_host_ed25519_key
PasswordAuthentication yes
PermitRootLogin no
UsePAM yes
PidFile /opt/atomgit/.dshweb/sshd.pid
ClientAliveInterval 30
ClientAliveCountMax 3
Subsystem sftp internal-sftp
```

### 3.2 关键前置

```bash
sudo mkdir -p /run/sshd && sudo chmod 755 /run/sshd
# 缺这个会报 "Missing privilege separation directory: /run/sshd"
```

### 3.3 运行时缓存（躲开 apt）

`overlay` 每次重启清空，`/usr/sbin/sshd` 会丢。把运行时打包到 PVC：

```bash
tar -C / -czf /opt/atomgit/sshd_rt/sshd_rt.tgz \
  usr/sbin/sshd \
  $(ldd /usr/sbin/sshd | awk '/=>/{print $3}' | sed 's|^/||') \
  etc/pam.d/{sshd,common-auth,common-account,common-password,common-session} \
  lib/x86_64-linux-gnu/security
```

2.9 MB。恢复只需 `tar -C / -xzf`，**约 3 秒**，不依赖网络。

首次 apt 装成功后会自动打包缓存。

## 4. 三层健康检查

```bash
P=$(pgrep -c -f '[s]shd-paramiko')                      # 1. 进程
L=$(awk '$4=="0A"' /proc/net/tcp | grep -c :08AE)       # 2. LISTEN
B=$(head -c 20 <&3 | grep -c SSH-)                      # 3. 真握手
```

**任何一层失败就强制重启**。只看进程存在是不够的（缺陷 3 就是这样漏掉的）。

## 5. 客户端设置

```sshconfig
Host nb
  HostName ssh.zhongmengdong.tech
  User atomgit                       # ← 不是 atom
  ProxyCommand cloudflared access ssh --hostname %h
  ServerAliveInterval 30
  ServerAliveCountMax 3
  ControlPersist 5m                  # 太长会在实例重建后拿死 socket
```

密码：`atom`（由 `~/.dshweb/ssh-pass` 决定，可在 PVC 上改）

## 6. 恢复时间

| 阶段 | 耗时 |
|---|---|
| 平台 open → Jupyter kernel 可用 | 60~90 s |
| 推 slim 3.1MB + 凭据 | ~8 s |
| 解压 + 恢复 sshd 运行时（PVC）| ~3 s |
| 起 sshd | ~2 s |
| **合计** | **75~105 s** |

## 7. 关于 192.168.1.3 的 DNS

该机解析 `ssh.zhongmengdong.tech` → `198.18.1.124`（代理 fake-ip 段）。
**实测不影响**：cloudflared 经代理仍能建立隧道，问题实际是用户名不匹配。

## 8. 遗留

- `sshd-paramiko.py` 保留在仓库但**不再使用**（仅作历史参考）
- 若将来需要免密登录，把公钥写进 `~/.ssh/authorized_keys` 即可（OpenSSH 原生支持）

---

## 9. 追加发现（20:20 之后）

### 缺陷 6 · 自愈每 2 分钟无条件重启

```python
if st == 1 and now - self._last_stack_check > 120:
    self._ensure_stack(raw)      # 不管健不健康，一律重跑
```

`start_sshd` 内部又先 `kill` 旧进程 → 每 2 分钟把好好的 sshd 杀掉一次。
**表面看"服务一直在重启"，实际是自愈机制自己在搞破坏。**

修法（两处）：

**a) supervisor 先做健康检查，全过就 return**

```
SSH_ONLY 健康: proc=1 listen=1 banner=1 tunnel=1
SSH_ONLY 全部健康，跳过自愈
```

**b) start_sshd 幂等**

```bash
if alive_port 2222 && pgrep -f '[s]shd -f' >/dev/null; then
  log "sshd 已在运行，跳过重启"; return 0
fi
```

### 缺陷 7 · `ensure_repo` 只在文件缺失时解压

即使加了 VERSION 比对，supervisor 的 SSH_ONLY 分支仍直接 `tar xzf` 覆盖到已有目录，
不删除旧文件、不校验版本。现已改为调用 `dshstack.sh ensure_repo`（内部比对 VERSION，
不一致就 `rm -rf` 重解），并保留裸 tar 作为兜底。

### 缺陷 8 · 残留的旧 watchdog 抢端口

早前 `dshstack.sh start` 起的 watchdog（旧代码）一直循环调用 paramiko 版 sshd，
与新的 OpenSSH 抢 2222：

```
OSError: [Errno 98] Address already in use
  File "sshd-paramiko.py", line 369, in main
```

修法：SSH_ONLY 模式**不启动 watchdog**（由 supervisor 统一调度），
并在 `start_sshd` 里按脚本路径精确清理 paramiko 残留（排除 `$$` 和 `$PPID`）。

## 10. 最终验证

| 客户端 | 结果 |
|---|---|
| WSL 本机（Linux cloudflared 2026.11.2） | **5/5** |
| 192.168.1.3（Windows cloudflared.exe 2026.12.0） | **10/10** |

健康检查输出：

```
proc=1 listen=1 banner=1 tunnel=1 → 跳过自愈
```

## 11. 教训总结

| 教训 | 具体 |
|---|---|
| **验证必须走真实路径** | 我反复在容器里手动 cp + 手动测，测的是临时文件；重启后从包解压，全部还原 |
| **部署要有版本戳** | 没有 VERSION 比对，PVC 上的旧代码永远不会被更新 |
| **守护进程必须"先查后修"** | 无条件重启会造成"服务一直不稳"的假象 |
| **不要用 pkill -f** | 执行脚本自身也在匹配范围内，`rc=-15` 是经典症状 |
| **三层健康检查缺一不可** | 进程存在 ≠ 端口监听 ≠ 能握手 |
| **纯 Python sshd 不可用于生产** | paramiko 在高并发/隧道场景下会丢 listen socket，无法通过补丁根治 |

---

## 12. 缺陷 9 · `/dev/tcp` 在 dash 下是假阴性

`k.shell()` 用的是 `/bin/sh -c`，在 Ubuntu 上是 **dash**，**不支持 `/dev/tcp`**。

```bash
(exec 3<>/dev/tcp/127.0.0.1/2222) && echo UP || echo DOWN
# dash 下永远输出 DOWN，但端口其实是通的
```

这导致：
- 健康检查误判"不健康" → 触发不必要的重启
- 我也被这个假阴性误导，以为 sshd 挂了

修法：健康检查一律用 python socket，并**真的读 banner**：

```python
s = socket.socket(); s.settimeout(4)
ok = s.connect_ex(('127.0.0.1', 2222)) == 0
d = s.recv(64) if ok else b''
print(1 if d.startswith(b'SSH-') else 0)
```

正确的健康输出：

```
proc=1 listen=1 banner=1 tunnel=1
2222: UP | banner: b'SSH-2.0-OpenSSH_8.9p'
```

## 13. 缺陷 10 · 健康就永不更新代码

修好健康检查后出现新问题：**一直健康 → 跳过自愈 → 永远不部署新代码**。

修法：健康检查里**同时比对版本**，版本落后就强制部署：

```
SSH_ONLY 健康: proc=1 listen=1 banner=1 tunnel=1
SSH_ONLY 版本落后 (2026-12-10-r7 -> 2026-12-10-r9)，强制部署
```

判定顺序：**版本一致 且 三层健康 → 才跳过**。

## 14. 最终状态

| 项 | 值 |
|---|---|
| sshd | `/usr/sbin/sshd` (OpenSSH 8.9p1) |
| 端口 | 2222，banner `SSH-2.0-OpenSSH_8.9p` |
| 用户 | `atomgit` |
| 密码 | `atom`（`~/.dshweb/ssh-pass`） |
| 运行时 | PVC 缓存 `/opt/atomgit/sshd_rt/sshd_rt.tgz` 2.9MB |
| 健康检查 | proc / listen / banner / tunnel 四层 + VERSION 比对 |
| 部署 | VERSION 不一致才重解，健康才跳过 |

### 实测

| 客户端 | 结果 |
|---|---|
| WSL 本机 | **8/8** |
| 192.168.1.3 WSL | **10/10** |
| 跨多个自愈周期 | 稳定（不再被自己搞挂） |

---

## 15. 2 小时自动重启实测（22:54 回收）

### 完整时间线

```
22:54:21  状态 1 -> closed（旧实例 20:53:13 起，正好 2h01m）
22:54:41  状态 2 -> open（新实例 22:54:30）
22:55:21  自愈触发
22:55:24  健康 proc=0；版本落后(空 -> r10) → 强制部署
22:55:32  slim 包推送完成 3.1MB
22:55:35  sshd 运行时推送完成 2.9MB
22:56:37  SSH_ONLY 推送完成 74.5s
22:56:49  ❌ rc=2  /usr/sbin/sshd: error while loading shared libraries: libwrap.so.0
22:57:03  隧道 alive
22:57:28  再次自愈 → 22:57:48 ❌ rc=2 同样错误
```

**结论：流程按预期执行了（状态检测 → 版本比对 → 强制部署 → 健康检查），但 sshd 启动失败。**

### 根因：tar 默认不跟随符号链接

```bash
ldd /usr/sbin/sshd | awk '/=>/{print $3}'
# → /lib/aarch64-linux-gnu/libwrap.so.0     ← 这是符号链接

tar -C / -czf rt.tgz $(...这些路径...)
# → 包里只有「符号链接」，目标文件 libwrap.so.0.7.6 没进包
```

解压后：
```
/lib/aarch64-linux-gnu/libwrap.so.0 -> libwrap.so.0.7.6   （链接在）
libwrap.so.0.7.6                                          （目标缺失）
→ ldd: libwrap.so.0 => not found
```

**两个错误的尝试：**
1. 只用 `ldd` 路径 → 只有符号链接，目标缺失
2. 只用 `readlink -f` 真实路径 → SONAME 缺失，`ldd` 仍找不到

**正确做法：两者都要。**

```bash
ALL=$(ldd /usr/sbin/sshd | awk '/=>/{print $3}')      # 符号链接（提供 SONAME）
REAL=$(echo "$ALL" | xargs -r readlink -f)            # 真实文件
SEC=$(find /usr/lib/*/security -name "*.so")          # PAM 模块
NSS=$(find /usr/lib/*/libnss_*.so*)                   # NSS
tar -C / -czf rt.tgz $(printf '%s\n' $ALL $REAL $SEC $NSS ... | sed 's|^/||' | sort -u)
```

### 修正后的包

```
pkg=6.1MB
symlinks=24      符号链接（SONAME）
files=112        含真实库文件
```

### 决定性验证（隔离环境）

```bash
rm -rf /tmp/rt_test && mkdir -p /tmp/rt_test
tar -C /tmp/rt_test -xzf sshd_rt.tgz
LD_LIBRARY_PATH=/tmp/rt_test/usr/lib/aarch64-linux-gnu ldd /tmp/rt_test/usr/sbin/sshd | grep -c "not found"
# → 0
LD_LIBRARY_PATH=... /tmp/rt_test/usr/sbin/sshd -t -f sshd_config
# → rc=0
```

**包已自包含，解压即用，不需要 apt。**

### 本次回收的耗时

| 阶段 | 耗时 |
|---|---|
| 平台 closed → open | 20 s |
| 自愈触发到开始推送 | 43 s |
| 推送（slim 3.1MB + sshd_rt 2.9MB + cloudflared 37MB） | 74.5 s |
| 起 sshd | 失败（libwrap） |
| **不可用总时长** | **约 4 分钟**（因 sshd 失败） |

若包正确，预计：**open → 可用约 90~110 s**。

### 教训

> **任何"打包运行时"的操作，都必须验证「解压后能否独立运行」**，
> 而不是只看「打包是否成功」。符号链接是这类 bug 的高发点。

## 16. 缺陷 11 · cf-config.yml 路径写错

SSH_ONLY 推送 Cloudflare 凭据时：

```python
("cf-config.yml", self.root / "cann_infinite_repo" / "bin" / "cf-config.yml")
#                  ^^^^^^^^^ gitcode-lab-keepalive/
#                               └── cann_infinite_repo 实际在 ../ 同级
```

路径不存在 → 静默跳过 → `cfstate/` 只有 2 个文件（cert.pem + tunnel json），
**缺 `cf-config.yml`** → cloudflared 无 ingress 配置 → 隧道起不来 → `ssh nb` 一直 `bad handshake`。

修法：统一从 `state/userdata/`（sync_dir）取，找不到才用绝对路径，且**缺失时打 warning**（不再静默）。

```python
src = self.sync_dir / name
if not src.exists() and local:
    src = local
if src.exists():
    self._push_file(base, src, f"cfstate/{name}", k)
else:
    log.warning("SSH_ONLY: 本地缺 %s（隧道会起不来）", name)
```

## 17. 最终部署清单（SSH 可用所需）

| 文件 | 大小 | 作用 |
|---|---|---|
| `cann_infinite_slim.tgz` | 3.2 MB | dshstack / sshd 脚本 / VERSION |
| `dsh-home.tgz` | 1.4 MB | 会话、插件、ssh-pass |
| `sshd_rt.tgz` | **5.9 MB** | OpenSSH 二进制 + 全部依赖（自包含）|
| `cf.part-*` | 37 MB | cloudflared 二进制 |
| `cert.pem` | 282 B | Cloudflare 证书 |
| `d20a87aa-….json` | 175 B | 隧道凭据 |
| `cf-config.yml` | 450 B | ingress 配置 |
| `ssh-pass` / `ssh-user` | 8 B | 认证 |

**合计约 48 MB，需在每次实例重建后推送。**

## 18. 2 小时重启的最终时间线（修正后预期）

```
T+0    实例 open
T+20s  supervisor 检测到 open
T+45s  自愈触发 → 版本比对
T+50s  开始推送 48MB
T+115s 推送完成
T+120s sshd 起来（解压运行时 ~3s）
T+135s 隧道注册完成
T+140s ssh nb 可用
```

实测各环节：
- slim 3.1MB → 2.6s
- sshd_rt 5.9MB → 1~2s
- cloudflared 37MB（2 片）→ 10s
- 凭据 3 文件 → <1s
- 解压运行时 → 3s
- 隧道注册 → 12s
