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

---

## 8. 工作区代码的同步（存储侧同样重要）

### 8.1 之前没同步

`state_sync.sh` 只采集 `~/.dsh`（会话/插件/凭据），**工作区代码从未进快照**。
一旦实例回收，`/opt/atomgit/*` 下的项目代码全部消失。

### 8.2 现在纳入快照

```bash
WORKSPACE_DIRS="fiftyevaluation test_fjnu test_persubmit work workspace"
tar -czf workspace.tgz \
  --exclude='*/build' --exclude='*/node_modules' --exclude='*/.git' \
  --exclude='*.o' --exclude='*.so' --exclude='*.run' --exclude='*.tgz' \
  $ws_list
```

实测：

```
fiftyevaluation  28 MB
test_fjnu        66 MB
test_persubmit   18 MB
压缩后 workspace.tgz   24 MB ✅（< 50MB 上限）
```

### 8.3 同步节奏

| 环节 | 间隔 | 说明 |
|---|---|---|
| 容器内采集 | **120 秒** | `sync.interval` |
| 拉回本地 | 同一次 | 按 size 去重，没变就跳过 |
| 恢复到新实例 | 启动时 | `state_sync.sh restore` 解开 |

**最坏情况：丢最后 2 分钟内的改动。**

### 8.4 体积上限

```bash
MAX = 50 MB
超过 → 打警告并跳过（不要往 HOME 里放大数据集/模型）
```

当前 24MB 在安全范围内。如果以后加了大数据，会被自动跳过并告警。

### 8.5 排除规则（避免体积爆炸）

```
*/build      编译产物
*/node_modules
*/.git
*.o *.so    目标文件
*.run       安装包
*.tgz       其它归档
```

### 8.6 想更快同步？

改 `config.yaml`：

```yaml
sync:
  interval: 60      # 60 秒（默认 120）
```

代价：上传/下载频率翻倍，contents API 是窄带（~1MB/s），24MB 一次约 24 秒。
**120 秒是性价比最优。**

### 8.7 SSH_ONLY 模式下工作区还同步吗

**同步。** `workspace.tgz` 和 `dsh-home.tgz` 是两条独立支线：

| 模式 | dsh-home | workspace | 恢复窗口 |
|---|---|---|---|
| SSH_ONLY=0 | ✅ | ✅ | 2.5~4 min |
| SSH_ONLY=1 | ✅ | ✅ | 1.3~2.3 min |

SSH_ONLY 只是跳过 187MB 的 dsh 依赖，**不影响工作区快照**。

## 9. 完整数据流

```
容器 ~/fiftyevaluation  ┐
容器 ~/test_fjnu        ├─ tar ─► workspace.tgz 24MB ─┐
容器 ~/test_persubmit   ┘                            │
容器 ~/.dsh（会话/插件）─ tar ─► dsh-home.tgz 1.4MB ─┼─► contents API
容器 ~/.dshweb/*        ──────► 单个小文件 ──────────┘        │
                                                            ▼
                                                     WSL state/userdata/
                                                            │
                                              实例回收后 ────┘
                                                            ▼
                                              tar -xzf → 新容器

---

## 10. SSH_ONLY 模式实测（2026-12-10）

### 10.1 最小依赖链（第一性原理）

`ssh nb` 只需要：

```
slim 包 3.2MB  →  dshstack/sshd-paramiko 脚本
dsh-home.tgz 1.4MB  →  ssh-pass / ssh-user（4 字节 + 4 字节）
paramiko  →  已在 venv 时 0s
cloudflared  →  PVC 上已有，无需上传
```

**不需要**：187MB dsh 依赖、CANN、agent-api、ttyd、dsh web、gateway。

### 10.2 容器内耗时实测

```
sshd_up after 1s
总耗时 1s
```

从「文件已就位」到「2222 可连」只要 **1 秒**。

### 10.3 完整窗口预估

| 阶段 | 耗时 | 来源 |
|---|---|---|
| 平台 open → kernel 可写 | 60~90 s | 平台侧 |
| 推 slim(3.2MB) + dsh-home(1.4MB) + 3 个小文件 | ~8 s | contents API |
| 解压 + 装 paramiko + 起 sshd | **1~5 s** | 实测 |
| **合计** | **70 ~ 105 s** | |

对比默认模式（2.5~4 min），**省 2 分钟左右**。

### 10.4 稳定性保障

| 风险 | 保障 |
|---|---|
| sshd 挂了 | 守护进程每 120s 探 2222，不通就重启 |
| ssh-pass 丢失 | `[ -s ]` 检查，缺则写默认 `atom` |
| paramiko 未装 | `import` 检查，缺则 pip 装 |
| slim 包没解压 | 命令里 `|| true` 兜底，每轮都重试 |
| 公网探测误报 | SSH_ONLY 模式下**跳过** URL 探测（3090 本来就不起）|

### 10.5 开启方式

```yaml
bootstrap:
  env:
    SKIP_JUDGE: "1"
    SSH_ONLY: "1"
```

```bash
systemctl --user restart labctl
```

### 10.6 关闭方式（随时可回退）

```yaml
env:
  SSH_ONLY: "0"
```

切回后 dsh web / API / Web 终端恢复。

### 10.7 注意

**SSH_ONLY=1 时以下入口不可用：**

- `https://dsh.zhongmengdong.tech/`（dsh web）
- `https://api.zhongmengdong.tech/`（AI API）
- `https://nb.zhongmengdong.tech/`（Web 终端）

