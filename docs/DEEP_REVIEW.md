# 深度评审记录（2026-11-29）

这份文档记录本次环境搭建中**实际踩到并修掉的问题**、**故障注入结果**和**实测数字**，
不是设计文档，是"下次别再踩"的清单。

---

## 一、故障注入（Chaos）结果

| # | 注入 | 结果 |
|---|---|---|
| 1 | `kill -9` supervisor | systemd 3 秒内拉起，无重复启动 ✅ |
| 2 | `state.json` 写成非法 JSON | 自动重建；因丢失 `booted_gen` 会重跑一次恢复（幂等） ✅ |
| 3 | 把 access_token 改成垃圾 | **发现 bug**：平台返回 400/425 而非 401，刷新逻辑没触发 ❌→已修 |
| 4 | 修完后重试刷新 | **发现设计错误**：刷新接口要求 Authorization 有效，过期后救不回来 ❌→改成提前刷新 |
| 5 | bootstrap 指向不存在的脚本 | 3 次重试（30s 间隔）→ 退避 60s → 记录 `boot_fail` ✅ |
| 6 | 手动 pause | 20 秒后被自动拉起（无维护模式，见待办） ⚠️ |

## 二、本轮修掉的 bug

| 级别 | 问题 | 修复 |
|---|---|---|
| P0 | 没有启动参数文件时永不重启 | 从 `detail.default_setting` 兜底构造 payload |
| P0 | token 过期后系统静默死亡 | 识别 400/425；**提前**在剩余 <2h 时刷新（刷新需有效 Authorization） |
| P0 | dsh 全命令无输出 | Node 20 没有 `import.meta.main`，CLI 静默跳过 → 装 Node 24 |
| P1 | 脚本上传被截断 | 改 `python3 write_bytes` + `bash -n` 校验，md5 对齐 |
| P1 | bootstrap 占用用户内核 | 改一次性内核，跑完 DELETE |
| P1 | 安装失败被当成成功 | rc 透传 + 3 次重试 + 指数退避 |
| P1 | 采集在 provisioning 期间触发 | 只在 `booted_gen==gen` 后采集；恢复后 15 分钟宽限 |
| P2 | 半截安装被跳过 | 改判 `opp/version.info` |
| P2 | `access_url` 带 `/lab` 拼 API 返回 HTML | 统一 `normalize_base()` |
| P2 | 大文件上传 413 | 切 20MB 分片 + 重试 + 内核分块兜底 |
| P2 | 快照把 dsh 分片吞进去（140MB） | 排除 `labstate/opt-dsh.*` |
| P2 | pip 增量含 `@ file://` 包 | 只保留 `name==version` |

## 三、实测数字

| 项目 | 数值 |
|---|---|
| 实例 closed → open | ~20s |
| CANN 9.1.0 安装（下载+解包） | 150s（OBS 37MB/s，1.2GB） |
| dsh 安装（Node 24 + npm 包） | ~200s |
| **并行后总部署** | **3 分 40 秒**（串行时 6 分 50 秒） |
| 用户态快照 | 92K（纯文件）/ 2.1MB（含 .dsh 会话与插件） |
| 上传速度（PUT） | 1.3–5.8 MB/s，单请求上限 ~100MB（177MB 被 413） |
| 拉取速度（GET） | 0.7–3.1 MB/s |

## 四、判题机 vs 本机（自检 11 项一致）

```
NPU 910B4 / AIC 20 / AIV 40 / HBM 32G / L2 168M / UB 192K   ✅
CANN 9.1.0 / 路径 /home/developer/Ascend/cann-9.1.0         ✅
Driver 25.5.1 / MindStudio 26.1.0 / ccec 路径               ✅
CPU 16 vs 24 核（flavor 限制）                              ⚠️
OS 22.04.5 vs 22.04.4（镜像底包）                            ⚠️
```

## 五、待办 / 已知缺口

1. **维护模式**：现在无法"我要关机"，supervisor 会立刻拉起。建议加 `state/PAUSE_SUPERVISOR`。
2. **稳定入口**：dsh web 每次重启 token 变化，隧道 60 分钟断。建议加固定密码的反代。
3. **dsh-purge 补丁**：63/90 未命中（dsh 0.2.2 与补丁目标 0.2.0 不同），只有 prompt 生效。
4. **apt 包不持久**：只在 `restore.d` 钩子里写 `apt-get install` 才会重装。
5. **快照 2 分钟窗口**：关机瞬间的改动可能丢。
6. **WSL 睡眠**：宿主不醒，没人拉起实例。

## 六、安全审计

- 仓库扫描：无 `sk-`、无 JWT、无 Cookie、无 `ghp_`/`github_pat` 字符串。
- `assets/dsh-home.tgz`：已剔除 `.credentials.yaml` / `logs/` / `cache/`。
- `tools/.gitignore`：排除 `state/`（登录态）、`browser-profile/`。
- 隧道 URL 内含 token，等同一次性口令，不要贴在公开渠道。
