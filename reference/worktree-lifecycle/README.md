# worktree-lifecycle

任务级持久化 Worktree、固定端口槽位、初始化指纹缓存、宿主机/Docker 归属核验与防丢活安全收尾的 Python 3 标准库参考实现。

## 包含能力

- `slugify` & `WorktreeManager.create_or_reuse`：将工作区绑定到任务生命周期（`~/.harness/managed-worktrees/<slug>/<repo>` + 可读软链 `<main_parent>/<repo>-wt-<slug>`），通过 `.git/info/exclude` 隐藏身份证 `.harness-workspace.json`。
- `PortSlotRegistry`：基于原子目录锁的端口槽位表，结合 `127.0.0.1` `SO_REUSEADDR` 真实探测跳过被占端口。
- `compute_setup_fingerprint`：基于初始化命令、端口、配置子集与锁文件生成 16 位 SHA-256 指纹，命中缓存时跳过重复初始化。
- `verify_host_listener_ownership` & `verify_docker_ownership`：核验监听 PID 工作目录或 Docker 容器只读标签、`127.0.0.1` 端口绑定与隔离数据 bind mount（不读容器环境变量密钥）。
- `WorktreeManager.teardown`：Fail-Closed 防止丢失未提交改动、未推送提交或 PR 合并后新增提交。

## 运行测试

```bash
python3 -m unittest discover -s reference/worktree-lifecycle -v
```
