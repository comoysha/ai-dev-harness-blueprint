# ai-dev-harness-blueprint

**多项目 AI 研发确定性工程底座蓝图与零依赖参考实现（AI-Native Engineering Harness Blueprint）**——展示一名工程师如何依托一套物理只读、状态可控、人机权责分明的工程底座，在不失控的前提下并行推进 5～6 个多端全栈（Web / iOS / Android / 微信小程序 / Backend）项目。

> **关于本蒸馏仓（Distillation Notice & Cadence）**
>
> - **仓库定位**：本仓库是**公开工程蒸馏仓（Distilled Architecture Blueprint & Reference Implementations）**。作者日常驱动 20+ 多端项目的**私有生产底座真源代码未公开**；这里只沉淀经过真实高强度实战验证的核心架构决策、脱敏协作规则与可独立运行单测的 **Python 3 标准库零依赖参考实现**。
> - **更新节奏**：采用**每半个月～一个月一次的定期里程碑蒸馏机制**——新机制先在私有底座跑稳并量化验证收益，再成批次脱敏提炼同步至本仓，因此提交历史呈「低频、高密度批次演进」。
> - **当前成熟度**：截至 **`2026-12-21 · Batch v3`**，底座核心主干闭环（持久化热现场、四段式人机审测流、反轮询降本 Hook、只读运行态自举隔离、异构构建池与自清洁）已**接近完全体**；仍在私有底座推进中的外围拼图已在文末路线图显式标注 **`[待补充]`**。

---

## 全局架构与核心工程指标

当 AI 编码智能体能同时修改 5 个分支时，研发瓶颈早已不是“写代码的速度”，而是**环境漂移、验收重建成本、无效 Token 空转、合并误操作与人类注意力的碎片化**。解决这些问题靠的不是更长的 Prompt，而是把确定性约束写进代码闸门、声明式清单与持久化运行现场。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/01-harness-overview-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/01-harness-overview-light.png" />
  <img alt="全局主干架构与四段式人机协同闭环图" src="docs/assets/01-harness-overview-light.png" width="100%" />
</picture>

| 工程维度 | 核心量化事实 / 机制保障 | 对应证据与实现 |
|---|---|---|
| **单人并发规模** | 单份控制面声明式接入，日常并行驾驭 **5～6 个** Web / iOS / Android / 小程序 / Backend 项目 | [`docs/01`](docs/01-philosophy-and-boundaries.md) · [`project-manifest.example.json`](examples/project-manifest.example.json) |
| **Token 降本战绩** | 后台状态轮询无效提示词开销直降 **90%+**（消除生产基线中占总 `cache_read` **66.4%** 的空转黑洞） | [`docs/05`](docs/05-cross-harness-hooks-and-orchestration.md) · [`cross-harness-hook-adapter`](reference/cross-harness-hook-adapter/) |
| **验收现场成本** | 任务级持久化 Worktree + 独占端口槽位 + 初始化指纹缓存，做到**开发现场 = 热验收现场（零重建）** | [`docs/02`](docs/02-persistent-worktree-and-hot-acceptance.md) · [`worktree-lifecycle`](reference/worktree-lifecycle/) |
| **运行态自举安全** | `git archive` 无脏导出 + `chmod -R a-w` 物理只读快照 + 9 入口离线冒烟 + `current` 原子软链**秒级回滚** | [`docs/06`](docs/06-immutable-runtime-and-state-hygiene.md) · [`immutable-runtime-release`](reference/immutable-runtime-release/) |
| **审测与合并防线** | 独立代码审 `2` 次打回熔断 + 单端增量 UI 三态裁决防假绿 + 人类独占 `gate confirm` 六道硬核验 | [`docs/04`](docs/04-human-in-the-loop-and-guardrails.md) · [`merge-gate`](reference/merge-gate/) |
| **参考实现可验证性** | **7 组**零外部依赖 Python 3 标准库参考实现 + 自动化隐私/无 Emoji 守卫，**47 项**单元测试开箱即跑 | [`reference/`](reference/) · [`scripts/privacy_guard.py`](scripts/privacy_guard.py) |

