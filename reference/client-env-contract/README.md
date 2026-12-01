# client-env-contract

客户端分支测试包自动绑定任务专属 Tailscale 后端地址、隔离数据快照证明与双哈希防篡改校验的 Python 3 标准库参考实现。

## 包含能力

- `derive_tailscale_public_url`：根据 `worktree_port + 10000` 计算任务专属 Tailscale HTTPS 地址。
- `resolve_contract`：将当前干净 Git 提交、Worktree 端口、Tailscale 公网地址和 `isolated-copy` 数据快照摘要固化为不可变契约与 `fingerprint`。
- `verify_live_environment`：沿 `backend`、`testbench` 与 `public`（Tailscale）三条路径同时探活，要求三者返回的 `commit` 与运行实例标识（`pid` / `started_at`）完全一致，并要求数据库只读探针证明当前连接确为该任务的隔离快照副本。
- `inspect_zip_artifact` & `verify_artifact`：真实读取 `.ipa` / `.apk` ZIP 包内的运行时配置文件（拒绝以外部 metadata 替代），校验文件前后双哈希防 TOCTOU 替换，并核对包内 `api_url == contract.public_url`。

## 运行测试

```bash
python3 -m unittest discover -s reference/client-env-contract -v
```
