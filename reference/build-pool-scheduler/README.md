# build-pool-scheduler

「N 机优先级异构构建池与双层资源背压」的 Python 3 标准库参考实现，覆盖 `local` + `ssh` 节点混合编排、内存背压顺延、共享缓存脏重试与受控私有输入流式脱敏。

## 包含能力

- **混合编排与调度模式（`BuildNode` / `BuildPoolScheduler`）**：支持 `local` 直调与 `ssh` 远程节点按 `pool` 优先级顺序排队；`auto` 模式自动溢流至下一健康且具备目标能力（`ios` / `android`）的节点，`locked` 锁定单机模式在离线、缺能力或资源不足时严格 Fail-Closed。
- **双层资源背压**：
  1. 派单前实时内存余量快检（`probe_headroom` vs `min_free_mb`）；
  2. 命中资源不足后自动标记 15 分钟 `ResourceBlocked` 冷却窗口（默认 `900s`），冷却期内顺延其他节点，避免重复探活打满负载。
- **工具链指纹分桶缓存与单次干净重试（`compute_cache_key` / `execute_with_cache_retry`）**：按 `(repo_id, recipe_name, toolchain_sha256)` 计算共享增量缓存 key；仅对脏缓存失败触发失效 + 最多 `1` 次干净重试，二次失败直接阻断报错。
- **流式日志脱敏（`StreamLogRedactor` / `format_build_error`）**：基于批准私有输入白名单跨分片边界实时掩码替换，并组装单行脱敏 `BuildError` 摘要。

## 运行测试

```bash
python3 -m unittest discover -s reference/build-pool-scheduler -v
```