---

## 八大核心工程支柱

### 1. 任务级持久化 Worktree、共创无损接棒与 14 天取消归档

- **真实痛点**：多数 AI 工具把工作目录绑定在「会话生命周期」，会话一结束临时目录就被销毁，端口、隔离库与运行中的测试台全部丢失；而探索型共创切入工程化交付时又容易因重开目录丢失现场。
- **确定性机制**：把工作区从会话生命周期解耦为**任务（Issue）生命周期**，固定映射到 `~/acme-app-wt-issue-17` 等可预测路径；按任务分配确定性端口槽位、隔离数据库副本、`setup_fingerprint` 初始化指纹缓存，并在回收前核验容器/宿主机进程归属。探索态支持人机自由共创占位、原地沉淀五段式 Spec+Plan 后无损交棒开发 Agent；取消任务前将未提交/未推送现场封存进 `cancel-archive/` 固定保留 **14 天**防丢活。
- **关键取舍**：在「本地持久化热验收现场」与「云端沙箱 + 本地重新拉起」之间，明确选择了更适合多端高频真机联调的前者，并用主库默认写保护与定期四组盘点清理兜底磁盘开销。
- **深入阅读**：[`docs/02-persistent-worktree-and-hot-acceptance.md`](docs/02-persistent-worktree-and-hot-acceptance.md) ｜ **参考实现**：[`reference/worktree-lifecycle/`](reference/worktree-lifecycle/)

### 2. 基于 Tailscale 私有组网的异地多端真机验收闭环

- **真实痛点**：并发推进多端项目时，人类不可能全天坐在工位插 USB 线逐台联调验收；分支包与测试环境一旦错连，验收结论就会失真。
- **确定性机制**：任务测试台由 `prepare` / `restore` 自动通过 Tailscale Serve 暴露私有 HTTPS 地址（如 `https://dev-box.example.ts.net:<port+10000>`），并在 `teardown` 时按排他精确匹配 Fail-Closed 自动 `unexpose`。内部 OTA 安装页提供的**分支包下载地址**与打进包内的**后端 API 地址**在构建前后通过双哈希防篡改与反向健康核验自动绑定；微信小程序采用「同源 H5 竖屏自动预览 + 分支体验版人工扫码」双层验收，Expo / React Native 按纯 JS 热重载与原生指纹变动分流交付。
- **关键取舍**：宁可放弃公网免配置匿名访问，也要把所有未合入主线的热测试台收敛在私有 Tailnet 边界内，并用包内环境契约杜绝“装错包测对接口”的幽灵问题。
- **深入阅读**：[`docs/03-remote-mobile-acceptance-over-tailscale.md`](docs/03-remote-mobile-acceptance-over-tailscale.md) ｜ **参考实现**：[`reference/client-env-contract/`](reference/client-env-contract/)

### 3. 四段式人机协同与权责分离（开发 → 审阅 → 增量 UI 测试 → 合并闸）

- **真实痛点**：让同一个 Agent 又写代码、又自审、又自测、又自合，等于没有防线；而让全量 E2E 回归或无边界死循环打回充斥流程，又会拖垮吞吐并制造“假绿”。
- **确定性机制**：主干拆成权限互不重叠的四段式流水线：
  - **开发 Agent（`in_progress`）**：在持久化 Worktree 写代码、跑相关测试并执行 `gate prepare`（同步主干、核对绑定影响、全量检查、起热测试台、暴露远程地址与待验收记录）。
  - **独立代码审（`agent_review`）**：防早停全量通读 Diff 并输出 P0/P1/P2 分级结构化 `local-code-review` 标记块；返工强制开启**全新会话 + 定点外科修改**；默认连续 **`2` 次**打回后第 `3` 次自动熔断转人工介入。另设**人类单向授权的「免审」快通道**（绝不跳过 `prepare` 与 `confirm`，且诚实保持 `code_reviewed=False`）。
  - **单端增量 UI 测试专员（`agent_test`）**：严格遵循**单 run 单端（`ios` 或 `web` / 小程序同源 H5）**，仓外目录执行最小增量断言并看图裁决（选择器最多自愈 `1` 次）；前置可测性红绿灯分诊，对无法自动化的纯硬件/扫码/支付/授权场景直接输出 `handoff_human` 并挂警示标签（**严禁写通过标记制造假绿**），仅实测通过才输出 `approved`，发现实质缺陷输出 `changes_requested`。
  - **人类 Owner（`in_review → done`）**：独占最终合并口令（「测试通过」或 PR 精确口令），`gate confirm` 严格核验操作者身份、时间单调性、PR `head_sha` 钉死与重叠重测，程序硬拦截任何 Agent 自批。
