# ai-dev-harness-blueprint

**AI-Native Engineering Blueprint（多项目 AI 研发工程范式与核心机制参考实现）**——展示一名工程师如何依靠一套**确定性工程底座（Harness）**，在不失控的前提下同时并行推进 5～6 个全栈与多端（Web + iOS + Android + Backend）项目。

> **为什么需要工程底座？**
> 当 AI 编码智能体可以同时写 5 个分支的代码时，研发的瓶颈早已不是“写代码的速度”，而是**环境漂移、验收重建成本、合并误操作与人类注意力的碎片化**。解决这些问题的不是更长的 Prompt，而是把确定性的约束写进代码闸门、声明式清单和持久化运行现场。

---

## 七条核心工程观点

### 1. 任务级持久化 Worktree 与热验收现场（核心主打 1）

- **痛点**：多项目 × 多分支并发时，大多数 AI Agent 工具默认把工作区绑定在**会话生命周期**上，会话一结束临时目录就被清理，端口、本地数据库副本与运行中的服务随之丢失。
- **解法**：把工作区从「会话生命周期」解耦为「**任务（Issue）生命周期**」，映射到固定入口路径（如 `~/acme-app-wt-issue-17`），将独立分支、确定性端口槽位、隔离数据库副本和后台容器/进程保留在现场，做到**开发现场 = 验收现场（零重建成本）**，直到 PR 合并或任务取消且确认无未提交/未推送代码后才安全回收。
- **架构取舍**：明确权衡了「本地持久化热验收现场」与「云端沙箱开发 + 本地重新拉起」两套范式的工程得失。
- 深入阅读：[任务级持久化 Worktree 与热验收现场](docs/02-persistent-worktree-and-hot-acceptance.md) ｜ 参考实现：[worktree-lifecycle](reference/worktree-lifecycle/)

### 2. 基于 Tailscale 私有组网的异地移动端真机验收闭环（核心主打 2）

- **痛点**：并发推进多端项目时，人类不可能一直坐在电脑前插 USB 数据线连调验收。
- **解法**：每个任务隔离测试台由 `prepare` / 重启 `restore` 自动通过 Tailscale Serve 暴露为私有 HTTPS 地址（`https://dev-box.example.ts.net:<port+10000>`），并在 `teardown` 时按排他精确匹配 Fail-Closed 自动 `unexpose`；交付评论强制携带远程 HTTPS 验收地址，内部 OTA 安装页提供的**分支测试包下载地址**以及打进测试包内部的**后端 API 地址**全部由环境契约在构建前后自动绑定并核验。人在外面掏出手机即可装包、连回本机热验收现场真机验证，并在手机端把任务状态改成「测试通过」直接触发合并与上线。
- 深入阅读：[基于 Tailscale 的异地真机验收闭环](docs/03-remote-mobile-acceptance-over-tailscale.md) ｜ 参考实现：[client-env-contract](reference/client-env-contract/)

### 3. 确定性代码闸门与三权分立

- 不靠 Prompt 祈祷 AI 自觉守规矩。流程被拆成相互隔离的三权：
  - **开发 Agent**：负责写代码、跑相关测试，并运行 `gate prepare`（同步主分支、核对影响范围、全量检查、起测试台、发分支测试包、写入待验收记录）。
  - **独立 Code Review**：独立的审阅 Agent 或云端审阅流在 `agent_review` 阶段执行**防早停全量 P0/P1/P2 分级审阅**并输出结构化结论；返工强制开启**全新会话 + 定点外科修改**；内置**打回轮次熔断器**（默认连续 `2` 次打回后第 `3` 次转人工介入防死循环），同时支持**人类单向授权的「免审」安全快通道**（绝不跳过 `prepare` 与 `confirm`，且诚实保持 `code_reviewed=False`）。
  - **人类 Owner**：独占最终合并权与口令（「测试通过」或 PR 精确口令），`gate confirm` 严格核验操作者身份、时间单调性、PR `head_sha` 钉死与未解决评审意见，程序拦截任何 Agent 自批或绕过行为。
- 深入阅读：[人机协同护栏与三权分立](docs/04-human-in-the-loop-and-guardrails.md) ｜ 审阅范本：[code-reviewer.example.md](rules/code-reviewer.example.md) ｜ 参考实现：[merge-gate](reference/merge-gate/)

### 4. 单底座声明式配置

