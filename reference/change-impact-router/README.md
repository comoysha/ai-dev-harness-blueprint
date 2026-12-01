# change-impact-router

变更文件 → 相关测试快速路由、绑定前后摘要的差异豁免核验与 PR 分支测试包冲突拦截（Fail-Closed）的 Python 3 标准库参考实现。

## 包含能力

- `route_tests`：四层轻量级测试路由（改到的测试本身 → `tests.related` 正则与 `\1` 分组展开 → 同名文件对照 → `tests.always`），让 AI 在开发中只跑相关测试，省算力省时间，全量留给 `gate prepare`。
- `verify_impact_reviews`：校验 `.harness/impact-review.json` 中的 `base_sha256` / `head_sha256` 是否严格匹配当前对比分支的真实 Git blob 摘要，只要源码后续再改即自动失效。
- `classify_platform_impact` & `plan_branch_packages`：严格按配置归属与优先级推断受影响平台（明确登记的 `runtime_paths` 和原生端源码绝不可被网页说明豁免）；与 PR 头部 `分支测试包：...` 声明交叉对比，**有任何遗漏、未知端名或冲突均返回空计划并阻断（Fail-Closed）**。

## 运行测试

```bash
python3 -m unittest discover -s reference/change-impact-router -v
```