- **关键取舍**：牺牲了一部分“全自动静默合主干”的激进幻想，换取了零误合、可追溯、可随时在手机端拍板的工程安全感。
- **深入阅读**：[`docs/04-human-in-the-loop-and-guardrails.md`](docs/04-human-in-the-loop-and-guardrails.md) ｜ **规则范本**：[`code-reviewer.example.md`](rules/code-reviewer.example.md) · [`test-agent.example.md`](rules/test-agent.example.md) ｜ **参考实现**：[`reference/merge-gate/`](reference/merge-gate/)

### 4. 跨 Agent Harness 薄 Hook 适配、反轮询风暴治理（省 90%+）与左移观测

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/02-anti-polling-and-hooks-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/02-anti-polling-and-hooks-light.png" />
  <img alt="根治后台轮询风暴与跨 Harness 左移护栏图" src="docs/assets/02-anti-polling-and-hooks-light.png" width="100%" />
</picture>

- **真实痛点**：同一台宿主机往往并发运行多种编码工具（如 `codex` / `agy` 风格），协议各异导致规则极易漂移；更隐蔽的是，在对生产连续 **4 天、145 个真实 Agent 会话**做日志归因时发现：**总 `cache_read` 高达 14.17 亿 tokens，其中后台任务状态轮询竟吞噬了 9.41 亿（66.4%）**——每次只回传几字节进度，却触发整段长上下文全量重读。
- **确定性机制**（受 AI-native SDLC 体系化实践启发并落地）：
  - **薄协议适配 + 单一纯函数规则引擎**：全局按工具只安装一次，按目标文件路径（回退 `cwd`）动态反查受管仓库；同一套规则统一执行敏感路径保护、`apply_patch` `+` 行密钥扫描、高危命令拦截与显式理由逃生阀；
  - **双层反轮询风暴根治**：① 软规则精准隔离——仅对原生支持 `<SYSTEM_MESSAGE>` 异步唤醒的对话式 Harness 注入「转后台即结束回合静默等待」覆写规则，零污染其他同步阻塞 CLI；② 非 Git 目录前置 `PreToolUse` **60s 冷却硬闸**（在 `resolve_managed_repo` 反查之前执行，`kill`/`send_input` 永远放行，冷却期内拦截并注入明确纠偏指令），上线后后台轮询无效提示词开销直降 **90%+**；
  - **Build 期秒级左移快检与 30 天观测**：`PostToolUse` 用标准库 `ast.parse`（零 `__pycache__` 副作用）、JSON 语法检查、冲突标记扫描与受限超时单文件 `ruff` 快检（默认 `5s` / 上限 `15s`）在 1 秒内拦住低级错误；`hooks-stats.json` 按日聚合放行/拦截/缺工具并自动裁剪 30 天旧键，防止护栏静默失效。
- **关键取舍**：辅助 Hook 严格遵循 **Fail-Open**，绝不让护栏自身 bug 卡死编码工具；所有不可逆风险仍由终审 Fail-Closed 合并闸兜底。
- **深入阅读**：[`docs/05-cross-harness-hooks-and-orchestration.md`](docs/05-cross-harness-hooks-and-orchestration.md) ｜ **参考实现**：[`reference/cross-harness-hook-adapter/`](reference/cross-harness-hook-adapter/)

### 5. 底座自举安全：生产运行态只读快照隔离与原子回滚

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/03-runtime-and-build-pool-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/03-runtime-and-build-pool-light.png" />
  <img alt="底座自举只读运行态隔离与 N 机异构构建池拓扑图" src="docs/assets/03-runtime-and-build-pool-light.png" width="100%" />