- 底座逻辑全本机只有一份，跨项目复用同一套工作流与工具链；每个接入项目只维护一份声明式配置 `project-manifest.json`（可选按端拆分为 `project-manifest.ios.json` / `project-manifest.android.json`），用于记录测试路由、平台影响规则、测试台启停与发布声明。
- 唯一需要复制的文件划归**复制区（Copy Zone）**，其余全部通过共享工具与体检（`onboard check`）保证一致。
- 深入阅读：[工程哲学、配置边界与故障策略](docs/01-philosophy-and-boundaries.md) ｜ 配置范本：[project-manifest.example.json](examples/project-manifest.example.json) ｜ 路由实现：[change-impact-router](reference/change-impact-router/)

### 5. 非对称故障策略（Fail-Open vs Fail-Closed）

- **便利功能 Fail-Open**：IM 通知、自动派发续跑、收尾时清理分支 Docker 镜像、相关测试拦截提醒等，出问题时跳过并打一条诊断日志，绝不卡死正常研发。
- **安全功能 Fail-Closed**：合并闸、客户端包内契约校验、私有构建输入白名单、接入体检端口冲突检查、防丢活 Worktree 回收等，出任何异常一律拦截并保留现场——**宁可不合，绝不误合**。
- 深入阅读：[非对称故障策略边界矩阵](docs/01-philosophy-and-boundaries.md#非对称故障策略fail-open-vs-fail-closed)

### 6. 人类注意力优先协议

- **一次问全 + 推荐选项 + 理由**：AI 遇到需求歧义或硬边界时，禁止多轮挤牙膏式反问，必须在单条评论里把问题一次问全，每个问题附推荐选项与一句理由，让人在手机上一字拍板。
- **技术交接与产品汇报分离**：送审评论固定采用“上段技术交接（给下一个接续 Agent 的高信噪比索引）+ 下段产品汇报（给人看的产品语言摘要）”双段式，严禁贴大段日志或真实敏感数据。
- **基础设施噪音下沉**：GitHub 瞬时断网由 `ghnet` 走白名单退避与预写持久恢复（退出码 `75` 代表进入持久等待，由守护进程续跑）；真机/模拟器由按任务 Worktree 独占的租约管理，避免并发互踩。
- 深入阅读：[人机协同、技术交接与断网持久恢复](docs/04-human-in-the-loop-and-guardrails.md) ｜ 规则范本：[agent-workflow.example.md](rules/agent-workflow.example.md)

### 7. 跨 Agent Harness 薄 Hook 适配与长线多 Stage 编排

- **跨 Harness 薄 Hook 适配器**：以单一零依赖纯函数规则引擎 + 极薄协议适配层，跨多编码工具（`codex` / `agy` 风格）统一 Build 期左移秒级护栏（受保护路径、补丁 `+` 行密钥扫描、高危命令、全量测试拦截、`ast.parse` 零 `__pycache__` 语法检查与受限超时单文件快检），按目标路径动态反查受管仓库，异常严格 Fail-Open，并与终审合并闸职责分层。
- **长线多 Stage 编排体系**：彻底废除本地影子状态 JSON，以「看板实时父子状态 + 远端 `long/issue-<n>` 分支」为唯一真相源；用前置 4 信号复杂度标尺防止瞎拆，子卡初始 `backlog` 防抢跑、父卡 `in_progress` 保活接收 `child_done` 唤醒按 Stage 接力，并通过 `<!-- longline-handoff -->` 交接门禁与有界截断注入打通跨阶段上下文。
- 深入阅读：[跨 Harness 薄 Hook 适配器与长线多 Stage 编排体系](docs/05-cross-harness-hooks-and-orchestration.md) ｜ 参考实现：[cross-harness-hook-adapter](reference/cross-harness-hook-adapter/)

---

## 端到端研发状态机

```mermaid
flowchart TD
    Backlog["backlog: 以后再做的灵感"] --> Todo["todo: 待分配"]
    Todo -->|"指派给开发 Agent"| InProgress["in_progress: 持久化 Worktree 开发与薄 Hook 左移护栏"]
    InProgress -->|"遇歧义: 一次问全 + 推荐选项 + 等我回答标签"| WaitHuman["todo (负责人=人类): 等待手机端回复"]
    WaitHuman -->|"人类回复 -> 清零熔断计数并交回开发 Agent"| InProgress
    InProgress -->|"运行 gate prepare: 同步主分支 + 影响核对 + 全量检查 + 热测试台 + Tailscale 托管 + OTA 发包"| PrepareGate{"带有「免审」标签 (人类单向授权)?"}
    PrepareGate -->|"否: 常规独立代码审"| AgentReview["agent_review: 防早停全量 P0/P1/P2 独立代码审阅"]
    PrepareGate -->|"是: SHA 与二次复核通过 (code_reviewed=False)"| InReview["in_review: 异地手机经 Tailscale 连热现场真机验收"]
    AgentReview -->|"verdict: changes_requested (第 1..N 次 -> 全新会话定点返工)"| InProgress
    AgentReview -->|"verdict: changes_requested (第 N+1 次 -> 触发熔断)"| WaitHuman
    AgentReview -->|"verdict: approved (由桥接器流转并清零计数)"| InReview
    InReview -->|"发现问题打回"| InProgress
    InReview -->|"人类发出「测试通过」或 PR 口令"| Confirm["gate confirm: 操作者鉴权 + SHA 钉死 + 重叠重测 + 幂等合并"]
    Confirm -->|"主分支重叠冲突 / 重测失败"| AutoFix["autofix: 自动退回原 Worktree 修复"]
    AutoFix --> InProgress
    Confirm -->|"合并成功"| Done["done: 安全拆 Worktree + 精确 unexpose + 下架分支包 + 主包与上线盯梢"]
```

---

## 仓库导览索引

| 路径 | 职责说明 |
|---|---|
| [`docs/01-philosophy-and-boundaries.md`](docs/01-philosophy-and-boundaries.md) | 单底座声明式配置、平台拆分原则、Fail-Open vs Fail-Closed 边界矩阵与透明包装器透传原则 |
| [`docs/02-persistent-worktree-and-hot-acceptance.md`](docs/02-persistent-worktree-and-hot-acceptance.md) | 任务级固定 Worktree、端口槽位、热验收现场与云端沙箱取舍对比 |
| [`docs/03-remote-mobile-acceptance-over-tailscale.md`](docs/03-remote-mobile-acceptance-over-tailscale.md) | Tailscale 全生命周期自动托管、Fake-IP 严格 TLS 逃生、OTA 安装页与包内地址自动绑定契约 |
| [`docs/04-human-in-the-loop-and-guardrails.md`](docs/04-human-in-the-loop-and-guardrails.md) | 三权分立合并闸、独立代码审四项工程护栏（含熔断与免审）、注意力优先协议与断网持久恢复 |
| [`docs/05-cross-harness-hooks-and-orchestration.md`](docs/05-cross-harness-hooks-and-orchestration.md) | 跨 Agent Harness 薄 Hook 适配器架构与长线多 Stage 编排体系 |
| [`rules/agent-workflow.example.md`](rules/agent-workflow.example.md) | 脱敏版开发 Agent 协作规则范本（含硬规则、返工定点修改、免审边界、交付远端地址与长线约束） |
| [`rules/code-reviewer.example.md`](rules/code-reviewer.example.md) | 脱敏版独立代码审 Agent 规则范本（防早停全量通读、P0/P1/P2 分级与越权禁令） |
| [`rules/pull-request-contract.example.md`](rules/pull-request-contract.example.md) | PR 头部结构化契约（`Fixes`、平台测试包声明与绑定差异影响说明） |
| [`reference/worktree-lifecycle/`](reference/worktree-lifecycle/) | 固定目录绑定 + 端口分配 + Docker/宿主机进程归属核验 + 安全收尾参考实现与单测 |
| [`reference/client-env-contract/`](reference/client-env-contract/) | 分支测试包自动绑定 Tailscale 后端地址、双哈希防篡改与健康身份契约实现与单测 |
| [`reference/merge-gate/`](reference/merge-gate/) | 三权分立合并闸、打回轮次熔断、人类单向「免审」快通道与长线交接契约门禁参考实现与单测 |
| [`reference/change-impact-router/`](reference/change-impact-router/) | 变更文件 → 相关测试路由、绑定差异影响说明校验与分支包计划冲突拦截实现与单测 |
| [`reference/cross-harness-hook-adapter/`](reference/cross-harness-hook-adapter/) | 跨 Harness 薄协议适配、纯函数 Pre/Post 护栏引擎、路径反查 Fail-Open 分发与幂等安装器实现与单测 |
| [`examples/project-manifest.example.json`](examples/project-manifest.example.json) | 虚构全栈项目 `acme-app` 的声明式配置完整示例（含 `hooks` 声明段，可被 `json.load` 直接解析） |

---

## 快速验证参考实现

`reference/` 下的 5 个核心机制均使用 **Python 3 标准库** 实现，不依赖任何第三方运行时包，也不要求连接真实的 GitHub、Tailscale 或 Docker 守护进程：

```bash
# 使用 pytest 运行全部单元测试
pytest -v reference/

# 或直接使用标准库 unittest 逐模块运行
for d in reference/*/; do
  python3 -m unittest discover -s "$d" -v || exit 1
done
```

---

## 开源协议

MIT License — 详见 [LICENSE](LICENSE)。
