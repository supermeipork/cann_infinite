# 14 · 恢复窗口期：第一性原理分析与优化

## 1. 问题

每次 2 小时回收后，从「实例 open」到「`ssh nb` 可用」有一段不可用窗口。
当前实测 **2 分 45 秒**。目标：压到最短。

## 2. 第一性原理：SSH 可用到底依赖什么

`ssh nb` 这条链路只有 5 个环节，缺一不可：

```
客户端 cloudflared access
   ↓ (Cloudflare 边缘，按 hostname 找隧道)
容器内 cloudflared tunnel（TCP ingress → 2222）
   ↓
容器内 sshd-paramiko（监听 2222）
   ↓
需要：python3 + paramiko + 私钥/密码
   ↓
父进程能拉起来：需要 dshstack.sh（仓库瘦身包）
```

**结论：`ssh nb` 需要的最小集合是**

| 依赖 | 大小 | 来源 |
|---|---|---|
| `cann_infinite_slim.tgz` | 3.1 MB | contents API 上传 |
| `dshstack.sh` + `sshd-paramiko.py` | 几 KB | 解压得到 |
| `paramiko` | pip 安装 ~5 s | 已装在 venv 时 0 s |
| `ssh-pass` | 4 B | `dsh-home.tgz` 内 |
| `cloudflared` 二进制 | 37 MB | PVC `/opt/atomgit/tunnel/` |
| `cfstate/`（凭据） | 3 KB | contents API 上传 |

**完全不依赖：** dsh web、dsh 依赖分片（187MB）、agent-api、ttyd、CANN 9.1.0。

## 3. 当前时间花在哪（12:49 实测）

| 时间 | 事件 | 累计 |
|---|---|---|
| 12:49:32 | 实例 open | 0 |
| 12:49:49 | 推 slim 包（3.1MB） | 17 s |
| 12:49:51 | 开始推 cloudflared 2 片（37MB） | 19 s |
| 12:50:02 | cloudflared 上传完成 | **30 s** |
| 12:50:05 | 推 cf 凭据 | 33 s |
| 12:50:13 | 恢复 dsh-home | 41 s |
| 12:50:15 | 开始还原 187MB dsh 分片 | 43 s |
| 12:52:13 | dsh 分片完成（**118 s！**） | 161 s |
| 12:52:14 | sshd up | **162 s** |

**最大浪费：187MB 的 dsh 分片还原（118 秒），SSH 根本不需要它。**

## 4. 优化：SSH_ONLY 快路径

设置 `bootstrap.env.SSH_ONLY=1` 后，守护进程跳过：

- ❌ dsh 依赖分片（187MB，省 118 s）
- ❌ dsh web / gateway / ttyd / agent-api
- ❌ CANN 9.1.0 安装（已经是 SKIP_JUDGE=1）

只做：推 slim 包 → 推 cloudflared 分片（或复用 PVC）→ 推 cf 凭据 → 推 dsh-home（含 ssh-pass）→ 装 paramiko → 起 sshd。

### 预期时间

| 阶段 | 耗时 |
|---|---|
| 平台 open → Jupyter kernel 可用 | 60~90 s（平台侧，不可压缩）|
| 推 slim + cf 凭据 + dsh-home | ~15 s |
| cloudflared 分片（若 PVC 已有则 0）| 0~30 s |
| 装 paramiko + 起 sshd | ~6 s |
| **合计** | **80 ~ 140 s** |

**目标：1 分 20 秒 ~ 2 分 20 秒**（省下 118 秒的分片还原）。

## 5. 能否再快

| 进一步优化 | 收益 | 代价 |
|---|---|---|
| `cloudflared` 也放 PVC（现在就在） | 已省 30 s | — |
| paramiko 预装进 venv 快照 | 省 5 s | 需改镜像 |
| **跳过 cloudflared，改用 Jupyter 反代** | 省 30 s | 但 `/api` 被拦（见 04 文档）|
| **缩短平台 open→kernel 时间** | 60~90 s | ❌ 平台侧，无法改 |

**理论下限 ≈ 65 秒**（平台 kernel 60s + 5s 最小操作）。

## 6. 怎么开启

```yaml
# config.yaml
bootstrap:
  env:
    SKIP_JUDGE: "1"
    SSH_ONLY: "1"      # ← 只保 SSH
```

```bash
systemctl --user restart labctl
```

**注意**：SSH_ONLY=1 时 dsh web / API / Web 终端**不会启动**。要用它们需改回 `"0"`。

## 7. 权衡

| 模式 | 窗口期 | 能用什么 |
|---|---|---|
| 默认（SSH_ONLY=0） | 2.5~4 min | dsh + SSH + API + Web 终端 |
| **SSH_ONLY=1** | **1.3~2.3 min** | **只有 SSH** |

如果只 `ssh nb`，开 SSH_ONLY=1 能省约 **2 分钟**。