</picture>

- **真实痛点**：底座既要 7×24 小时支撑全部项目的合并闸、桥接器与 Hook，又要允许 AI Agent 在分支上继续迭代底座自身；若守护进程直接指向开发主库，一次改到一半的语法错就能把线上所有任务同时搞挂。
- **确定性机制**：物理分离开发主库（`~/dev-platform`）与生产运行态目录（`~/.local/share/dev-platform/`），每次发布执行四步原子流水线：① `git archive` 纯净导出（剔除 `.git` 与脏文件，拒绝路径穿越）→ ② 字节码预编译后执行 `chmod -R a-w` 物理只读锁（保留 `+x`，不触碰同级 `browser/` 等可写存量数据）→ ③ 9 组核心 CLI 入口离线冒烟门禁（任一失败立即回退删除）→ ④ 临时软链 + `os.replace` 原子切换 `current` 并支持秒级回滚。
- **关键取舍**：强制约束守护进程与规则始终引用**逻辑路径 `current/`**，严禁调用 `Path.resolve()`，宁可多维护一层发布快照与回滚索引，也绝不让进程被钉死在旧快照或裸露于脏主库。
- **深入阅读**：[`docs/06-immutable-runtime-and-state-hygiene.md`](docs/06-immutable-runtime-and-state-hygiene.md) ｜ **参考实现**：[`reference/immutable-runtime-release/`](reference/immutable-runtime-release/)

### 6. N 机优先级异构构建池、双层内存背压与共享缓存自愈

- **真实痛点**：主力开发机能优雅承载多个热测试台，但一旦多项目并发触发 Xcode / Gradle 原生编译，单机内存与 CPU 会迅速打满甚至 OOM 误杀运行中的验收环境；重复全量拉依赖也极大拖慢真机交付节奏。
- **确定性机制**：抽象统一 `BuildNode` 接口（`local` 免 SSH 直调 + `ssh -o BatchMode=yes` 远程投递），按统一 FIFO 队列和 `pool` 优先级调度（`auto` 自动溢流 vs `locked` 单机锁定 Fail-Closed）。引入**双层资源背压**：派单前 `probe_headroom` 实时内存快检 + 触发 `ResourceBlocked` 后持久化 **15 分钟（900s）** 冷却窗口顺延其他节点。增量缓存按 **`(repo, recipe, toolchain_sha256)`** 三重指纹分桶共享，遇脏缓存仅清空该桶并最多做 `1` 次 `clean=True` 干净重试；正式主包使用一次性临时干净 Worktree；受控私有输入遵循白名单并通过带滑动尾部缓冲（`_carry`）的 `StreamLogRedactor` 拦截跨 stdout 分片劈开的私钥/口令。
- **关键取舍**：主动放弃“重型 K8s / 云端分布式构建集群”，用纯标准库调度器把身边闲置 Mac / 工作站编成零运维成本的弹性构建池。
- **深入阅读**：[`docs/07-heterogeneous-build-pool-and-backpressure.md`](docs/07-heterogeneous-build-pool-and-backpressure.md) ｜ **参考实现**：[`reference/build-pool-scheduler/`](reference/build-pool-scheduler/)

### 7. 单底座声明式配置、去影子 JSON 的长线多 Stage 编排与跨卡接力

