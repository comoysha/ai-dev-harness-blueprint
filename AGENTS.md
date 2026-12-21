# AGENTS.md

本仓库（`ai-dev-harness-blueprint`）是 **AI-Native 工程底座的公开架构蒸馏仓库与零依赖参考实现**。

## 核心红线

1. **零隐私泄漏红线**：全仓任何文件、测试样例、提交信息、PR 描述与任务评论中，严禁出现真实个人用户名、其他私有仓库/业务产品名、真实 `*.ts.net` 主机名、内网 IP（`100.64.0.0/10`、`192.168.x.x`）、真实个人邮箱或密钥。所有示例统一使用 `acme-app`、`ISSUE-17`、`developer`、`dev-box.example.ts.net`、`node-fast`/`node-mac` 等脱敏占位符。
2. **零第三方依赖红线**：`scripts/*.py` 与 `reference/*/*.py` 必须 100% 仅使用 **Python 3 标准库**，不引入任何第三方运行时包或测试框架依赖。
3. **测试隔离红线**：所有单元测试必须在临时目录中完成，零宿主机状态污染；涉及只读快照（`chmod a-w`）的用例必须在 `tearDown`/`addCleanup` 中先递归恢复用户写权限（`u+w`）再删除临时目录。
4. **本地私有词表扩展**：维护者可在本地未跟踪文件 `.privacy_words.local` 或环境变量 `PRIVACY_GUARD_EXTRA_WORDS` 中补充私有特征词；严禁将私有明文词表提交进 Git 仓库。

## 标准校验命令

```bash
python3 scripts/privacy_guard.py
python3 -m json.tool dev-platform.json >/dev/null
python3 -m json.tool examples/project-manifest.example.json >/dev/null
python3 -m unittest discover -s tests -v
for d in reference/*/; do
  python3 -m unittest discover -s "$d" -v || exit 1
done
```

## 开发与合并闸流程

- 本仓在任务看板使用 7 列「本地简易项目」工作流（无 `agent_review` / `agent_test` 列）。
- 开发完成后在持久化 Worktree 运行上述全量校验，推送分支、创建包含行首四行契约头（`Fixes MU-<n>` / `分支测试包` / `合并后打包` / `合并后部署`）的 PR，并执行：
  `~/.local/share/dev-platform/current/tools/merge/gate.py prepare`
- 合并闸准备通过后，发送固定两段式交接评论，先将负责人交回人类（`--no-start`），再将状态改为 `in_review`。严禁自行改为 `started_2`（测试通过）或擅自执行合并。
