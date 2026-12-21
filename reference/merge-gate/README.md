# merge-gate

确定性代码闸门与四段式人机协同（开发 `prepare` / 独立代码审 `agent_review` / 单端增量 UI 测试专员 `agent_test` / 人类 `confirm`）的 Python 3 标准库参考实现。

## 包含能力

- `parse_fixes_issue` & `is_exact_confirm_phrase`：严格匹配行首 `Fixes ISSUE-<N>`（忽略正文中间引用），剥离隐藏 HTML 注释后精确校验人类确认口令。
- `route_ui_test_platform`：按变更文件将 UI 测试分流到单一目标端（`ios` 或 `web`），拦截同 PR 双端混测，纯后端/文档返回 `None`。
- `PendingStore`：原子写盘的待验收记录、归档记录，以及带 `PID` 存活探测防死锁的任务级互斥锁。
- `MergeGate.prepare`：开发 Agent 唯一可运行入口——拒绝主库与临时起跑目录、强制干净工作区与同步推送、运行检查与分支包钩子，生成 `agent_review` 阶段待验收记录，绝不合入主线（仅活跃登记长线分支子任务除外；支持长线子卡 `<!-- longline-handoff -->` 跨 Stage 交接契约 Fail-Closed 门禁与主线同步冲突子卡豁免）。
- `MergeGate.apply_review_verdict` & `reset_review_bounces`：只允许独立 `reviewer` 角色提交严格二态结论（`approved` / `changes_requested`，拒绝 `handoff_human`）；传入 `ui_test_platform` 时 `approved` 流转至 `agent_test`，否则直达 `in_review`。内置打回轮次熔断器（`max_review_bounces`，默认 `2`）。
- `MergeGate.apply_test_verdict` & `reset_test_bounces`：只允许独立 `tester` 角色提交 `agent_test` 三态裁决：
  - `approved`：写入端测试通过记录并流转 `in_review`；
  - `handoff_human`：无法自动化实测时置位 `needs_human_test=True`（**不**写入通过标记，防假绿）并流转 `in_review`；
  - `changes_requested`：累加 `test_bounces`、重置当轮审测状态并退回 `in_progress`，超过阈值（默认 `2` 次）在第 `3` 次触发熔断交回人类介入。
- `MergeGate.skip_review_to_in_review`：人类单向授权的「免审」快通道——校验人类显式授权、`pending` 记录存在（绝不跳过 `prepare`）、PR `head_sha` 一致以及写入前最新状态二次复核（防并发撤标/取消竞态），流转至 `in_review` 时诚实保持 `code_reviewed=False`，且绝不跳过人类 `confirm`。
- `format_parent_handoffs`：下游长线子卡启动时的父卡交接契约有界截断注入器（排除自身、限制最近条数、单条字数上限与总字数上限）。
- `MergeGate.confirm`：人类专属合并闸——校验操作者身份（禁止 Agent/系统越权）、时间单调性（禁止复用旧确认）、PR `head_sha` 钉死、Worktree 干净校验、未解决评审归零、验收期主分支重叠自动重测与冲突退修，全链路 Fail-Closed。

## 运行测试

```bash
python3 -m unittest discover -s reference/merge-gate -v
```
