# 12 · CANN 9.1.0 与判题机对齐（含 DVPP 缺口的解法）

## 1. 目标

判题机规格：`CANN 9.1.0` / `Driver 25.5.1` / `MindStudio 26.1.0` / `910B4`。
本地容器要在这四点上与之一致，且 `aclInit` 可用。

## 2. 现状：11 项一致，但 aclInit 失败

`parity_check.sh` 输出：

```
NPU 910B4 ✅   AI Core 20 ✅   Vector Core 40 ✅   HBM 32G ✅
L2 168M ✅     UB 192K ✅     CANN 9.1.0 ✅        Driver 25.5.1 ✅
MindStudio 26.1.0 ✅   ccec 路径 ✅   ASCEND_HOME ✅
CPU 24 vs 16 ⚠️        OS 22.04.4 vs 22.04.5 ⚠️
```

文件层面已经对齐，但：

```
python -c "import acl; acl.init()"
→ ImportError: libacl_dvpp.so: cannot open shared object file
```

## 3. 根因：9.1.0 的 aarch64 包里没有 DVPP

把 `Ascend-cann-toolkit_9.1.0_linux-aarch64.run`（1.2 GB）解开，逐个子包检查：

```
run_package/ 共 29 个子包
cann-acl-extend / cann-npu-runtime / cann-ncs / cann-dflow-executor …
→ 全部不含 libacl_dvpp*.so
```

对比 9.2.1：

| 项 | 9.1.0 | 9.2.1 |
|---|---|---|
| lib64 里 .so 数 | 150 | 179 |
| `libacl_*` 数 | 23 | 26 |
| `libacl_dvpp.so` | ❌ | ✅ |
| `libacl_dvpp_mpi.so` | ❌ | ✅ |
| `libacl_dvpp_op.so` | ❌ | ✅ |
| `opp/built-in/op_impl/dvpp` | ❌ | ✅ |

`opp/built-in/op_impl` 目录对比：

```
9.1.0:  aicpu  dpu
9.2.1:  ai_core  aicpu  dpu  dsa_core  dvpp  host_aicpu  host_cpu  vector_core
```

**结论：9.1.0 缺整整一层运行时组件，不是"版本不匹配"。**

## 4. 解法：用镜像自带的 9.2.1 库做 LD 兜底

关键洞察：**缺的是库文件，不是 ABI**。把 9.2.1 的 `lib64` 加到 `LD_LIBRARY_PATH` 尾部即可：

```bash
export LD_LIBRARY_PATH="\
/home/developer/Ascend/cann-9.1.0/lib64:\      # 9.1.0 优先
/usr/local/Ascend/cann-9.2.1/lib64:\           # 只补缺失的 DVPP
/usr/local/Ascend/driver/lib64:\
/usr/local/Ascend/driver/lib64/common:\
/usr/local/Ascend/driver/lib64/driver"
```

实测：

```
$ python -c "import acl; print(acl.init())"
RET 0        ← 成功
```

顺序至关重要：**9.1.0 在前**，否则会用到 9.2.1 的 `libascendcl.so`，行为就变了。

## 5. 副作用评估

| 风险 | 评估 |
|---|---|
| 会不会用到 9.2.1 的 ascendcl？ | 不会，9.1.0/lib64 里有 `libascendcl.so`，先命中 |
| 会不会用到 9.2.1 的 runtime？ | 不会，同上 |
| 只补 DVPP 三个库 + 它们的依赖 | 是，实测只命中 `libacl_dvpp*` / `libdvpp_op_base.so` |
| 编译器/ccec 受影响？ | 不受影响，走 `PATH` 与 `TOOLCHAIN_HOME` |

## 6. 已落地

1. `container/parity_env.sh`：`ENV_BODY` 里写入上述 `LD_LIBRARY_PATH`
2. `bin/dshstack.sh`：启动 dsh 时注入同样的路径
3. 两处都带注释指向本文档

## 7. 未解决 / 待确认

- **判题机是否有 DVPP**：未知。需要判题机执行
  `find / -name "libacl_dvpp.so" | head -3` 才能确认。
- 如果判题机**也没有** DVPP 但 `aclInit` 能过 → 说明它走别的初始化路径，应改为对齐它的环境变量。
- 如果判题机**有** DVPP → 说明它装的是另一套包（可能是 `nnae`/`nnrt`，OBS 上返回 403，需另行获取）。
