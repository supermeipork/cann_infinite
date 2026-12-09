# 03 · 技术原理

## 1. 五个层次

```
L1 平台层   GitCode Notebook（2h TTL、Pod 重建、AIHub API）
L2 通道层   Jupyter 内核 WS + contents API（写文件/执行命令的唯一入口）
L3 环境层   CANN 9.1.0、Node 24、dsh 依赖树
L4 服务层   dsh web(3081)、dshgate(3090)
L5 出口层   cloudflared 命名隧道 → 固定域名
```

每一层都**独立失效**，且表现都是同一句话："页面打不开/一直转圈"。所以排障必须按层剥。

## 2. 我们能碰的接口只有两个

平台没有给你的容器任何"开机脚本"位置，能编程的只有 Jupyter：

- **Kernel WebSocket**：`wss://aihub-run.gitcode.com/online-action/<id>/api/kernels/<kid>/channels`
  ZMQ 协议，`execute_request` → `stream` / `execute_reply`，等价于在容器里跑 shell。
- **Contents API**：`GET/PUT /api/contents/<path>`，base64 传输，**单请求上限约 100MB**（曾遇到 177MB → 413）。

> 实测速度：`GET` 0.7–11 MB/s（不稳定），`PUT` 1.3–5.8 MB/s。这条窄带决定了**所有"备份/恢复"方案的天花板**。

## 3. dsh 的认证与围栏（这是最反直觉的一层）

dsh web 有两个独立机制：

### 3.1 一次性 token

启动时随机生成，打印成 `dsh web: https://…/?token=XXXX`，**不落盘**。
`GET /?token=X` → `303` + `Set-Cookie: dsh-auth-…`，之后靠 cookie 通信。

推论：**token 每次重启都变**，任何把 token 写进书签的方案都会在下次重启后 401。

### 3.2 browser-trust fence

`/api/*` 会校验请求的 `Host` 与 `Origin` 是否属于"受信 authority"（`--trusted-host`）。

实测三种组合（`curl`，容器内直连 3081）：

| 请求头 | 结果 |
|---|---|
| 仅 cookie（Host=127.0.0.1:3081） | `/` → 200，`/api/remote.mux` → 404（路由不存在，fence 通过） |
| cookie + `Host: <域名>` | **401**（会话与 Host 绑定，换了就失效） |
| cookie + `Origin: https://<域名>` | **403**（fence 判非本源） |
| cookie + `Host` + `Origin` 均为域名 | **401** |

**结论**：dsh 把会话绑定在签发时的 Host 上，同时又要求 Origin 与 Host 同源。所以**任何会改写 Host 的两跳代理都会失败**——这是我最初走弯路的地方。

### 3.3 WebSocket

`/api/remote.mux` 是 WS。用 Tornado 写网关时踩到：`websocket_connect(url, headers=...)` 这个签名**不存在**，正确写法是把 headers 塞进 `HTTPRequest`：

```python
req = tornado.httpclient.HTTPRequest(url, headers=headers, connect_timeout=20, request_timeout=0)
ws  = await tornado.websocket.websocket_connect(req)
```

写错的表现是：**握手成功、立刻断开**，前端无限 `Reconnecting…`——而服务端日志里只有一行 `ws upstream failed`。

## 4. 恢复时序（一次真实回收）

```
T+0     平台回收（2h 到点）
T+20s   守护进程发现 status 1→closed，发启动请求
T+23s   状态 2→open（新 Pod）
T+30s   ├─ 推仓库瘦身包 2.4MB（contents API）
        ├─ 推 Cloudflare 凭据 3 个小文件
        └─ 探测 ~/.dsh：缺失 → 推 dsh-home.tgz / api-key → 解包
T+40s   探测 dsh：缺失 → 推 188MB 分片 → tar -C / 解包 → 建 wrapper
T+3m    启动 dshstack：dsh web(3081) → 网关(3090) → cloudflared → 隧道注册
T+5m    入口 200
```

