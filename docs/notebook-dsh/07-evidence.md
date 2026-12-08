# 07 · 证据层（原始命令与输出）

> 全部为本会话内实际执行的命令与其输出，未做修饰。密钥类内容以 `…` 省略。

---

## A. 平台与通道

### A1. 平台 API 迁移

```bash
$ curl -s -o /dev/null -w '%{http_code}' https://gitcode.com/aihub/api/v1/notebook/detail
404
$ curl -s https://gitcode.com/aihub/api/v1/notebook/detail | head -c 120
{ "error": true, "url": "https://gitcode.com/aihub/api/v1/notebook/detail", "statusCode": 404, ... }
```

浏览器抓包（Playwright `page.on("request")`）：

```
https://web-api.gitcode.com/aihub/api/v1/notebook/detail?__s=aihub
https://web-api.gitcode.com/aihub/api/v1/notebook/renewal-count?notebook_id=…&__s=aihub
https://web-api.gitcode.com/uc/api/v1/user/account-sessions?…&__s=aihub
```

新域名 + 浏览器头实测：

```bash
$ curl -H 'Origin: https://gitcode.com' -H 'Referer: https://gitcode.com/user/meipork/notebook/lab' \
       -H 'Sec-Fetch-Site: same-site' -H 'Authorization: Bearer <token>' \
       'https://web-api.gitcode.com/aihub/api/v1/notebook/detail?__s=aihub'
200 {"id":"16737","notebook_id":"a2806ac…","status":1,"access_url":"https://aihub-run.gitcode.com/…"}
```

缺浏览器头时：

```
418  <title>访问被拦截！</title>   (CloudWAF)
```

### A2. token 刷新

```
POST https://web-api.gitcode.com/uc/api/v1/user/token/refresh?refresh_token=…&__s=aihub  → 200
POST https://gitcode.com/uc/api/v1/user/token/refresh?refresh_token=…                    → 404
```

### A3. Jupyter 通道

```bash
$ curl -o /dev/null -w '%{http_code}' https://aihub-run.gitcode.com/online-action/<id>/api/status
200            # 实例在跑
502            # 实例已停
```

---

## B. dsh 认证与围栏

```
# 容器内直连 3081
纯 cookie（Host=127.0.0.1:3081）           → / 200 ；/api/remote.mux 404（路由不存在，fence 通过）
cookie + Host: <域名>                      → 401
cookie + Origin: https://<域名>            → 403
cookie + Host + Origin 均为域名            → 401
```

登录接口：

```
GET http://127.0.0.1:3081/?token=<正确>   → 303 + Set-Cookie: dsh-auth-…
GET http://127.0.0.1:3081/                → 401  "dsh web authentication required; reopen the URL printed by dsh web."
```

---

## C. 浏览器端到端

### C1. 修复前（反代/错误网关）

```
WS-OPEN  wss://…/proxy/3081/api/remote.mux
CONSOLE error  Failed to load resource: 403 (Forbidden)      ×N
CONSOLE error  [cordis-client-runner] syncing inspect providers failed: … HTTP 403
CONSOLE warning [connection] connection lost, retry #1 … #4
BODY: … Reconnecting…
```

### C2. 修复后（命名隧道 + 网关）

```
BODY: New Session | Plugins | Automation tasks | More | Workspaces | atomgit | …
ERR/WARN: 0
```

### C3. 模型可用性（UI 真实发消息）

```
你: 你好，这是一条持久化测试消息，请回复 OK
AI: OK
Completed in 1s   Usage 9K tok   Cache hit 95%   83 tok/s
```

服务端同期日志：

```
[llm-deepseek-api-key] model listing from https://api.deepseek.com/models loaded 2 model(s), skipped 0 row(s)
```

---

## D. 插件与 key

### D1. 配置生效（用户指定命令）

```bash
$ dsh --profile web --dump-config | grep -nE 'searchProvider|fetchProvider|keenable'
360:# == @deepseek-ai/dsh-base, patched by @keenable/dsh-keenable
364:    searchProvider: keenable
365:    fetchProvider: keenable
1252:# == @keenable/dsh-keenable, patched by /opt/atomgit/.dsh/profiles/web/cordis.patch.yml
1253:- id: keenable
1254:  name: '@keenable/dsh-keenable'
```

```yaml
- id: keenable
  name: '@keenable/dsh-keenable'
  config:
    apiKey: >-
      keen_…（略）
```

### D2. key 有效性

```bash
$ curl 'https://api.keenable.ai/v1/search?query=deepseek'            # 无 key
401
$ curl 'https://api.keenable.ai/v1/search?query=deepseek' -H "Authorization: Bearer keen_…"
200 {"query":"deepseek","mode":"pro","results":[{"title":"GitHub - deepseek-ai/DeepSeek-LLM:…"}]}
```

---

## E. 快照与恢复

### E1. 快照内容（带插件）

```
$ tar -tzf dsh-home.tgz | grep -c keenable
12
$ tar -xzOf dsh-home.tgz .dsh/profiles/web/package.json | head -5
{
  "name": "dsh-profile-web",
  "dependencies": { "@keenable/dsh-keenable": "github:keenableai/dsh-keenable" },
```

### E2. 会话跨重启

```
重启前：.dsh/sessions/--opt-atomgit--/session-f1dd206f…/session.v4.jsonl.zstd   16K  12:57
重启后：同一路径、同一 mtime、16K；storages/session_projcache 条目同步恢复
```

### E3. 空包防覆盖（保护生效）

```
WARNING 跳过覆盖 userdata.tar.gz（本地 54537383 B > 远端 26368048 B，疑似空快照）
INFO    已同步用户态快照 52.01 MB
```

### E4. 恢复后自动采集（门禁修复）

```
11:07:43 已同步用户态快照
11:07:44 → dsh-home.tgz 1.4MB（含 keenable 12 项）
```

---

## F. cloudflared

### F1. 截断的下载

```
-rw-r--r--  1 atomgit atomgitgroup  2105344  Dec  8 10:22  /opt/atomgit/tunnel/cloudflared   # 2.0MB，坏
/tmp/cfck.sh: line 3: /opt/atomgit/tunnel/cloudflared: Permission denied
```

### F2. 分片补齐（自动）

```
12:29:44  cloudflared 缺失/不完整（0 字节），上传 2 个分片
12:32:14  37846263 字节
          cloudflared version 2026.12.0 (built 2026-12-03T14:52Z)
```

---

## G. 零干预重启（原始轮询输出）

```
# Cycle 6
12:29:45 502 → 12:34:49 200        CYCLE6 READY after 322 s

# Cycle 7
02:08:01 502/530 … → 02:12:53 200  CYCLE7 READY after 291 s

# Cycle 8
02:15:50 502/530 … → 02:20:53 200  CYCLE8 READY after 306 s

# 冷启动（手动清空 ~/.dsh、~/.dshweb、.cloudflared、tunnel、仓库）
02:22:54 530 …      → 02:28:00 200  COLD READY after 305 s
```

冷启动后状态核查：

```
profiles: web          keenable: 存在        sessions: 8
api-key: 35 bytes      DEEPSEEK_API_KEY=sk-…（/proc/<pid>/environ 验证）
```
