# 16 · 每次重启的完整流程与耗时

## 1. 触发条件

GitCode Notebook 有 **硬性 2 小时 TTL**，到期平台强制销毁容器。
`/opt/atomgit` 虽然挂载在 19T PVC 上，但**平台在 provisioning 时会清空其内容**（实测）。

所以每次重启都是「全新的空容器 + 空 HOME」，所有东西必须重新推送。

## 2. 五个阶段

```
┌─────────────┐   ┌──────────┐   ┌────────┐   ┌────────┐   ┌────────┐
│ ① 平台回收   │ → │ ② 检测    │ → │ ③ 推送  │ → │ ④ 起服务│ → │ ⑤ 隧道 │
│ + 重建      │   │ 到 open   │   │ 48MB   │   │ sshd   │   │ 注册   │
└─────────────┘   └──────────┘   └────────┘   └────────┘   └────────┘
    ~20s             ~0~20s        ~75s          ~5s          ~12s
```

### ① 平台回收 + 重建 —— 约 20 秒

```
22:54:21  状态 1 -> closed
22:54:41  状态 2 -> open（新实例 start_time=22:54:30）
```

平台动作：
- 销毁旧容器
- 分配新容器（新 pod，新 hostname）
- 挂载同一个 PVC（内容已清空）
- 启动 JupyterLab

**这段完全由平台控制，无法优化。**

### ② 检测到 open —— 0 ~ 20 秒

守护进程每 20 秒轮询一次 `GET /aihub/api/v1/notebook/detail`。

```yaml
notebook:
  poll_interval: 20
```

最坏情况：刚轮询完实例才 open → 要等下一个周期，最多 20 秒。

**可优化到 5 秒**（`poll_interval: 5`），代价是请求频率 ×4。

### ③ 推送 48 MB —— 约 75 秒（最大瓶颈）

| 文件 | 大小 | 作用 |
|---|---|---|
| `cf.part-00/01` | **37 MB** | cloudflared 二进制 |
| `sshd_rt.tgz` | 5.9 MB | OpenSSH + 全部依赖 |
| `cann_infinite_slim.tgz` | 3.2 MB | 脚本 + VERSION |
| `dsh-home.tgz` | 1.4 MB | 会话 + ssh-pass |
| `cert.pem` | 282 B | CF 证书 |
| `cf-config.yml` | 450 B | ingress 配置 |
| `d20a87aa-….json` | 175 B | 隧道凭据 |
| `ssh-pass` / `ssh-user` | 8 B | 认证 |

实测速率：**0.4 ~ 1.2 MB/s**（contents API，波动大）

```
22:55:24  开始
22:55:32  slim 3.1MB 完成      (8s, 0.39 MB/s)
22:55:35  sshd_rt 2.9MB 完成   (3s, 0.97 MB/s)
22:56:37  cloudflared 37MB 完成 (63s, 0.58 MB/s)
22:56:37  全部完成 74.5s
```

**cloudflared 37MB 占了 80% 的时间。**

### ④ 起 sshd —— 约 5 秒

```bash
tar -C / -xzf $HOME/labstate/sshd_rt.tgz    # 3s，恢复 OpenSSH + 依赖
mkdir -p /run/sshd                           # 必须
chpasswd                                     # 设置密码 atom
/usr/sbin/sshd -f sshd_config                # 2s
```

`sshd_rt.tgz` 是**自包含**的（6.1MB，含 24 个符号链接 + 真实库文件），
解压后 `ldd` 零缺失，**不需要 apt**。

### ⑤ 隧道注册 —— 约 12 秒

```bash
cloudflared tunnel --config cfstate/cf-config.yml run
```

实测 `Registered tunnel connection` = 4 条（4 个 Cloudflare 边缘节点）。

注册完成后 `ssh.zhongmengdong.tech` 才会有源站，此前一律 `websocket: bad handshake`。

## 3. 总时间

| 阶段 | 最好 | 最坏 |
|---|---|---|
| ① 平台回收+重建 | 20 s | 30 s |
| ② 检测到 open | 0 s | 20 s |
| ③ 推送 48MB | 60 s | 100 s |
| ④ 起 sshd | 5 s | 10 s |
| ⑤ 隧道注册 | 12 s | 20 s |
| **合计** | **约 97 s** | **约 180 s** |

**典型值：约 2 分钟。**

## 4. ssh 可用的时间点

```
T+0      实例 open
T+0~20   等下一个轮询周期
T+20     开始推送
T+95     推送完成
T+100    sshd 起来（本机 2222 已可连，但外部还不行）
T+112    隧道注册完成
T+112    ← ssh nb 从这里开始可用
```

**在 T+112 之前尝试 `ssh nb`，一律得到 `websocket: bad handshake`**（隧道无源站）。

## 5. 60 秒内的粗略自查

| 时间 | 现象 | 正常吗 |
|---|---|---|
| T+0~20 | `ssh` 报 bad handshake | ✅ 正常，还没开始推送 |
| T+20~95 | 同上 | ✅ 正常，正在推 48MB |
| T+95~112 | 同上 | ✅ 正常，sshd 起了但隧道没注册 |
| T+112+ | 连上 | ✅ |
| T+180+ 仍连不上 | | ❌ 需要看日志 |

## 6. 优化空间

### 6.1 压缩 cloudflared（省约 19 秒）

```
原始  37.0 MB
gzip  17.6 MB   ← 压缩率 48%
```

推送后容器内 `gunzip`，约 1 秒。

**预计总时间 97s → 78s。**

### 6.2 缩短轮询（省最多 20 秒）

```yaml
notebook:
  poll_interval: 5      # 从 20 改 5
```

**预计再省 15 秒。**

### 6.3 理论上限

平台重建 20s 是硬成本，48MB 推送在 1MB/s 上至少要 48s。
**理论下限约 70 秒。**

## 7. 各阶段失败的症状对照

| 阶段 | 失败症状 | 检查点 |
|---|---|---|
| ③ 推送 | 日志停在"推送完成"之前 | contents API 是否 413/超时 |
| ④ sshd | 2222 DOWN | `ldd /usr/sbin/sshd \| grep "not found"` |
| ⑤ 隧道 | `bad handshake` | `ls /opt/atomgit/cfstate/` 应有 3 个文件 |

**关键：隧道没起时，sshd 再好也连不上**（SSH 流量走 Cloudflare 隧道）。

## 8. 客户端配置

```sshconfig
Host nb
  HostName ssh.zhongmengdong.tech
  User atomgit
  ProxyCommand cloudflared access ssh --hostname %h
  ServerAliveInterval 30
  ServerAliveCountMax 3
  ControlPersist 5m
```

密码 `atom`。

**注意**：`ControlPersist` 太长（如 30m）会在实例重建后复用死 socket，
表现为一直连不上但也不报错。5m 是安全值。
