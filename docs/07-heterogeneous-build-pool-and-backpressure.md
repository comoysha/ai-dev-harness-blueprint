# 07 · N 机优先级异构构建池与双层资源背压

在本地持久化热现场架构中，单台主力 Mac 宿主机虽然能优雅承载 5～6 个全栈项目的开发与热验收，但**一旦多个项目同时触发 Xcode / Gradle 原生打包，单机内存与 CPU 很快就会触顶**。

本章介绍如何将手头的闲置 Mac / 工作站组合成一台**N 机优先级异构构建池**，以纯标准库调度器实现弹性溢流、资源背压保护、共享缓存自愈与受控私有输入流式脱敏。对应参考实现见 [`reference/build-pool-scheduler/`](../reference/build-pool-scheduler/)。

---

## 一、混合节点拓扑与调度模式

构建池按统一 FIFO 队列接收编译任务，并将「本机直调」与「远程 SSH 执行」抽象成一致的 `BuildNode` 接口：

```mermaid
flowchart LR
    Queue["统一 FIFO 构建队列 (pool 优先级顺序)"]
    Sched["BuildPoolScheduler (能力匹配 + 双层资源背压)"]
    NodeFast["node-fast (transport=ssh, ios + android, 优先级 1)"]
    NodeMac["node-mac (transport=local, ios, 优先级 2)"]
    Artifact["签名产物 (.ipa / .apk) + 流式脱敏回执"]
    Device["真机 / OTA 安装页验收"]

    Queue --> Sched
    Sched -->|"首选健康且内存充裕节点"| NodeFast
    Sched -.->|"node-fast 冷却或内存不足 (auto 自动溢流)"| NodeMac
    NodeFast --> Artifact
    NodeMac --> Artifact
    Artifact --> Device
```

- **混合传输抽象（`local` + `ssh`）**：
  - `local` 节点直接在当前宿主机运行构建命令；
  - `ssh` 节点通过 `ssh -o BatchMode=yes <ssh_target> ...` 无交互远程投递，避免密码提示卡死后台队列。
- **两种调度模式（`schedule_mode`）**：
  - **`auto`（默认自动溢流）**：按 `pool` 声明顺序依次匹配「启用状态 + 目标能力（`ios` / `android`）+ 未处于冷却期 + 实时内存余量达标」的节点，首选节点压力大时平滑顺延至下一个健康节点；
  - **`locked`（锁定单机 Fail-Closed）**：用于排查特定机器工具链差异或验证指定节点签名环境。若锁定节点离线、缺少目标能力或内存不足，**立即阻断报错，绝不偷偷溢流到其他节点**。

---

## 二、双层资源背压（防止把主力机打死）

仅靠「队列串行」无法防止其他正在跑的 Docker、模拟器或开发任务把构建机内存吃空。底座引入**双层资源背压**（见 [`BuildPoolScheduler.select_node`](../reference/build-pool-scheduler/build_pool.py)）：

1. **第一层：发单前实时内存余量快检（`probe_headroom`）**
   - 派单前探测目标节点实时可用内存（`free_mb`）并与节点声明的最低安全水位（`min_free_mb`）比对；
   - 余量不足时**直接拒绝在该节点起构建**，不强行触发系统 Swap 假死或 OOM 误杀其他热验收测试台。
2. **第二层：15 分钟 `ResourceBlocked` 冷却窗口**
   - 一旦某节点因内存不足被判定为 `ResourceBlocked`，立即原子持久化冷却截止时间（默认 **`900s` = 15 分钟**）；
   - 冷却期内后续任务在 `auto` 模式下直接跳过该节点并顺延给池内其他节点，**避免高频重复 SSH 探活进一步雪上加霜**；
   - 15 分钟窗口到期后自动恢复首选探测，实现无人工介入的弹性自愈。

---

## 三、工具链指纹共享缓存与脏缓存单次干净重试

原生移动端编译最大的耗时黑洞是重复全量编译依赖。底座在构建节点上按**三重指纹**隔离共享增量缓存桶：

```text
cache_key = sha256(canonical_json({
    "repo_id": "acme-app",
    "recipe_name": "production-ipa",
    "toolchain_sha256": "<xcode/gradle/sdk 版本指纹>"
}))[:24]
```

- **同项目 + 同配方 + 同工具链指纹**：跨分支共享增量缓存，大幅缩短二次编译耗时；
- **工具链升级**：`toolchain_sha256` 自动变化，天然隔离旧产物缓存，杜绝跨版本二进制不兼容；
- **脏缓存单次干净重试状态机（`execute_with_cache_retry`）**：
  1. 首次带增量缓存构建若成功，直接交付产物；
  2. 若失败且错误特征被识别为脏缓存问题（如陈旧模块映射、损坏的预编译索引），自动调用 `invalidate_cache(cache_key)` 清空该缓存桶，并执行**最多 `1` 次 `clean=True` 干净重试**；
  3. 若干净重试仍然失败，或首次失败本身属于确定性业务代码编译错误，**不再无效重试**，立即 Fail-Closed 抛出脱敏后的 `BuildError`。

---

## 四、跨机构建产物派发、干净 Worktree 与流式日志脱敏

### 1. 跨机构建产物派发真机测试

当远程节点（如 `node-fast`）编出签名 `.ipa` / `.apk` 后，产物与构建回执同步回传至调度主节点：
- 执行与本机构建完全一致的 `client-env-contract` 包内配置核验（双哈希防 TOCTOU + 确认 `api_url` / `build_commit`）；
- 通过后直接挂载至内部 OTA 安装页，人类在外出手机上一键无线安装，全程无感知产物究竟来自哪一台构建机。

### 2. 正式主包临时干净 Worktree

打正式主包（主线发版包）时，**严禁借用任何正在开发中的任务 Worktree 或主 checkout**。调度器从 `origin/main` 检出一次性的临时干净 Worktree 完成编译、签名与回执归档，完成后自动销毁，确保发版产物 100% 可复现、零脏文件污染。

### 3. 受控私有输入白名单与流式日志脱敏

正式签名构建不可避免需要注入证书密码、Team ID、API Token 等私有构建输入。底座执行双重约束：
- **授权白名单约束**：仅读取受控白名单文件声明的私有输入键名与值，严禁整包透传宿主机环境变量；
- **流式分片边界脱敏（`StreamLogRedactor`）**：构建输出按字节/文本分片流式经过脱敏器；脱敏器内部按最长密钥长度保留一个滑动尾部缓冲区（`_carry`），**即使某个私钥/口令恰好被 stdout 缓冲区劈成两半跨两个分片输出，也能 100% 完整识别并替换为 `[REDACTED]`**；
- **单行脱敏摘要（`format_build_error`）**：抛出的 `BuildError` 同样经脱敏器清洗并压平为有界单行摘要，确保即使发进看板评论或 IM 通知，也不会泄露任何敏感凭据或长篇原始堆栈。
