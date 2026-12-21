# immutable-runtime-release

「生产运行态只读快照发布与原子软链回滚」的 Python 3 标准库参考实现，用于根治 AI 修改工程底座源码时误伤正在运行的守护进程与合并闸的自举风险。

## 包含能力

- **`git archive` 纯净导出**：从源码仓库导出不含 `.git` 与未跟踪脏文件的不可变快照 `releases/<version>/`，并防御压缩包路径穿越与异常软链。
- **预编译 + 物理只读锁**：发布前执行字节码预编译校验，随后递归施加 `chmod a-w` 去除所有写权限（保留原可执行位），绝不触碰同级存量运行数据目录（如 `browser/`）。
- **离线冒烟门禁**：对只读快照本身逐一验证核心入口 `--help` / 语法，任一失败立即恢复写权限并清理新快照，保持原 `current` 软链不变。
- **原子软链切换与秒级回滚**：通过同级临时软链 + `os.replace` 原子切换 `current`；`rollback()` 支持回退上一版或按唯一版本前缀切换；自动回收超出保留数的旧只读快照（先恢复 `u+w` 再删除）。
- **逻辑路径保持（`stable_platform_root`）**：始终返回 `runtime_root / "current"` 逻辑软链路径，防止 `.resolve()` 将守护进程或启动项锁死在旧物理快照上。

## 运行测试

```bash
python3 -m unittest discover -s reference/immutable-runtime-release -v
```
