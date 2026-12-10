# GitCode Notebook 上跑 dsh：一套可运维的常驻环境

> 目标：让 GitCode 的 2 小时临时 Notebook 变成"打开就是可用工作台"的常驻环境
> 成果：会话/插件/API key/隧道全部自动恢复，4 次零干预重启验证通过
> 时间：2026-11-29 ~ 2026-12-08

---

## 一句话结论

平台每 2 小时销毁一次容器、且没有任何"开机脚本"入口。我们不跟平台对着干，而是**在容器外用一条守护进程补上缺失的控制面**：它盯平台 API、盯容器内服务、盯公网入口，任何一环断了就自己修。真正难的不是"启动"，而是**在 2 小时一次的强制重建中，把状态一致地保存与恢复**。

---

## 目录

| 文件 | 内容 |
|---|---|
| [`01-summary.md`](01-summary.md) | 总结：做了什么、得到什么、代价多少 |
| [`02-results.md`](02-results.md) | 工作成果：可用状态清单与实测数字 |
| [`03-principles.md`](03-principles.md) | 技术原理：五层结构、认证与围栏、恢复时序 |
| [`04-design-choices.md`](04-design-choices.md) | **方案选型**：为什么是命名隧道而不是反代；为什么是分片而不是 npm |
| [`05-successes.md`](05-successes.md) | 成功经验：8 条可复用方法论 |
| [`06-pitfalls.md`](06-pitfalls.md) | **失败教训与坑**：15 个真实故障，现象/根因/修法 |
| [`07-evidence.md`](07-evidence.md) | 证据层：原始命令、输出、时间戳 |
| [`08-runs.md`](08-runs.md) | **每次应用结果落库**：每一次重启/部署的完整时间线 |
| [`09-optimizations.md`](09-optimizations.md) | **优化记录**：自耗 1.3GB/h → 40MB/h 的全过程 |
| [`10-remote-shell.md`](10-remote-shell.md) | **远程操控**：Web 终端（浏览器） |
| [`11-agent-access.md`](11-agent-access.md) | **原生 SSH + 给别的 AI 调用的 HTTP API** |
| [`12-cann-parity.md`](12-cann-parity.md) | **CANN 9.1.0 对齐判题机 + DVPP 缺口解法** |
| [`13-cann-mode.md`](13-cann-mode.md) | **模式切换**：9.1.0（判题机对齐）vs 9.2.1（省事，当前） |
| [`14-window-optimization.md`](14-window-optimization.md) | **恢复窗口期**：第一性原理分析 + SSH_ONLY 快路径 |
| [`15-ssh-hardening.md`](15-ssh-hardening.md) | **SSH 稳定性重构**：paramiko → OpenSSH，11 个根因逐个拆解 |
| [`16-reboot-flow.md`](16-reboot-flow.md) | **每次重启的完整流程与耗时**（5 阶段） |
| [`17-window-extreme.md`](17-window-extreme.md) | **窗口期极限优化**：74.5s → 16s，完整重启 2min → 40s |

### 数据与日志

| 路径 | 内容 |
|---|---|
| `data/runs.json` | 机器可读的每次部署/验证记录（时间、耗时、结果、人工介入） |
| `data/components.json` | 组件清单与各自的大小/来源/恢复方式 |
| `data/incidents.json` | 故障台账（现象→根因→修复→引入的防护） |
| `data/metrics.json` | 优化前后流量与频次实测 |
| `logs/` | 关键日志摘录（启动、恢复、隧道、验证） |

---

## 架构一图流

```
                  ┌──────────────────────────────────────────────┐
   浏览器 ────────►│  https://dsh.zhongmengdong.tech/             │
                  │  Cloudflare 边缘（命名隧道，固定域名）        │
                  └───────────────────┬──────────────────────────┘
                                      │ cloudflared（容器内）
                                      ▼
                  ┌──────────────────────────────────────────────┐
                  │  容器 127.0.0.1:3090   dshgate（token→cookie）│
                  │            │                                  │
                  │            ▼                                  │
                  │   127.0.0.1:3081  dsh web（--profile web）    │
                  └───────────────────▲──────────────────────────┘
                                      │ Jupyter kernel / contents API
                  ┌───────────────────┴──────────────────────────┐
                  │  WSL：labctl supervisor（常驻 systemd 用户服务）│
                  │  · 查平台 API，实例停了就发启动请求            │
                  │  · 每 60s 自愈：推仓库/凭据、补装 dsh、起 stack │
                  │  · 每 120s 采集 ~/.dsh 快照，空包不覆盖好包     │
                  └──────────────────────────────────────────────┘
```

---

## 关键数字

| 指标 | 实测值 |
|---|---|
| 实例回收周期 | **2 小时**（硬限制，不可延长） |
| 从 pause 到入口可用（最快） | **117 秒** |
| 从 pause 到入口可用（常态） | **290 ~ 322 秒** |
| 冷启动（`~/.dsh`、凭据、二进制全删） | **305 秒** |
| CANN 9.1.0 安装 | 150 秒（1.2GB 下载 32s + 解包 118s） |
| dsh 依赖恢复（188MB 分片） | 2 ~ 3 分钟 |
| cloudflared 缺失自动补齐 | 37.8MB，约 2 分钟 |
| 会话历史 | 重启后完整恢复（`session.v4.jsonl.zstd`） |

---

## 数据可信度

| 校验 | 方法 | 结果 |
|---|---|---|
| 入口可用 | 无头浏览器加载 + 采集 Console | **0 error / 0 warning** |
| 模型可用 | UI 真实发消息 | 回复「OK」，1s，83 tok/s，9K tok |
| 自动恢复 | 连续 4 次真实回收，只轮询不改动 | **322s / 291s / 306s / 305s 全部通过** |
| 插件生效 | `dsh --profile web --dump-config` | `searchProvider: keenable` + `apiKey` 就位 |
| key 有效性 | 直连 Keenable API | 带 key 200 / 不带 401 |
| 二进制完整性 | 删除后自动补齐 | 0 字节 → 37,846,263 字节 |

详见 [`07-evidence.md`](07-evidence.md)。
