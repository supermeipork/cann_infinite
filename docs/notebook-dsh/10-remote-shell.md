# 10 · 远程操控（SSH-like）

> 需求：换一台电脑也能像 SSH 一样操控这个容器。

## 结论

| 方案 | 协议 | 现状 | 适用 |
|---|---|---|---|
| **A. Web 终端（ttyd）** | HTTPS + 浏览器 | ✅ **已上线** | 任何电脑/手机，零安装 |
| B. 真 SSH（openssh-server） | SSH | ❌ 镜像装不上（`no installation candidate`） | 需要静态 sshd 才能做 |
| C. 脚本化执行（labctl exec） | Jupyter kernel WS | ✅ 一直可用 | 自动化、批量、非交互 |

---

## A. Web 终端（推荐）

```
URL:   https://nb.zhongmengdong.tech/
用户:   atom
密码:   <见 ~/.dshweb/ttyd-pass（容器内），或问运维>
```

- 底层是 `ttyd`（静态二进制，1.4MB）拉起 `bash -l`
- 支持多标签窗口、滚动、粘贴、vim/top 等全屏程序（xterm.js）
- 容器用户 `atomgit`，`sudo -n` 免密 → 等价 root
- 走 Cloudflare 命名隧道，和 dsh 同一条出口，不需要公网 IP

### 实现要点

```yaml
# cf-config.yml
ingress:
  - hostname: dsh.zhongmengdong.tech
    service: http://127.0.0.1:3090     # dsh 网关
  - hostname: nb.zhongmengdong.tech
    service: http://127.0.0.1:7681     # ttyd
  - service: http_status:404
```

```bash
# 看门狗里（dshstack.sh）
ttyd -p 7681 -c "atom:$PASS" -W bash -l
```

DNS 需要一条 CNAME：

```bash
cloudflared tunnel route dns dsh1 nb.zhongmengdong.tech
```

### 换密码

```bash
# 容器内
echo '新密码' > ~/.dshweb/ttyd-pass
pkill -f "bin/ttyd"; bash ~/cann_infinite/bin/dshstack.sh start
```

密码文件会随快照恢复（`state_sync.sh restore` 会把它写回 `~/.dshweb/ttyd-pass`）。

---

## B. 为什么不是真 SSH

容器是精简镜像，`apt-get install openssh-server` 直接返回：

```
E: Package 'openssh-server' has no installation candidate
```

要真 SSH 有两条路，都不轻松：

1. **自备静态 sshd**：Alpine 的 `openssh-server` 是 musl 链接，需连同 musl loader 一起塞进容器，脆弱；
2. **换镜像**：平台的镜像列表固定，改不了。

因此当前用 ttyd 的 Web 终端替代——**体验接近 SSH**（真 bash、真 root），但不是 SSH 协议（不支持 scp/sftp/端口转发）。

如果确实需要 SSH 协议，可行方案是：在**你自己有公网 IP 的机器**上跑 sshd，让容器主动反连（`ssh -R`），把容器的 shell 暴露出来。这需要一台常开的中转机。

---

## C. 脚本化执行

我一直在用的控制通道：

```bash
python -m labctl.cli exec -- 'cmd1; cmd2'
```

走 Jupyter kernel 的 WebSocket，返回 stdout/stderr/rc。适合自动化，不适合交互式编辑。

---

## 注意

- ttyd 的 basic auth 是**明文口令 + HTTPS 传输**，暴力破解无锁定；密码请用长随机串
- 终端里就是容器本身：`rm -rf /` 也会生效，谨慎
- 容器每 2 小时重建，终端里的临时文件会丢；要持久化请放 `~/`（走快照）或提交到仓库
