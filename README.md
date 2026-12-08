# cann_infinite

把 **GitCode Notebook（2 小时一刀、关机清盘）** 变成一台"接近常驻"的 CANN 开发机：
自动续接实例、自动装成**判题机同款 CANN 9.1.0**、自动恢复你的文件与工具、自动拉起 `dsh web`。

> 一句话：**开机 3.5 分钟，环境、插件、聊天记录全都回来，浏览器直接打开 dsh web 干活。**

---

## 它解决什么问题

| 平台限制 | 这里的做法 |
|---|---|
| 每次启动最多 2 小时，到点释放 | 外部守护进程轮询状态，发现 close 立刻重放"激活"请求 |
| 关机后磁盘清空 | 用户态每 120s 打成快照存在你本机；开机自动推回、解包、补装 |
| 镜像只有 CANN 9.2.1，判题机是 9.1.0 | 开机把 9.1.0 装到判题机同路径 `/home/developer/Ascend/cann-9.1.0` 并设为默认 |
| dsh 装在 /usr/local，重启即丢 | 开机自动重装 Node LTS + dsh + pnpm，或从分片包还原（离线兜底） |
| dsh web 只监听 127.0.0.1 | 自动开 HTTPS 隧道并带上 `--trusted-host`，打印可直接打开的 URL |

---

## 架构

```
        ┌──────────── 你的机器（WSL / VPS，常驻）────────────┐
        │  labctl supervisor                                 │
        │   ├─ 轮询 /aihub/api/v1/notebook/detail             │
        │   ├─ status=closed → 重放启动请求                    │
        │   ├─ status=open   → 注入 parity_env.sh             │
        │   ├─ 成功          → 推回快照 + 补包 + 跑钩子        │
        │   └─ 每 120s       → 拉一次用户态快照                │
        └───────────────────┬────────────────────────────────┘
                            │ HTTPS + 你的登录 Cookie（Bearer）
        ┌───────────────────▼────────────────────────────────┐
        │  GitCode Notebook 容器                              │
        │   CANN 9.1.0（判题机同款）                           │
        │   dsh + dsh-web + pnpm + ~/.dsh（会话/插件/配置）     │
        │   dsh web :3080  ←  cloudflared / pinggy 隧道        │
        └────────────────────────────────────────────────────┘
```

---

## 快速开始

### 1. 在本机（常驻那台）部署守护

```bash
git clone https://github.com/supermeipork/cann_infinite.git
cd cann_infinite/tools
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp config.example.yaml config.yaml && vi config.yaml      # 改 lab_url / 路径
python3 -m labctl.cli login --url https://gitcode.com/user/<你的用户名>/notebook/lab
# 浏览器登录一次，抓 Cookie + token
systemctl --user enable --now labctl                       # 见 deploy/labctl.service
```

### 2. 在容器里装 dsh（一次性）

```bash
git clone https://github.com/supermeipork/cann_infinite.git ~/cann_infinite
bash ~/cann_infinite/install.sh          # Node LTS + dsh + dsh-web + pnpm + 恢复 ~/.dsh
bash ~/cann_infinite/bin/dshweb start    # 起 web + 隧道，打印 URL
```

之后重启实例，`parity_env.sh` 会自动把这些装回来（Node 24 LTS 最新、dsh 固定版本、pnpm），
`~/.dsh` 从快照恢复，`dshweb start` 一条命令拿到新链接。

---

## 目录

```
install.sh              一键安装 Node LTS + dsh + dsh-web + pnpm + 恢复 ~/.dsh
bin/dshweb              dsh web 启停脚本：自动开隧道、解析 token、打印 URL
assets/dsh-home.tgz     ~/.dsh 快照（会话历史 / profiles / 已装插件），**不含凭证**
tools/                  守护与同步的全套代码
  labctl/               supervisor、Jupyter 通道、KernelExec、登录、自检
  container/            parity_env.sh（CANN 9.1.0）、state_sync.sh（快照）、restore 钩子
  deploy/               systemd 单元、GitHub Actions 兜底
docs/DEEP_REVIEW.md     故障注入与深度评审记录（含实测数字）
```

---

## 版本

| 组件 | 版本 | 说明 |
|---|---|---|
| Node.js | v24 LTS 最新（当前 24.19.0） | `install.sh` 会去 nodejs.org 取该大版本最新 release |
| npm | 随 Node | |
| @deepseek-ai/dsh | 0.2.2-rc.1 | 需要 Node ≥ 24.9（`import.meta.main`） |
| @deepseek-ai/dsh-web | 最新 | `dsh --profile web` |
| pnpm | 最新 | dsh 插件管理器的后端 |
| CANN | 9.1.0 | 判题机同版本、同路径 |
| MindStudio | 26.1.0 | 随 CANN 9.1.0 自带 |

---

## 安全说明（重要）

- 仓库里 **不含**任何登录 Cookie、access_token、模型 API Key。
- `assets/dsh-home.tgz` 已剔除 `.dsh/.credentials.yaml`（模型密钥）和 `.dsh/logs`。
- 恢复到新机器后，第一次进 dsh web 需要重新填一次模型凭证。
- `tools/state/` 里有你的 GitCode 登录态，`.gitignore` 已排除，**不要提交**。
- 隧道 URL 里带 token，等同于一次性密码，别贴到公开地方。

