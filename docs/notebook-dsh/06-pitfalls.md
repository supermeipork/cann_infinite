# 06 · 失败教训与坑（15 条，全部真实发生）

格式：**现象 → 根因 → 修法 → 引入的防护**。

---

## 坑 1 · WebSocket 握手成功却永远 Reconnecting

- **现象**：页面一直 `Reconnecting…`；服务端只有一行 `[gateway] ws upstream failed`。
- **根因**：`tornado.websocket.websocket_connect(url, headers=...)` —— **没有 `headers` 这个参数**（Tornado 6.x 的签名里没有）。每次都抛 `unexpected keyword argument`，网关直接 close。
- **修法**：改传 `HTTPRequest`：
  ```python
  req = tornado.httpclient.HTTPRequest(url, headers=headers, connect_timeout=20, request_timeout=0)
  await tornado.websocket.websocket_connect(req)
  ```
- **防护**：验证方式从"WS 握手成功"改为"浏览器里 0 error + 页面进入工作区"。
- **教训**：`WS OK` 是最容易骗人的指标。

---

## 坑 2 · Jupyter 反代把所有 `/api/*` 打成 403

- **现象**：`/proxy/3081/` 页面 200，但 `/proxy/3081/api/remote.mux` → **403 forbidden**（9 字节 body）。
- **根因**：jupyter-server-proxy 出于安全，拦截代理路径里的 `/api`（防把 Jupyter 自身 API 暴露出去）。dsh 的功能全在 `/api/` 下。
- **修法**：放弃反代，改用 Cloudflare 命名隧道（真实域名，无中间层拦路径）。
- **教训**：路径前缀敏感的平台，"共享"一个反代入口往往不可行。

---

## 坑 3 · 网关转发后必然 401/403（fence 与 Host 绑定）

- **现象**：网关加 `Host` → 401；不加 → 403。怎么改都不对。
- **根因**：dsh 的会话 cookie 绑定**签发时的 Host**；同时 `/api` fence 要求 `Origin` 与 `Host` 同源。两跳代理不可能同时满足。
- **修法**：登录不带 Host（拿 cookie）→ 转发时把 `Origin`/`Referer` 改写成 `http://127.0.0.1:3081`，Host 用默认。
- **教训**：先做**三种组合的对照实验**，别猜。

---

## 坑 4 · 请求头大小写导致改写失效

- **现象**：`Origin` 改写写了，但 403 依旧。
- **根因**：代码里写的是 `if "origin" in headers`，而浏览器发的是 `Origin`（大写 O）。字典 key 大小写敏感。
- **修法**：遍历 `list(headers)`，`k.lower() in ("origin","referer")` 再改写。
- **教训**：HTTP 头名语义大小写不敏感，代码里必须自己归一化。

---

## 坑 5 · `fuser` 在这个镜像里根本不存在

- **现象**："先杀端口占用再启动"的代码全部静默失效；服务时好时坏。
- **根因**：`sudo: fuser: command not found`，而调用处写了 `2>/dev/null`，错误被吞。
- **后果**：旧 dsh 占着 3081，新 dsh `EADDRINUSE` 退出；**日志里是新进程的 token，服务的是旧进程** → 所有认证都 401，且看起来毫无道理。
- **修法**：`pkill -f "bin.js --profile web"`；并在启动后用 token 自检。
- **教训**：不要静默吞错，尤其是"清理"类命令。

---

## 坑 6 · 空快照覆盖好快照（**真实数据丢失**）

- **现象**：某次回收后 `~/.dsh/sessions/` 为空，用户的一段对话永久丢失。
- **根因链**：
  1. 我重启了守护进程，它认为"本代已 bootstrap"，**跳过了恢复**；
  2. 采集逻辑照常执行，把新 Pod 的**空状态**（1.1KB）上传覆盖了本地 365KB 的好快照；
  3. 旧 Pod 已销毁，无副本。
- **修法 + 防护**：
  ```python
  if local.exists() and local.stat().st_size > len(data) * 1.2:
      log.warning("跳过覆盖（疑似空快照）"); continue
  if self._restored_at == 0: return          # 没恢复过就不采集
  if now - self._restored_at < 60: return    # 恢复后 60s 内不采集
  ```
