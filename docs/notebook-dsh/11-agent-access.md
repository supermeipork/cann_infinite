# 11 · 原生 SSH 与「给别的 AI 调用」

两个独立入口，都跑在同一个 Cloudflare 命名隧道上。

```
dsh.zhongmengdong.tech   → 3090  dsh web（人用）
nb.zhongmengdong.tech    → 7681  ttyd  Web 终端（浏览器）
api.zhongmengdong.tech   → 7788  agent-api（程序/AI 用，HTTP+JSON）
ssh.zhongmengdong.tech   → 2222  sshd-paramiko（原生 ssh 协议）
```

---

## 一、原生 SSH

### 为什么不是 openssh-server

容器镜像的 apt 源里没有该包：

```
$ sudo apt-get install -y openssh-server
E: Package 'openssh-server' has no installation candidate
```

Alpine 的 `dropbear` 是 musl 动态链接，追下去要 `libz.so.1` + `libutmps.so.0.1` + musl loader
一整串（实测仍报 `Error relocating: deflateEnd symbol not found`），维护成本高。

**最终方案：paramiko 写一个 SSH 服务器**（`bin/sshd-paramiko.py`，约 180 行）。

- 纯 Python，无系统依赖，装进现有 `/opt/venv`
- 支持密码认证、`exec` 通道、交互式 PTY（`vim`/`top` 可用）
- host key 自动生成在 `~/.dshweb/ssh_host_rsa_key`，随快照保留（客户端不会每次告警换 key）

### 客户端配置

隧道是**出站**的，所以公网 SSH 需要客户端做一次 TCP 转发（免费、一次性）：

```bash
# 1. 装一次 cloudflared（各平台都有二进制）
# 2. 写进 ~/.ssh/config
Host nb
  HostName ssh.zhongmengdong.tech
  User atom
  ProxyCommand cloudflared access ssh --hostname %h
  ServerAliveInterval 30
```

然后：

```bash
ssh nb 'uname -a'          # 非交互式命令
ssh nb                     # 交互式 shell
```

实测输出：

```
NATIVE_SSH_OK
atomgit
aarch64
```

### 备选：不装 cloudflared

```bash
# 客户端跑一个本地监听，再用普通 ssh 连本地端口
cloudflared access tcp --hostname ssh.zhongmengdong.tech --url 127.0.0.1:2222
ssh -p 2222 atom@127.0.0.1
```

### 凭据

| 项 | 位置（容器内） |
|---|---|
| 用户名 | `atom` |
| 密码 | `atom`（`~/.dshweb/ssh-pass`；清空该文件即免密） |
| host key | `~/.dshweb/ssh_host_rsa_key` |

三者都会随快照恢复（`state_sync.sh restore`）。

---

## 二、给别的 AI / 程序调用（HTTP API）

SSH 对 AI 不方便（要交互、要装客户端）。所以另开一个 **JSON API**：

```bash
BASE=https://api.zhongmengdong.tech
# 无鉴权，直接调用
```

| 端点 | 方法 | 作用 |
|---|---|---|
| `/health` | GET | 存活探测 |
| `/exec` | POST | 执行命令 `{cmd, cwd?, timeout?}` → `{rc, stdout, stderr, ms}` |
| `/write` | POST | 写文件 `{path, content_b64, mode?}` |
| `/read` | GET | 读文件 `?path=&max_bytes=` → base64 |
| `/list` | GET | 列目录 `?path=` |

### 示例

```bash
curl -s $BASE/exec \
  -H 'Content-Type: application/json' \
  -d '{"cmd":"uname -m; ls ~/work | head"}'
```

```json
{"ok": true, "rc": 0, "stdout": "aarch64\n...", "stderr": "", "truncated": false, "ms": 113}
```

写文件（Python 侧）：

```python
import base64, requests
requests.post(f"{BASE}/write",
  headers={"Authorization": f"Bearer {TOKEN}"},
  json={"path": "~/work/a.py",
        "content_b64": base64.b64encode(b"print('hi')").decode()})
```

### 设计取舍

- **只有 4 个动作**：执行 / 读 / 写 / 列目录。够 AI 干活，攻击面小。
- **超时 + 输出截断**：单次最多返回 200KB，命令默认 120s 超时，防打爆内存。
- **不暴露 shell 会话**：每次调用独立 `bash -lc`，无状态，适合 AI 反复调用。
- **只在隧道内**：8080 级别端口不直接对公网开放，全部经命名隧道。

---

## 三、四种入口怎么选

| 场景 | 用哪个 |
|---|---|
| 你自己敲命令、跑 vim | Web 终端 `nb.`（零安装）或 SSH `ssh nb` |
| 另一个 AI 批量执行/读写文件 | HTTP API `api.` |
| 需要 scp/sftp/端口转发 | 当前不支持（sshd-paramiko 未实现），用 API 的 /read /write 代替 |
| 只在局域网/本机调 | `labctl exec`（走 Jupyter 内核通道） |

---

## 四、安全提示

- `api-token` / `ssh-pass` 存在容器内 `~/.dshweb/`，**不会进 Git 仓库**（仓库是公开的）
- 密码是 basic/明文口令，靠 HTTPS 与隧道保护；建议用长随机串
- 终端即容器本体，`rm -rf` 会生效

---

## 五、性能实测（2026-12-09）

| 场景 | 延迟 | 说明 |
|---|---|---|
| API 首次调用（新建 TLS） | **1.05 s** | 含 TCP+TLS 握手 |
| API keep-alive 复用 | **0.45 s** | 推荐：AI 侧用 `requests.Session` |
| 容器内执行耗时 | **1~2 ms** | 已从 115ms 优化：`bash -c` → `bash -lc` |
| 并发 10 请求 | 总 1.13 s | 服务端可并发，瓶颈在隧道往返 |

关键优化：
```python
# 之前：bash -lc 会加载 login profile，115ms
# 现在：bash -c 只有 2ms
subprocess.run(["/bin/bash", "-c", cmd])
```
需要 profile 环境时传 `{"cmd": ..., "login": true}`。

网络那 ~450ms 是「中国 → Cloudflare 边缘 → 隧道 → 容器」的固有往返，除非上 Cloudflare Argo Smart Routing（付费）或自建国内中转。
