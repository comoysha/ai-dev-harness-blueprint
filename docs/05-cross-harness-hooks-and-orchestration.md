# 05 · 跨 Harness 薄 Hook 适配器与长线多 Stage 编排体系

当研发流水线同时接入多种 AI 编码工具（不同厂商的 CLI / IDE Agent Harness），且单个大型需求需要拆成多个顺序阶段连续推进时，两类新的工程复杂度会立刻浮现：
1. **Build 期护栏碎片化**：如果为每家编码工具各写一套 Hook 脚本，安全规则很快就会漂移；
2. **多任务长线编排失控**：如果靠本地影子状态文件跟踪父子任务、或者一股脑把所有子任务同时放进 `todo`，就会出现状态分裂、子任务抢跑和上下文断裂。

本章阐述这两套核心范式，并分别对应可运行的 Python 3 标准库参考实现：
- 上篇：[`reference/cross-harness-hook-adapter/`](../reference/cross-harness-hook-adapter/)
- 下篇：[`reference/merge-gate/`](../reference/merge-gate/)

---

## 上篇：跨 Agent Harness 的「薄 Hook 适配器」架构

### 1. 为什么不能为每家编码工具重抄护栏规则

同一台开发机上经常同时跑两到三种编码 Agent Harness，它们的 Hook 协议各不相同：有的用退出码 `2` + `stderr` 表示拦截，有的要求退出码 `0` + 特定 JSON；有的放行必须返回空 `stdout`，有的要求返回 `{}`。

如果把“禁止写 `.env`”“拦截密钥写入”“拦截 `rm -rf /`”“`.py` 语法快检”等业务规则分别塞进不同工具的脚本里：
- 每新增一条敏感路径或密钥规则，就要同步改 N 份脚本；
- 某个工具的协议边角细节（如放行输出了多余 JSON）会导致整套拦截静默失效。

本蓝图采用**单一零依赖纯函数规则引擎 + 极薄协议适配层**架构：

| 层级 | 职责 | 协议相关性 |
|---|---|---|
| **薄协议适配层（Codec）** | 将宿主工具的 JSON 负载解包为统一 `NormalizedEvent`；将 `GuardDecision` 编码为宿主规定的退出码与 `stdout`/`stderr` | **强相关**（仅几十行薄代码） |
| **纯函数规则引擎（Engine）** | 执行受保护路径、密钥写入、高危命令、全量测试拦截、语法与冲突标记检查 | **完全无关**（全工具共享唯一实现） |
| **路径反查分发器（Dispatcher）** | 优先按目标文件路径（回退 `cwd`）向上反查 Git 仓根与 `project-manifest.json`，未受管仓库直接放行，内部未预期异常严格 **Fail-Open** | **完全无关** |
| **幂等命名空间安装器（Installer）** | 原子写入各宿主全局 Hook 配置，卸载时只移除自有命名空间条目，严格保留宿主已有其他钩子 | 仅配置结构映射 |

两套典型异构协议的线级契约对比（见 [`hook_adapter.py`](../reference/cross-harness-hook-adapter/hook_adapter.py)）：

| 协议风格 | `PreToolUse` 放行 | `PreToolUse` 阻断 | `PostToolUse` 放行 | `PostToolUse` 告警回传 |
|---|---|---|---|---|
| **`codex` 风格** | `exit=0`，空 `stdout` | `exit=2`，原因写 `stderr` | `exit=0`，空 `stdout` | `exit=0`，`{"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "..."}}` |
| **`agy` 风格** | `exit=0`，**空字符串 `stdout`**（绝不输出多余 JSON） | `exit=0`，`{"decision": "deny", "reason": "..."}` | `exit=0`，`{}` | `exit=0`，`{"overwriteResult": "..."}` |

### 2. 全局挂载 + 目标路径动态反查

Hook 在宿主机上**只按工具全局安装一次**，不往每个业务仓库复制脚本：
- 收到工具调用时，优先从 `file_path` / `path` 或 `apply_patch` 补丁头提取**目标文件路径**（即使 Agent 当前 `cwd` 在临时目录或外部目录，也能精准定位真实目标仓库）；
- 向上反查最近的 `.git`（兼容主库目录与 Worktree 链接文件）及根目录 `project-manifest.json`；
- 找不到受管清单的非受管仓库直接放行，做到对外部开源项目或临时实验目录**零侵入**。