- **教训**：**备份系统本身可以成为数据丢失的元凶**。任何"覆盖写"都必须有合理性校验。

---

## 坑 7 · `booted_gen` 卡住导致一周不采集

- **现象**：12/1 之后快照再没更新；期间新装的插件、新会话全都没进备份。
- **根因**：同步门禁要求 `booted_gen == 当前代次`，而 `booted_gen` 停在 12/1 的旧值（服务重启后不再更新），条件永远不成立。
- **修法**：去掉 `booted_gen` 比对，只保留"实例 open + 已恢复 + 间隔"。
- **教训**：门禁条件越多，越容易永久卡死且**没有任何报错**。要给它一条"心跳"日志。

---

## 坑 8 · 隐藏目录 `.cloudflared` 无法通过 contents API 创建

- **现象**：凭据 PUT 全部 400，隧道一直"缺少凭据"。
- **根因**：`PUT /api/contents/.cloudflared` 返回 `{"message":"Cannot create file or directory '/.cloudflared'"}`——Jupyter 拒绝创建隐藏目录。
- **修法**：改成非隐藏目录 `cfstate/`，并在 cf-config 里写绝对路径 + `TUNNEL_ORIGIN_CERT`。
- **教训**：把"目录不存在"和"目录被拒"区分开——一个是 500，一个是 400 带 message。

---

## 坑 9 · 平台 API 换域名（`gitcode.com` → `web-api.gitcode.com`）

- **现象**：`GET /aihub/api/v1/notebook/detail` 突然 404（JSON 错误体），守护进程彻底失明；实例到期无人重启，一周打不开。
- **误判**：我一开始断言"接口下线"，其实**路径没变、域名变了**，而且必须带 `?__s=aihub` + 浏览器头（`Origin`/`Referer`/`Sec-Fetch-*`），否则 CloudWAF 直接 `418 访问被拦截`。
- **定位方法**：Playwright 打开 notebook 页面，`page.on("request")` 抓真实 XHR → 一眼看到新域名。
- **修法**：`api.base`、`api.origin`、refresh URL 全部指向 `web-api.gitcode.com`，并加 `__s=aihub`。
- **教训**：404 不等于"功能没了"。**抓一次真实浏览器请求**胜过任何猜测。

---

## 坑 10 · token 刷新还在旧域名

- **现象**：API 修好后仍隔一天就失联（access_token 24h 过期）。
- **根因**：`client.py` 的 refresh 用的是 `self.origin`（仍是 `gitcode.com`）→ 404 → 刷新失败 → 全链路 401。
- **修法**：refresh 改用 `self.base`，并把 `api.origin` 一并改。
- **教训**：迁移时**所有**拼接 URL 的地方都要过一遍（`grep -rn "gitcode.com"`）。

---

## 坑 11 · cloudflared 下载被截断，且没有任何报错

- **现象**：隧道永远起不来，`Error 1033`；二进制只有 **2.3MB**（正常 37MB）。
- **根因**：ghfast 镜像断流，`curl` 仍返回成功；`chmod +x` 后 exec 报 `Text file busy` / 直接崩。
- **附带问题**：一个卡住的 `curl` 进程持续写同一文件，导致替换时 `Text file busy`。
- **修法**：
  1. 下载后**校验大小 ≥20MB**，不够就换镜像（ghfast → gh-proxy → GitHub 原站）；
  2. 最终方案：37MB 二进制**切两片入库**，恢复时拼装；
  3. 替换前 `pkill` 掉占用进程，用 `mv` 而非覆盖写。
- **教训**：**下载完成 ≠ 内容完整**。

---

## 坑 12 · 陈旧 `stack.pid` 让新 Pod 以为"已在运行"

- **现象**：新 Pod 起来后看门狗根本不启动，端口全空。
- **根因**：`stack.pid` 存在 PVC 上，跨 Pod 保留；`kill -0 <pid>` 在新 PID 命名空间里可能命中别的进程。
- **修法**：校验 `/proc/<pid>/cmdline` 里是否含 `dshstack`，否则视为陈旧并重来。
- **教训**：PID 文件跨容器边界没有意义。

---

## 坑 13 · 启动前无条件铺回快照 → 新配置被冲掉

