# cross-harness-hook-adapter

跨多编码工具（Agent Harness）的「薄 Hook 适配器 + 纯函数护栏引擎 + 幂等命名空间安装器」Python 3 标准库参考实现。

## 包含能力

- **薄协议适配层（`decode_event` / `encode_response`）**：一套核心规则同时适配异构编码工具 Hook 协议：
  - `codex` 风格：`PreToolUse` 放行返回退出码 `0` + 空 stdout，阻断返回退出码 `2` + stderr；`PostToolUse` 告警经 `hookSpecificOutput.additionalContext` 回传。
  - `agy` 风格：`PreToolUse` 放行返回空 stdout（绝不输出多余 JSON），阻断输出 `{"decision": "deny", "reason": "..."}`；`PostToolUse` 放行输出 `{}`，失败经 `overwriteResult` 回传。
- **补丁解析（`parse_apply_patch`）**：提取 `apply_patch` 目标文件路径与 `+` 新增行，密钥扫描仅针对新增行，删除旧密钥的 `-` 行不会误报。
- **纯函数 `PreToolUse` 护栏**：受保护路径拦截（`.git/`、`.env` / `secrets.env`、项目声明 `hooks.protected_paths` 与 `hooks.protect_main_checkout`）、密钥写入扫描、高危命令拦截与 Build 期全量测试拦截，均配套显式理由逃生阀（`# HOOK_ALLOW_SECRET:`、`# HOOK_ALLOW_DANGEROUS:`、`# FULL_TESTS:`）。
- **纯函数 `PostToolUse` 快检**：`.py` 使用 `ast.parse`（零 `__pycache__` 副作用）、`.json` 使用 `json.loads`、小文件合并冲突标记扫描，以及按 `hooks.post_edit` 执行的受限超时单文件快检（默认 `5s`、上限 `15s`，工具缺失静默跳过）。
- **后台任务轮询 60s 冷却状态机（`evaluate_task_poll`）**：按 `(conversation_id, task_id)` 原子记录最近一次 `status`/`list` 查询时间戳并自动清理过期条目；`kill`/`send_input` 等控制动作永远放行；在 `dispatch_hook` 的仓库反查（`resolve_managed_repo`）**之前**前置执行，完整覆盖非 Git 临时起跑目录；冷却期内返回要求立即结束回合等待 `<SYSTEM_MESSAGE>` 事件唤醒的确定性纠偏提示。
- **按日滚动 30 天护栏观测统计（`record_hook_telemetry`）**：原子更新 `hooks-stats.json`（聚合 `allow`、`block`、`skip_missing_tool`、`by_harness`、`by_event`、`missing_tools`），自动裁剪超过 30 天的旧日期桶，统计读写异常严格 Fail-Open。
- **目标路径反查与 Fail-Open 分发（`dispatch_hook`）**：优先按写入目标路径（回退 `cwd`）向上反查受管仓库与 `project-manifest.json`，非受管仓库直接放行；内部分发异常严格 Fail-Open。
- **幂等命名空间安装器（`HookInstaller`）**：原子替换安装 / 卸载 / 状态查询两套全局 Hook 配置，卸载时仅清理自有命名空间条目，完整保留宿主原有其他钩子。

## 运行测试

```bash
python3 -m unittest discover -s reference/cross-harness-hook-adapter -v
```