其中 CANN 安装在**后台并行**（150s），不阻塞入口可用。

## 5. 状态一致性：三份状态的优先级

| 状态 | 位置 | 生命周期 | 谁写 |
|---|---|---|---|
| 容器现场 | `~/.dsh`、`~/.dshweb` | 一次 Pod | dsh 自己 |
| 快照 | WSL `state/userdata/*` | 跨 Pod | 守护进程（每 120s 采集） |
| 仓库 | GitHub | 永久 | 人工 |

**规则**：
1. 新 Pod 起来 → 用快照恢复现场；
2. 现场存在时 → **不要**用快照覆盖（否则新配置/新会话被冲掉）；
3. 采集时 → **空包不许覆盖好包**（这条是血泪，见 06）。

## 6. Cloudflare 命名隧道

```yaml
tunnel: <uuid>
credentials-file: /opt/atomgit/cfstate/<uuid>.json
ingress:
  - hostname: dsh.zhongmengdong.tech
    service: http://127.0.0.1:3090
  - service: http_status:404
```

- `cloudflared tunnel login` 一次 → `cert.pem`（含 apiToken/zone/account）
- `tunnel create dsh1` → 凭据 json
- `tunnel route dns` → 固定 CNAME
- 之后只需 `tunnel --config … run`，域名永久不变

隧道是**出站连接**，容器没有公网 IP 也能用；Cloudflare 边缘负责 TLS 与解析。

---

## 7. CANN 910b ops 算子包（9.1.0）的持久化

判题机用的是 `Ascend-cann-toolkit_9.1.0` + `Ascend-cann-910b-ops_9.1.0` 两件套。
toolkit 早就在 bootstrap 里装了，**ops 是后补的**，它的持久化要点：

| 项 | 说明 |
|---|---|
| 包名 | `Ascend-cann-910b-ops_9.1.0_linux-aarch64.run`（2.38 GB，注意是 `910b-ops` 不是 `kernels`） |
| 下载 | 华为 OBS，**必须带 `Referer: https://www.hiascend.com/`**，否则 403 |
| 安装 | `./cann910b-ops.run --install --quiet --install-path=/home/developer/Ascend`，约 1m57s |
| 内部子包 | ops-legacy / ops-cv / ops-transformer / ops-ras |
| 落盘位置 | `cann-9.1.0/opp/built-in/op_impl/ai_core/tbe/kernel/ascend910b/ops_*`（opp 共 5.4 GB） |

### 为什么 2 小时重启会丢

```
/home/developer  →  overlay（容器层）      ← 重启即失
/opt/atomgit     →  PVC（数据盘，19T）    ← 持久
```

安装目录在 `/home/developer/Ascend`，属于 **overlay**，容器重建就没了。

### 已做的持久化

1. **把 run 包放上 PVC**：`/opt/atomgit/artifacts/cann910b-ops.run`（2.3 GB）
2. **bootstrap 增加安装步骤**（`container/parity_env.sh`）：

```bash
OPS_RUN=/opt/atomgit/artifacts/cann910b-ops.run
OPS_MARK="$JUDGE_HOME/opp/.../kernel/ascend910b/ops_transformer"
if [ ! -d "$OPS_MARK" ]; then
  "$OPS_RUN" --install --quiet --install-path="$JUDGE_ROOT"
fi
```

用**目录存在性**做幂等标记（不是文件大小/时间），装过就跳过。

### 重启后会发生什么

```
容器重建 → /home/developer 清空
  → bootstrap 装 toolkit（150s，走华为 OBS 下载）
  → bootstrap 装 ops（约 120s，走 PVC 本地文件，无网络依赖）
  → 两者都完成后 CANN 才与判题机一致
```

总耗时从原来的 ~150s 增加到 **约 270s**（多 2 分钟），但**不需要人工介入**。