- **真实痛点**：把构建脚本复制到每个仓库必然导致规则漂移；而维护本地 `longline_state.json` 跟踪大型多阶段任务，只要看板上有人取消、改派或重跑，状态就会立即分裂。
- **确定性机制**：所有工具逻辑全本机仅存一份，业务仓库只维护声明式 `project-manifest.json`（支持按端拆分为 `ios` / `android` 子清单），并由影响面路由器校验绑定差异说明与打包计划冲突。长线多 Stage 开发彻底废除本地影子 JSON，只认「看板实时父子状态 + 远端 `long/issue-<n>` 分支」两大真相源；定稿前用 4 条高消耗信号标尺防瞎拆，子卡初始放 `backlog` 防抢跑、父卡 `in_progress` 保活按 Stage 接收唤醒接力，并支持代码卡与免 PR 运维卡之间通过 `--after` 自动串联接力。
- **关键取舍**：只有必须进项目根目录的文件才划入**复制区（Copy Zone）**，其余全部通过共享入口与接入体检（`onboard check`）保持一致。
- **深入阅读**：[`docs/01-philosophy-and-boundaries.md`](docs/01-philosophy-and-boundaries.md) · [`docs/05-cross-harness-hooks-and-orchestration.md`](docs/05-cross-harness-hooks-and-orchestration.md) ｜ **参考实现**：[`reference/change-impact-router/`](reference/change-impact-router/) · [`reference/merge-gate/`](reference/merge-gate/)

### 8. 非对称故障策略、宿主机 24h 自清洁与人类注意力优先协议

- **真实痛点**：7×24 小时并发底座最大的隐形杀手不是单次崩溃，而是两种慢性失控：一是辅助功能报错反过来卡死研发主线或磁盘被常驻日志写爆；二是 AI 在手机端反复挤牙膏反问、贴上万行原始日志，彻底消耗人类的判断力。
- **确定性机制**：
  - **非对称故障边界**：便利层（通知、续跑唤醒、辅助快检、护栏统计、旧镜像清理、日志轮转）一律 **Fail-Open**；安全层（合并闸、包内 env 双哈希、私有输入白名单、精确 `unexpose`、防丢活回收、运行态冒烟门禁）一律 **Fail-Closed**。
  - **宿主机 24h 节流自清洁与保 inode 日志轮转**：按风险分级回收过期缓存与旧快照并跳过活跃锁；常驻守护日志采用 `copytruncate` + `gzip` 轮转（保持 inode 不变，进程无需重启重开 fd），配合合并闸静态扫描拦截无界高频日志写入。
  - **人类注意力优先与断网持久恢复**：遇歧义必须「一次问全 + 推荐选项 + 一句理由」；送审评论固定为「上段技术交接（高信噪比索引）+ 下段产品摘要」双段式；GitHub 瞬时断网交由 `ghnet` 白名单退避与退出码 `75` 持久等待恢复。
- **关键取舍**：将所有“基础设施噪音”下沉为守护进程确定性行为，把人类稀缺注意力留给真正需要主观裁决的产品与架构节点。
- **深入阅读**：[`docs/01-philosophy-and-boundaries.md`](docs/01-philosophy-and-boundaries.md) · [`docs/04-human-in-the-loop-and-guardrails.md`](docs/04-human-in-the-loop-and-guardrails.md) · [`docs/06-immutable-runtime-and-state-hygiene.md`](docs/06-immutable-runtime-and-state-hygiene.md) ｜ **规则范本**：[`agent-workflow.example.md`](rules/agent-workflow.example.md)

---

## 历次蒸馏演进记录（Distillation Milestones）

| 批次与日期 | 里程碑主题 | 蒸馏落地的核心能力 |
|---|---|---|
| **`2026-12-02 · Batch v1`** | 初版底座成型 | 确立单底座声明式配置（`project-manifest.json`）、任务级持久化 Worktree 热验收现场、Tailscale 异地真机验收契约、三权分立合并闸与首批 4 组标准库参考实现（`worktree-lifecycle` / `client-env-contract` / `merge-gate` / `change-impact-router`）。 |
| **`2026-12-08 · Batch v2`** | 多工具护栏与长线编排 | 新增跨 Agent Harness 薄 Hook 适配器（`cross-harness-hook-adapter`）、废除本地影子 JSON 的长线多 Stage 编排体系、独立代码审防早停全量通读与打回轮次熔断器、人类单向授权「免审」快通道。 |
| **`2026-12-21 · Batch v3`** | 接近完全体：自举隔离、反轮询降本、四段审测与异构构建池 | 蒸馏反轮询冷却 Hook（砍掉 **90%+** 轮询提示词开销）与 30 天 `hooks-stats.json` 观测、生产运行态只读快照自举隔离（`immutable-runtime-release`）、单端增量 UI 测试专员（iOS + Web / 小程序同源 H5 三态裁决）、N 机优先级异构构建池与双层内存背压（`build-pool-scheduler`）、人机自由共创无损接棒、14 天取消防丢活归档、宿主机 24h 自清洁、`copytruncate` 日志轮转、公开仓自动化隐私/无 Emoji 守卫与面试级亮/暗 2x 架构图。 |