### 3. Build 期左移反馈 vs 终审合并硬闸的分层

Hook 引擎与合并闸（`gate prepare` / `gate confirm`）职责严格分层，互不替代：

- **Build 期薄 Hook（左移秒级反馈，Fail-Open）**：
  - `PreToolUse`：拦 `.git/`、`.env` / `secrets.env`、项目声明 `hooks.protected_paths` 与 `hooks.protect_main_checkout`；对写入内容及 `apply_patch` 的 **`+` 新增行**（不误报 `-` 删除行）做密钥扫描；拦 `rm -rf /|~|$HOME`、`git push --force/-f main|master`、`git reset --hard`；拦 Build 期无理由偷跑全量测试。
  - **显式理由逃生阀**：确有合法场景（例如测试脱敏样例、人工授权重置、重构验证全量测试）时，通过显式注释放行：`# HOOK_ALLOW_SECRET: <理由>`、`# HOOK_ALLOW_DANGEROUS: <理由>`、`# FULL_TESTS: <理由>`。
  - `PostToolUse`：对 `.py` 用标准库 `ast.parse` 检查语法（**严禁调用 `py_compile`，保证零 `__pycache__` 副作用**），对 `.json` 用 `json.loads` 检查语法，对小体积文本文件扫合并冲突标记（`<<<<<<<` / `=======` / `>>>>>>>`），并按 `hooks.post_edit` 执行单文件快检（默认超时 `5s`，上限硬夹紧 `15s`，本机缺失对应 linter 时静默跳过）。
  - **Fail-Open 铁律**：分发器内部若发生未预期异常，一律降级放行，绝不能因为辅助钩子自身 bug 导致编码工具彻底卡死。
- **终审合并闸（Merge Gate，Fail-Closed）**：兜底所有不可逆变更，详见 [`docs/04-human-in-the-loop-and-guardrails.md`](04-human-in-the-loop-and-guardrails.md)。

### 4. 幂等命名空间共存安装

宿主机用户可能已在全局配置中装有自定义 Hook。安装器为所有由底座写入的条目打上独立命名空间标记（如 `_harness_namespace: "ai-dev-harness"`），写入采用「临时文件 + `os.replace` 原子替换」：
- 重复执行 `install` 自动覆盖同命名空间条目，绝不产生重复项；
- 执行 `uninstall` 仅剔除自有命名空间条目，宿主机原有其他钩子与无关配置项原样保留。

### 5. 生产实战案例：根治后台轮询风暴，砍掉 90%+ 无效轮询提示词开销

这一治理源于 AI-Native SDLC 理念中的一个核心判断：**当 Agent 成本异常飙升时，不要凭感觉换便宜模型，先对真实会话日志做 Token 归因**。

#### 日志归因：被忽视的上下文重发黑洞

在对生产环境连续 4 天、**145 个真实 Agent 会话**的日志进行量化拆解后，我们发现了一个极其隐蔽却代价惊人的反模式：

| 指标 | 实测数值 | 占比 / 说明 |
|---|---|---|
| 统计窗口与样本 | 4 天 / 145 个会话 | 覆盖真实多项目并发开发与测试 |
| 总 `cache_read` tokens | **14.17 亿** | 每次工具调用都会重发整段长会话上下文 |
| 后台任务状态轮询消耗 | **9.41 亿** | **`66.4%`** — 单次轮询只返回几字节进度，却触发整段上下文重读 |

**放大机理**：某个长耗时构建/测试命令超过 10 秒转入后台后，部分对话式 Agent 运行时会在同一个回合里每 **2～4 秒**反复调用一次 `manage_task(status)` / `manage_task(list)`。随着会话上下文增长到数万乃至十余万 tokens，哪怕连续轮询 20 次只为了等一个 60 秒的构建结束，也会把整段上下文重读 20 遍——形成指数级膨胀的 Token 黑洞。

