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
