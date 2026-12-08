# merge-gate

确定性代码闸门与三权分立（开发 `prepare` / 独立代码审 `agent_review → in_review` / 人类 `confirm`）的 Python 3 标准库参考实现。

## 包含能力

- `parse_fixes_issue` & `is_exact_confirm_phrase`：严格匹配行首 `Fixes ISSUE-<N>`（忽略正文中间引用），剥离隐藏 HTML 注释后精确校验人类确认口令。
- `PendingStore`：原子写盘的待验收记录、归档记录，以及带 `PID` 存活探测防死锁的任务级互斥锁。
- `MergeGate.prepare`：开发 Agent 唯一可运行入口——拒绝主库与临时起跑目录、强制干净工作区与同步推送、运行检查与分支包钩子，生成 `agent_review` 阶段待验收记录，绝不合入主线（仅活跃登记长线分支子任务除外；支持长线子卡 `<!-- longline-handoff -->` 跨 Stage 交接契约 Fail-Closed 门禁与主线同步冲突子卡豁免）。
- `MergeGate.apply_review_verdict` & `reset_review_bounces`：只允许独立 `reviewer` 角色执行 `agent_review → in_review` 流转，程序拦截开发 Agent 自批；内置打回轮次熔断器（`max_review_bounces`，默认 `2`）：第 `1..N` 次退回 `in_progress` 并标记 `fresh_session_required=True`，第 `N+1` 次熔断至 `needs_human` 等待人类介入，人类回复后通过 `reset_review_bounces` 清零，`approved` 自动清零。
- `MergeGate.skip_review_to_in_review`：人类单向授权的「免审」快通道——校验人类显式授权、`pending` 记录存在（绝不跳过 `prepare`）、PR `head_sha` 一致以及写入前最新状态二次复核（防并发撤标/取消竞态），流转至 `in_review` 时诚实保持 `code_reviewed=False`，且绝不跳过人类 `confirm`。
- `format_parent_handoffs`：下游长线子卡启动时的父卡交接契约有界截断注入器（排除自身、限制最近条数、单条字数上限与总字数上限）。
- `MergeGate.confirm`：人类专属合并闸——校验操作者身份（禁止 Agent/系统越权）、时间单调性（禁止复用旧确认）、PR `head_sha` 钉死、Worktree 干净校验、未解决评审归零、验收期主分支重叠自动重测与冲突退修，全链路 Fail-Closed。

## 运行测试

```bash
python3 -m unittest discover -s reference/merge-gate -v
```