#### 双层治理方案：按 Harness 精准隔离 + 非 Git 目录前置 60s 冷却硬闸

单一 Prompt 提醒很容易在长上下文后半段被遗忘，而一刀切改全局规则又会误伤不支持后台完成自动唤醒事件的 CLI 运行时（导致它们彻底失去跟踪长任务的能力）。底座采用**软规则覆写 + 硬 Hook 冷却**双层治理：

1. **第一层：按 Harness 精准隔离的静默挂起等待规则覆写**
   - 仅对**原生支持异步事件唤醒（`<SYSTEM_MESSAGE>`）**的对话式 Harness 注入覆写规则：后台长命令转异步且当前无其他独立可并行工作时，输出一句简短进度并**立即结束当前回合（不调用任何工具）**，等待系统事件自动唤醒；严禁循环轮询、`sleep` 空等或反复读日志文件；
   - **完全不影响**不支持事件唤醒机制的 CLI 运行时（如同步阻塞执行模型），确保不同 Harness 各守其最稳健的等待模型。
2. **第二层：非 Git 起跑目录前置的 `PreToolUse` 60s 冷却硬闸（`evaluate_task_poll`）**
   - Agent 往往在非 Git 的临时起跑目录中发起工具调用；因此防轮询冷却检查必须放在 `dispatch_hook` 的 **`resolve_managed_repo` 仓库反查之前**前置执行，确保 100% 覆盖非 Git 目录；
   - 状态机按 `(conversation_id, task_id)` 原子持久化最近一次 `status`/`list` 查询时间戳并自动清理过期桶；`kill`、`send_input` 等控制动作**永远放行**；
   - 60 秒冷却期内再次轮询立即拦截，返回确定性纠偏指令：「**后台任务轮询冷却中：请立即结束当前回合等待 `<SYSTEM_MESSAGE>` 事件唤醒，严禁绕路读任务日志或 `sleep` 空等**」。
3. **配合单文件 `ruff` 秒级左移快检**：在 `PostToolUse` 中对改动 `.py` 文件执行 `ruff check {file}` 单文件快检（受限超时默认 `5s`），把低级格式与未使用导入问题在编辑后 1 秒内拦住，减少后期因小问题重复起整套测试台和重跑后台任务的轮次。

#### 30 天滚动护栏可观测闭环（`hooks-stats.json`）

任何护栏如果看不到触发频次和工具缺失情况，久而久之就会静默失效。分发器内置按日滚动的 **`hooks-stats.json`** 观测统计（参考实现见 [`record_hook_telemetry`](../reference/cross-harness-hook-adapter/hook_adapter.py)）：
- 按日期聚合 `allow`、`block`、`skip_missing_tool`、`by_harness`、`by_event` 与 `missing_tools`；
- 每次写入自动裁剪超过 **30 天**的旧日期键，避免状态文件无限增长；
- 严格 **Fail-Open**：统计文件损坏或无写权限时静默跳过，绝不阻塞正常编码。

上线双层治理后，无效的后台状态轮询空转开销直接**砍掉 90%+**，同时通过 `hooks-stats.json` 持续监测冷却拦截命中率与各宿主工具链健康度，形成可量化、可回归的护栏治理闭环。

---

## 下篇：长线多 Stage 编排体系（Multi-Stage Orchestration）

当一个大型需求跨越多个模块、无法在单次会话里高质量收口时，需要把工作拆成一条共享集成分支（`long/issue-<n>`）上的多阶段子任务，全部做完后再由人类集中验收合并一次。

### 1. 废除本地影子 JSON：唯一真相源原则

早期实践容易在本机维护一份 `longline_state.json` 来记录“有哪些子任务、当前跑到第几阶段”。一旦任务在看板上被取消、改派或重跑，本地影子文件立刻与事实漂移。

本蓝图彻底**废除本地影子状态文件**，只认两个实时真相源：
1. **任务看板的实时父子关系与状态**（父卡、子卡 `stage` 编号、`backlog` / `todo` / `done` 实时状态）；
2. **远端 Git 仓库的 `long/issue-<n>` 分支**（分支存在且活跃即代表长线有效，无本地缓存镜像）。