---

## 正在推进与待补充路线图（In-Flight & Upcoming Distillation）

以下能力正在私有生产底座中推进打磨，尚未进入本批次蒸馏，将在后续半月～月度里程碑批次中逐步脱敏补齐：

- **`[待补充]` 主动巡查与架构漂移巡检体系（Proactive Patrol & Drift Sweeper）**：受 AI-native SDLC 体系化阅读启发、正在私有底座建设中的周期性主动巡查能力——定期扫描跨仓规范漂移、陈旧死代码、配置不一致与运行态隐患并产出低噪音治理提案，使底座从“被动门禁拦截”进一步延伸至“主动巡查治未病”。
- **`[待补充]` Android 端 Agent 自动化 UI 测试专员**：将现有 `agent_test` 单端增量 UI 实测从 iOS 真机/模拟器 + Web 浏览器（含小程序同源 H5）进一步扩展至 Android 设备端（非主干收尾拼图）。
- **`[待补充]` 护栏拦截与算力效能周期复盘模板**：基于 `hooks-stats.json` 与构建资源样本库沉淀可复用的量化工程复盘范本与回归基线脚本。

---

## 仓库导览索引

| 路径 | 职责说明 |
|---|---|
| [`docs/01-philosophy-and-boundaries.md`](docs/01-philosophy-and-boundaries.md) | 单底座声明式配置、平台拆分原则、Fail-Open vs Fail-Closed 边界矩阵与透明包装器透传原则 |
| [`docs/02-persistent-worktree-and-hot-acceptance.md`](docs/02-persistent-worktree-and-hot-acceptance.md) | 任务级固定 Worktree、端口槽位、14 天取消归档、共创无损接棒与云端沙箱取舍对比 |
| [`docs/03-remote-mobile-acceptance-over-tailscale.md`](docs/03-remote-mobile-acceptance-over-tailscale.md) | Tailscale 全生命周期自动托管、OTA 安装页、包内地址双哈希契约与小程序/Expo 双层验收 |
| [`docs/04-human-in-the-loop-and-guardrails.md`](docs/04-human-in-the-loop-and-guardrails.md) | 四段式审测流水线、独立代码审熔断与免审、测试专员三态防假绿、注意力优先与断网持久恢复 |
| [`docs/05-cross-harness-hooks-and-orchestration.md`](docs/05-cross-harness-hooks-and-orchestration.md) | 跨 Harness 薄 Hook 适配器、反轮询风暴治理（砍 90%+ 开销）、30 天观测与长线多 Stage 编排 |
| [`docs/06-immutable-runtime-and-state-hygiene.md`](docs/06-immutable-runtime-and-state-hygiene.md) | 生产运行态只读快照自举隔离、原子软链秒级回滚、宿主机 24h 自清洁与 `copytruncate` 日志轮转 |
| [`docs/07-heterogeneous-build-pool-and-backpressure.md`](docs/07-heterogeneous-build-pool-and-backpressure.md) | N 机优先级异构构建池、双层内存背压、工具链分桶共享缓存自愈与流式跨分片脱敏 |
| [`docs/diagrams/`](docs/diagrams/) · [`docs/assets/`](docs/assets/) | 3 份亮/暗双主题 HTML 架构图画布（单色 SVG、零 Emoji）与 6 张 2x Retina 导出 PNG |
| [`rules/agent-workflow.example.md`](rules/agent-workflow.example.md) | 脱敏版开发 Agent 协作规则范本（含硬规则、返工定点修改、免审边界、交付远端地址与长线约束） |
| [`rules/code-reviewer.example.md`](rules/code-reviewer.example.md) | 脱敏版独立代码审 Agent 规则范本（防早停全量通读、P0/P1/P2 分级与越权禁令） |
| [`rules/test-agent.example.md`](rules/test-agent.example.md) | 脱敏版单端增量 UI 测试专员规则范本（红绿灯分诊、最多 1 次选择器自愈与三态防假绿契约） |
| [`rules/pull-request-contract.example.md`](rules/pull-request-contract.example.md) | PR 头部结构化契约（`Fixes`、平台测试包声明与绑定差异影响说明） |
| [`reference/worktree-lifecycle/`](reference/worktree-lifecycle/) | 固定目录绑定、端口分配、进程归属核验、14 天取消归档与安全收尾参考实现与单测 |
| [`reference/client-env-contract/`](reference/client-env-contract/) | 分支测试包自动绑定 Tailscale 后端地址、双哈希防篡改与健康身份契约实现与单测 |
| [`reference/merge-gate/`](reference/merge-gate/) | 三权分立合并闸、代码审熔断、人类免审快通道、三态测试裁决与长线交接契约实现与单测 |
| [`reference/change-impact-router/`](reference/change-impact-router/) | 变更文件到相关测试路由、绑定差异影响说明校验与分支包计划冲突拦截实现与单测 |
| [`reference/cross-harness-hook-adapter/`](reference/cross-harness-hook-adapter/) | 跨 Harness 薄协议适配、60s 反轮询冷却硬闸、纯函数护栏引擎、30 天统计与幂等安装器 |
| [`reference/immutable-runtime-release/`](reference/immutable-runtime-release/) | `git archive` 干净导出、`chmod a-w` 只读快照、离线冒烟门禁与原子软链切换/回滚实现与单测 |
| [`reference/build-pool-scheduler/`](reference/build-pool-scheduler/) | N 机优先级调度、实时内存快检与 15m 冷却、工具链分桶缓存单次重试与流式脱敏实现与单测 |
| [`examples/project-manifest.example.json`](examples/project-manifest.example.json) | 虚构全栈项目 `acme-app` 的声明式配置完整示例（含 `hooks` 段，可直接被 `json.load` 解析） |
| [`scripts/privacy_guard.py`](scripts/privacy_guard.py) | 零依赖公开仓自动化隐私/密钥与 `--no-emoji` 门面守卫脚本 |
| [`scripts/render_diagrams.cjs`](scripts/render_diagrams.cjs) | 供统一浏览器入口调用的亮/暗双主题 2x PNG 批量渲染脚本 |
| [`tests/test_privacy_guard.py`](tests/test_privacy_guard.py) | 隐私守卫、门面零 Emoji、无 Mermaid 与内部相对链接存在性自动化断言 |