---

## 已知限制

| 限制 | 影响 |
|---|---|
| 单次 2 小时 | 每轮有约 3.5 分钟重建窗口 |
| Jupyter `/api/contents` 单请求 ~100MB | 大文件必须分片（177MB 的 dsh 包切成 9 片） |
| 隧道 60 分钟（pinggy 免费档） | 到点重连，URL 会变 |
| pip 增量只认 `name==version` | 本地 wheel（`@ file://`）安装的包不会被重装 |
| 快照 120s 一次 | 最多丢 2 分钟改动 |

---

## 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `dsh: command not found` | 没装或 PATH 不对 | `bash install.sh` |
| `dsh web` 无任何输出、退出码 0 | Node < 24.9（`import.meta.main` 是 undefined，整个 CLI 静默跳过） | 装 Node 24 LTS |
| `EADDRINUSE 3080` | 已有一个 dsh web 在跑 | `bin/dshweb stop` 再 start |
| 页面 401 | 代理域名没加进信任 | `--trusted-host <域名>`（dshweb 已自动处理） |
| `pnpm was not found` | dsh 插件管理器要 pnpm | `npm i -g pnpm` |
| `63 code patch(es) did not match` | dsh-purge 按源码文本打补丁，Build 版本不同 | prompt 仍生效；要全量需装它支持的 dsh 0.2.0 |
| 上传报 413 | 反代/WAF 抖动或超 100MB | 重试 + 分片，`labctl` 已内置 |
| `dsh web` 莫名消失 | 没用 `setsid`，跟着父 shell 被杀 | 用 `bin/dshweb start` |

## 固定入口（无需 token，断线自动重连）

```
https://aihub-run.gitcode.com/online-action/<notebook_id>/proxy/3091/
```

链路：

```
浏览器 → Jupyter 自带反代 /proxy/3090/ → dshgate(Python, :3090) → dsh web(:3081)
```

- dsh web 每次启动的 token 只在网关内部使用，**入口地址里没有 token**
- 网关缓存 dsh 的 cookie，token 变了会自动重新登录
- WebSocket 走同一条路径（`/proxy/3090/` 直接升级），断线由前端自动重连

## 全自动启动链路（实测）

1. 平台拉起实例，`labctl` 守护进程检测到 `open`
2. 并行：CANN 9.1.0 安装（~150s） + dsh 还原（本地分片，~60s）
3. 装 `jupyter-server-proxy` 并写配置（首次会重启一次 Jupyter，数据盘保留）
4. 守护进程每 60s 自愈：确保仓库在、`dsh` wrapper 正确、拉起 `dshstack`（web + 网关 + 看门狗）
5. 固定入口生效

实测两次完整重启：**125 秒 / 267 秒**后入口返回 `200`，全程无需人工操作。

## 关键实现文件

| 文件 | 作用 |
|---|---|
| `bin/dshgate.py` | 固定入口网关：token→cookie，HTTP + WebSocket 转发 |
| `bin/dshstack.sh` | 看门狗：dsh web(3081) + 网关(3090)，10 秒体检 |
| `bin/30-dshweb.sh` | 开机钩子：仓库、wrapper、拉起 stack |
| `assets/dsh-parts/` | Node 24 + dsh 依赖分片（10×~19MB），npm 兜底 |

## 为什么是 302 而不是反向代理

dsh 有 browser-trust fence（按 Origin/Host 校验）和会话 cookie。两跳反向代理会让 Host
和 cookie 对不上，表现就是页面一直 `reconnecting`（403/401）。

所以固定入口只做一次 302：`/proxy/3091/` → `/proxy/3081/?token=<当前>`，
让浏览器直连 dsh 自己的端口，fence 和 WebSocket 都是原生行为。见 `bin/dshredirect.py`。

## 运维档案：GitCode Notebook 上跑 dsh

平台每 2 小时销毁容器、无开机脚本；这套东西在容器外补了控制面，
做到"打开固定域名即用，重启零操作"。

👉 [`docs/notebook-dsh/`](docs/notebook-dsh/README.md)

| 章节 | 内容 |
|---|---|
| [01 总结](docs/notebook-dsh/01-summary.md) | 做了什么、得到什么、代价多少 |
| [02 工作成果](docs/notebook-dsh/02-results.md) | 可用状态清单与实测数字 |
| [03 技术原理](docs/notebook-dsh/03-principles.md) | 五层结构、认证与围栏、恢复时序 |
| [04 方案选型](docs/notebook-dsh/04-design-choices.md) | 为什么是命名隧道/分片/小快照 |
| [05 成功经验](docs/notebook-dsh/05-successes.md) | 10 条可复用方法论 |
| [06 失败教训](docs/notebook-dsh/06-pitfalls.md) | **15 个真实故障**：现象/根因/修法 |
| [07 证据层](docs/notebook-dsh/07-evidence.md) | 原始命令与输出 |
| [08 应用落库](docs/notebook-dsh/08-runs.md) | 20 次部署/重启的完整时间线 |

机器可读：`docs/notebook-dsh/data/{runs,components,incidents}.json`
