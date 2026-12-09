# 13 · CANN 模式切换：9.1.0（判题机对齐）vs 9.2.1（省事）

## 1. 两种模式

| 模式 | 开关 | CANN | aclInit | 算子库 | 启动耗时 | 适用 |
|---|---|---|---|---|---|---|
| **judge**（对齐判题机） | `SKIP_JUDGE=0` | 9.1.0（装到 `/home/developer/Ascend`） | ✅（9.2.1 DVPP 兜底） | ✅（910b-ops 装到 9.1.0） | ~5 min | 需要与判题机逐位一致 |
| **simple**（省事，默认） | `SKIP_JUDGE=1` | 9.2.1（镜像自带） | ✅ 原生 | ✅ 完整 5.7G | **~40 s** | 日常开发、跑算子 |

## 2. 当前选择：simple（9.2.1）

理由：
- 9.2.1 **原生完整**（`libacl_dvpp*` 齐全、ops 6 子包 5.7G），不需要任何兜底
- `aclInit` 直接返回 0，`get_soc_name()` 认得出 `Ascend910B4`
- 启动从 ~5 分钟降到 **~40 秒**（不装 toolkit、不装 2.3G ops）
- 与判题机差异只在**版本号**，算子 API 与编译流程一致

实测（9.2.1）：

```
acl.init()            → 0
acl.rt.set_device(0)  → 0
get_soc_name()        → Ascend910B4
libopapi.so 里 aclnn* 符号 → 82 个
acl.op.execute / cast 可用
```

## 3. 怎么切回 9.1.0

改 `config.yaml`：

```yaml
bootstrap:
  env:
    SKIP_JUDGE: "0"      # 0 = 装 9.1.0；1 = 用 9.2.1
```

然后 `systemctl --user restart labctl`，下次实例重建即生效。

前置条件：PVC 上要有 ops 包

```
/opt/atomgit/artifacts/cann910b-ops.run    2.3 GB
```

没有的话 bootstrap 会跳过 ops 安装并告警。

## 4. 9.1.0 模式的三个已知坑（已修）

### 坑 1 · DVPP 缺失

9.1.0 的 aarch64 toolkit 包**不含** `libacl_dvpp*.so`（逐子包检查 29 个 run 文件，全部没有）。

解法：`LD_LIBRARY_PATH` 里把 `/usr/local/Ascend/cann-9.2.1/lib64` 排在 9.1.0 之后做兜底。

### 坑 2 · 占位软链导致 ops 安装走卸载分支

```bash
ln -s .../cann-9.2.1/.../ops_legacy  $KERNEL_DIR/ops_legacy
```

安装器见到同名目录 → 认为"已装同版本" → 走卸载 → 找不到
`share/info/ops_*/script/opp_uninstall.sh` → `ERR_NO:0x0080` 整体失败。

解法：安装前删掉所有同名软链/占位目录。

### 坑 3 · 装完必须校验 7 个子包

```
ops_legacy ops_math ops_nn ops_transformer ops_ras ops_cv ops_oam
```

`parity_env.sh` 里逐个 `[ -d ] && [ ! -L ]`，少于 7 个告警。

## 5. ops 包获取

```bash
curl -H "Referer: https://www.hiascend.com/" \
  -o /opt/atomgit/artifacts/cann910b-ops.run \
  https://ascend-repo.obs.cn-east-2.myhuaweicloud.com/CANN/CANN%209.1.0/Ascend-cann-910b-ops_9.1.0_linux-aarch64.run
```

- 2.3 GB，装到 PVC（重启不丢）
- 安装约 141 秒（ops-legacy 展开 3.0 GB）
- 包名是 `910b-ops`，**不是** `kernels`

## 6. 文件位置

| 内容 | 路径 |
|---|---|
| 模式开关 | `config.yaml` → `bootstrap.env.SKIP_JUDGE` |
| 实现 | `container/parity_env.sh`（`SKIP_JUDGE` 分支） |
| 环境注入 | `labctl/supervisor.py` → `_boot_env()` 把 `bootstrap.env` 拼成 `VAR=VAL` 前缀 |
| ops 包缓存 | `/opt/atomgit/artifacts/cann910b-ops.run` |
