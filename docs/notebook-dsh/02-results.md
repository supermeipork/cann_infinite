# 02 · 工作成果

## 1. 可用入口

```
https://dsh.zhongmengdong.tech/            → 200，无需 token
https://dsh.zhongmengdong.tech/?token=…    → 303 → 200（首次建 cookie）
```

浏览器实测（Playwright + Chromium）：

```
BODY: New Session | Plugins | Automation tasks | More | Workspaces | atomgit | …
ERR/WARN: 0
```

## 2. 组件清单

| 组件 | 位置 | 作用 | 恢复方式 |
|---|---|---|---|
| `labctl supervisor` | WSL systemd 用户服务 | 查平台、启实例、自愈、快照 | 系统自启 |
| `dsh web` | 容器 :3081 | Harness Web 服务 | 分片还原 + 启动自校验 |
| `dshgate` | 容器 :3090 | token→cookie，浏览器免 token | 仓库脚本 |
| `cloudflared` | 容器 `/opt/atomgit/tunnel/` | 命名隧道出口 | 37MB 分片自动拼装 |
| `dshstack.sh` | 容器 `~/cann_infinite/bin/` | 看门狗 | 仓库瘦身包 |
| `cann_infinite_slim.tgz` | contents API | 2.4MB 仓库瘦身包 | 每次自愈推送 |
| `dsh-home.tgz` | contents API | `~/.dsh` 快照（会话/插件/配置） | 缺失时铺回 |
| `opt-dsh.part-*` | contents API | dsh 依赖 188MB / 10 片 | dsh 缺失时拼装 |
| `cf.part-*` | contents API | cloudflared 37MB / 2 片 | 二进制缺失/过小时拼装 |

## 3. 关键能力实测

### 3.1 模型真的能跑（不是"页面能开"）

用无头浏览器完整走 UI：选工作区 → 输入 → 回车。

```
你: 你好，这是一条持久化测试消息，请回复 OK
AI: OK
Completed in 1s · Usage 9K tok · Cache hit 95% · 83 tok/s
```

服务端日志同时输出：

```
[llm-deepseek-api-key] model listing from https://api.deepseek.com/models loaded 2 model(s)
```

### 3.2 会话历史跨重启保留

```
重启前：~/.dsh/sessions/--opt-atomgit--/session-f1dd206f…/session.v4.jsonl.zstd  16KB  12:57
重启后：同一路径、同一时间戳、16KB，projcache 条目一并恢复
```

### 3.3 插件 + key 自动生效

```
$ dsh --profile web --dump-config | grep -A3 keenable
- id: keenable
  name: '@keenable/dsh-keenable'
  config:
    apiKey: >-
      keen_…（已配置）
```

（仓库为公开，key 在此文档中被省略。）

直连验证：

```
GET https://api.keenable.ai/v1/search?query=deepseek   （无 key）→ 401
同上            + Authorization: Bearer <key>          → 200 {"mode":"pro", ...}
```

### 3.4 cloudflared 缺失自动补齐

```
12:29:44  cloudflared 缺失/不完整（0 字节），上传 2 个分片
12:32:14  37846263 字节，cloudflared version 2026.12.0
```

### 3.5 四次零干预重启

| 轮次 | 起始 | 入口 200 用时 | 人工介入 |
|---|---|---|---|
| Cycle 6 | 真实回收 | 322 s | 无 |
| Cycle 7 | 真实回收 | 291 s | 无 |
| Cycle 8 | 真实回收 | 306 s | 无 |
| 冷启动 | 手动删除 `.dsh`/`.dshweb`/`.cloudflared`/`tunnel`/仓库 | 305 s | 无 |

冷启动那一轮最能说明问题：容器里**所有恢复源都被清空**，系统仍然在 5 分钟内把仓库、凭据、二进制、用户态、服务全部拉起来。

## 4. 仓库产物

```
cann_infinite/
├── bin/
│   ├── dshstack.sh         看门狗（web + 网关 + 隧道 + 缺 key 重启）
│   ├── dshgate.py          免 token 网关（token→cookie、Origin 改写、WS 转发）
│   ├── dshredirect.py      备选：302 入口
│   ├── cf-config.yml       Cloudflare ingress
│   └── 30-dshweb.sh        开机钩子
├── assets/
│   ├── dsh-parts/          188MB / 10 片
│   └── cf/                 37MB / 2 片
├── tools/labctl/           外部守护进程源码
└── docs/notebook-dsh/      本文档
```