**只有 `ssh nb` 可用。**

---

## 11. 工作区同步：AI 会不会自己发现

### 11.1 结论

**不会「自己发现」——但会按固定周期「盲采」。**

守护进程不做「变更检测 / 文件监听」，它只是**每 120 秒无条件打一次包**：

```bash
tar -czf workspace.tgz fiftyevaluation test_fjnu test_persubmit ...
```

所以：

| 问题 | 答案 |
|---|---|
| AI 知道你改了哪个文件吗 | ❌ 不知道 |
| 改动会不会被同步 | ✅ 会，只要在下一个 120s 周期前完成 |
| 同步是「增量」还是「全量」 | **全量重打**（24MB 每次都重压）|
| 会不会漏 | 不会漏，但**最坏丢 2 分钟** |

### 11.2 实测验证

在容器里写一个测试文件：

```bash
$ echo 'SYNC_TEST_xxx' > /opt/atomgit/fiftyevaluation/sync_test.txt
```

触发采集后从 contents API 取回 `workspace.tgz`：

```
新包大小: 23601 KB
含 sync_test.txt: True      ← 刚写的文件在包里
文件数: 526
```

**确认：改动确实会被采集。**

### 11.3 触发时机

```python
ready_for_sync = (
    实例状态 == 1（open）
    and 已恢复过（_restored_at > 0）
    and 距恢复 > 60 秒
)
if sync_enabled and ready_for_sync and now - last_sync > 120:
    采集
```

三个条件缺一不可：

1. **实例必须 open** —— 回收中不采
2. **必须恢复过** —— 防止空状态覆盖好快照
3. **恢复后 60 秒** —— 让 dsh/文件系统稳定

### 11.4 为什么不做「变更检测」

| 方案 | 问题 |
|---|---|
| inotify 监听 | 容器里监听 `~/fiftyevaluation`，会触发大量事件；且 tar 打包时文件可能正被写 |
| git diff 比对 | 要求工作区是 git 仓库，不是所有项目都是 |
| 文件 mtime 扫描 | 仍要遍历 66MB 目录，成本不低于打包 |
| **定期全量打包（当前）** | 简单、可靠、24MB 在 1MB/s 上约 24 秒 |

**取舍**：用「最坏丢 2 分钟」换「实现简单 + 不会漏」。

### 11.5 想更实时怎么办

| 做法 | 延迟 | 代价 |
|---|---|---|
| `sync.interval: 60` | 最坏 1 分钟 | 流量翻倍（24MB → 48MB/分钟）|
| **重要改动主动提交 Git** | 0 | 最可靠，且可回溯 |
| `sync.interval: 30` | 最坏 30 秒 | 流量 4 倍，contents API 会开始吃力 |

### 11.6 重要提醒：恢复是「覆盖」

```
新实例启动 → tar -xzf workspace.tgz → 覆盖同名文件
```

**如果你在新实例里改了几分钟，而快照里还是旧版本 —— 会被覆盖。**

两个规避方式：

1. 改完立刻 `git commit`（最稳）
2. 或改完立刻手动触发一次采集：
   ```bash
   ssh nb 'bash /opt/atomgit/labstate/state_sync.sh collect'
   ```

---

## 12. SSH_ONLY 模式的两个致命缺口（已修，2026-12-10 实踩）

### 缺口 1：slim 包没推 → 仓库为空 → sshd 脚本不存在

第一次进入 SSH_ONLY 模式时，容器里：

```
repo: 0                                   ← cann_infinite/bin 为空
sshd script: （空）
paramiko: missing
slim 缺失                                  ← /opt/atomgit/cann_infinite_slim.tgz 不存在
```

原因：`_ensure_stack` 的 SSH_ONLY 分支依赖 `sync_dir/cann_infinite_slim.tgz`，
但本地 `state/userdata/` 里**没有这个文件**（之前一直是 supervisor 现场打包到 /tmp 的）。

**修法**：SSH_ONLY 分支里若本地没有 slim 包，**现场从仓库打包**，
并强制 `_push_file`（不走 hash 去重）。

### 缺口 2：隧道没起 → websocket bad handshake

库和 sshd 都好了，但 `ssh nb` 仍报：

```
Connection closed by UNKNOWN port 65535
```

查容器：

```
cfstate/  empty                ← 凭据没有
tunnel/   cloudflared 缺失     ← 二进制没有
```

原因：SSH_ONLY 分支 `return` 太早，**跳过了 `_upload_cloudflare` 和 `_ensure_cloudflared`**。
而 `ssh nb` 的流量走的是 Cloudflare 隧道，没有隧道就没有入口。

**修法**：SSH_ONLY 分支在起完 sshd 后，**补上隧道自愈**：

```python
self._ensure_cloudflared(base)          # 二进制缺失就推分片
# 隧道进程不在就拉起来
pgrep -f 'tunnel --config' || { cloudflared tunnel --config ... run & }
```

### 教训

> SSH_ONLY 的"最小依赖"不只是「仓库 + paramiko + 密码」，**还必须有隧道**。
> 少了任意一环，`ssh nb` 就是 `bad handshake`。

现在两个缺口都补上了，下次重建会：
1. 推 slim（没有就现场打包）
2. 推 dsh-home（含 ssh-pass）
3. 装 paramiko + 起 sshd
4. 推 cloudflared 分片 + 凭据 + 起隧道
5. 每 120 秒探 2222 + 隧道，不通就重启