---

## 一键本地验证

全仓 **7 组参考实现**与 **自动化守卫脚本**均 100% 基于 **Python 3 标准库**，无需安装任何第三方依赖，也无需连接真实 GitHub、Tailscale 或 Docker 守护进程：

```bash
# 1. 隐私、密钥与门面零 Emoji 守卫
python3 scripts/privacy_guard.py --no-emoji \
  README.md \
  docs/diagrams/01-harness-overview.html \
  docs/diagrams/02-anti-polling-and-hooks.html \
  docs/diagrams/03-runtime-and-build-pool.html

# 2. JSON 声明式配置合法性校验
python3 -m json.tool dev-platform.json >/dev/null
python3 -m json.tool examples/project-manifest.example.json >/dev/null

# 3. 自动化守卫与 README 链接完整性单测
python3 -m unittest discover -s tests -v

# 4. 全部 7 组参考实现单元测试
for d in reference/*/; do
  python3 -m unittest discover -s "$d" -v || exit 1
done
```

如需本地重新导出 6 张亮/暗 2x 架构图，可复用已安装的 Playwright 浏览器调试入口运行：

```bash
node ~/.local/share/dev-platform/current/tools/browser/browser.cjs \
  --issue ISSUE-17 --headless --script "$(pwd)/scripts/render_diagrams.cjs"
```

---

## 开源协议

MIT License — 详见 [LICENSE](LICENSE)。