- **现象**：刚在 `cordis.patch.yml` 里配好插件 key，一重启就变回 `disabled: true`。
- **根因**：`start_web()` 每次启动都 `tar -xzf dsh-home.tgz` 覆盖 `~/.dsh`。
- **修法**：仅当 `~/.dsh/profiles/web` 不存在时才铺回。
- **教训**：**"恢复"和"启动"要分开判断**，不能无脑执行。

---

## 坑 14 · 恢复流程遇到 413 直接中断

- **现象**：`PUT labstate/userdata.tar.gz -> 413`，随后整个恢复函数抛出，`~/.dsh` 永远不恢复。
- **根因**：大包（54MB）超过 contents API 上限，且推送代码没有容错。
- **修法**：小文件优先（`dsh-home.tgz`、`api-key`），每项单独 try/except，大包失败只告警。
- **教训**：恢复流程里**任何单点失败都不能中断整体**。

---

## 坑 15 · 用 `pgrep/pkill -f` 匹配到自己

- **现象**：命令"没有任何输出，直接断开"；日志里连报错都没有。
- **根因**：`pgrep -f 'dshgate'` / `pkill -f 'bin.js --profile web'` 会匹配到**正在执行这条命令的 shell**（因为 shell 的 cmdline 里包含同样的字符串），于是把自己杀掉。
- **修法**：
  - 用变量拼接规避：`P="dsh""gate"; pkill -f "$P"`；
  - 或把逻辑写进独立 `.sh` 文件，再 `bash /tmp/x.sh`（此时进程名是 `bash`，不含关键字）。
- **教训**：**自杀式 pkill** 是本项目里最高频的"神秘空输出"来源，前后踩了 5 次以上。

---

## 附：一条元教训

> 本项目 80% 的排障时间花在**"看起来成功但实际没生效"**上：
> 握手成功但不通消息、下载成功但文件不全、启动成功但认证失败、采集成功但采的是空包、恢复成功但恢复的是旧配置。
>
> 所以每条链路的验收标准都必须是**端到端的行为**，而不是中间步骤的返回值。

---

## 坑 16 · 文件在，但注册表没登记 → UI 里"什么都没有"

- **现象**：恢复后 `sessions` 目录有 9 个会话、`node_modules/@keenable` 也在，但 UI 显示"没有会话""插件未安装"。
- **根因**：dsh 的"数据"和"索引"是两份东西：
  - 会话正文在 `sessions/<proj>/session-*/session.v4.jsonl.zstd`
  - 但列会话读的是 `storages/workspace.json` 的 `sessionIds`
  - 插件文件在 `profiles/web/node_modules/`，但加载读的是 `package.json` 的 `dsh.profile.bundles`
  两份索引一旦被覆盖成旧版，数据全在也"看不见"。
- **修法**：写了 `dsh-registry-repair.py`，每次启动前：
  - 扫 `sessions/` 重建 `workspace.json`（**必须带 `createdAt`/`updatedAt`**，否则 session controller 抛 `typert gateway` 错误）
  - 扫 `profiles/web/node_modules/@*`，把存在但未登记的插件补进 `dependencies` + `bundles`
- **教训**：**"数据存在"不等于"系统可见"**。快照能保存文件，保存不了引用关系；引用关系必须单独校验并自愈。

---

## 坑 17 · 每 60 秒白传 2.4MB（自愈太勤）

- **现象**：30 分钟里"上传瘦身仓库"26 次（62MB）、"已同步用户态快照"14 次（≈600MB）、cloudflared 凭据 78 次。
- **根因**：
  1. 自愈循环每 60s 无条件重推仓库包；
  2. 打包用 `tar` 带 mtime，**同样的内容每次字节都不同**，简单哈希去重无效；
  3. 采集不看远端是否变化，每次都全量拉。
- **修法**：
  - 对**仓库文件内容**做哈希（忽略 mtime/.git/大资产），内容不变就跳过打包与上传；
  - 采集前先查远端的 `size`，与本地一致就跳过下载；
  - 大包 `userdata.tar.gz` 默认不再生成（`SNAPSHOT_FULL=1` 才打）；
  - 健康时自愈心跳从 60s 降到 300s（入口不通时立刻归零触发）。
- **效果**：30 分钟内仓库上传 26→0、cloudflared 上传 78→0、采集流量 ≈600MB→≈40MB。