### 2. 前置 4 信号复杂度标尺与防瞎拆铁律

拆分长线本身有协调成本，**严禁为了拆而拆**。定稿前结合代码核对 4 条高消耗信号：

1. **跨独立运行端 / 独立进程 `>= 2` 个**（如后端 + 移动端 + 独立守护进程）；
2. **存在“先搭底座、再铺 `3+` 个页面或调用方”的自然断层**；
3. **会话内需要真实浏览器截图看图验 UI 或移动端真机打包**；
4. **核心逻辑净改动跨 `>= 6` 个非同构业务文件**。

决策铁律：
- 命中 **`0 ~ 1` 条** → **单卡直通**，严禁强拆；
- 命中 **`>= 2` 条** 且**每一棒都能独立通过 `gate prepare`（能编译、能过单测）** → 采用**长线父子卡**；拆不成一个独立可验的棒次就不要硬切。

### 3. 子卡初始 `backlog` 防抢跑 + 父卡状态保活接力

```mermaid
flowchart LR
    ParentOpen["父任务 in_progress: 开启 long/issue-10"] --> DispatchS1["父任务派发 Stage 1 子卡: backlog -> todo"]
    DispatchS1 --> ParentStay["父任务保持 in_progress + 负责人=Agent (保活)"]
    DispatchS1 --> S1Run["Stage 1 子卡开发 + 写 handoff + gate prepare 合入长线"]
    S1Run -->|"Stage 1 全部 done -> child_done 屏障唤醒"| ParentWake["父任务被唤醒: 核实前置全 done 后派发 Stage 2"]
    ParentWake --> S2Run["Stage 2 子卡启动: 注入前序有界 handoff -> 合入长线"]
    S2Run -->|"全部子卡 done"| Finish["父任务开总 PR (long/issue-10 -> main) -> 代码审 + 人类集中验收"]
```

关键护栏：
- **子卡初始一律建在 `backlog`**：防止所有 Stage 的子任务在父卡尚未建好 `long/issue-<n>` 分支或前置接口未落盘时同时抢跑冲突；
- **父任务保活约束**：父任务派出任一 Stage 后结束当轮运行时，**必须保持自身状态为 `in_progress` 且负责人仍为当前 Agent**（不得改回人类或 `backlog`），确保看板的 `child_done` 屏障在前置 Stage 全部 `done` 时能自动唤醒父任务继续派发下一 Stage；
- **主线每日同步**：底座可定期将 `main` 并入活跃长线；遇冲突时在父任务下自动开一条解冲突子卡合入长线。

### 4. 跨 Stage 交接契约门禁与有界截断注入

多 Stage 接力最常见的隐性失败是：**Stage 1 微调了接口签名或踩了一个构建坑，Stage 2 毫不知情，照着过时的原 Spec 写了一堆不兼容代码**。

本蓝图用一进一出两道确定性机制闭环（参考实现见 [`merge_gate.py`](../reference/merge-gate/merge_gate.py)）：

1. **写入门禁（Fail-Closed）**：子任务运行 `gate prepare` 合入长线前，必须先将本子卡交接契约（改动接口/关键文件、相对原计划的决策微调、下游约束与踩坑备忘）以 `<!-- longline-handoff -->` 块写入父任务评论。`gate prepare` 在合入长线前硬校验父卡是否存在当前子卡契约——缺失即阻断（仅每日主线同步解冲突子卡自动豁免，或由显式 `--skip-handoff-check` 放行）。
2. **有界截断注入（`format_parent_handoffs`）**：下游子卡启动时，启动器自动从父卡收集前序交接契约并注入上下文，同时执行四重边界保护：
   - **排除自身**：避免返工时把旧的自己喂回给自己；
   - **条数上限**：仅保留最近 `8` 条；
   - **单条字数上限**：每条截断在 `500` 字符以内；
   - **总字数上限**：整体严格控制在 `3000` 字符以内，防止长线后期把下游 Agent 的上下文窗口撑爆。
