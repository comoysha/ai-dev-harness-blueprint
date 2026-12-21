# 03 · 基于 Tailscale 私有组网的异地移动端真机验收闭环（核心主打 2）

把开发现场变成“热验收现场”只是完成了一半。对于同时并行推进 5～6 个含 iOS / Android / Web 客户端的开发者来说，如果每次验收都必须坐在开发机前插 USB 数据线、打开终端起端口转发，人类就会重新沦为流水线的物理瓶颈。

本蓝图利用 **Tailscale 私有网状组网 + 内部 OTA 安装页 + 客户端环境契约**，打通了「**离开电脑 → 手机随手装包 → 直连热现场真机测试 → 手机点通过触发自动合并上线**」的完整闭环。

---

## 整体闭环架构

```mermaid
flowchart LR
    Phone["验收手机 (4G / 5G / 外出 Wi-Fi，已加入 Tailnet)"]
    Hub["内部 OTA 安装页: https://dev-box.example.ts.net"]
    TS["Tailscale Serve (HTTPS 终止，仅限 Tailnet 私有访问)"]
    LocalTB["本机热测试台 + API (127.0.0.1:41709)"]
    DB["隔离快照数据库副本 (isolated-copy)"]
    Tracker["移动/网页端任务看板"]

    Phone -->|"1. 打开安装页，点击 ISSUE-17 测试包"| Hub
    Hub -->|"2. 下发带专属 API 地址的 iOS/Android 分支包"| Phone
    Phone -->|"3. 真机请求 https://dev-box.example.ts.net:51709"| TS
    TS -->|"4. 端口映射 (本机端口 + 10000)"| LocalTB
    LocalTB -->|"5. 只读/隔离副本读写"| DB
    Phone -->|"6. 验收完成，在手机把状态改为「测试通过」"| Tracker
```

---

## 三道网络与权限关口

任何一台外出的手机能成功连回本机某个任务（如 `ISSUE-17`）的隔离测试台，必须依次通过三道关口——**缺一不可**：

| 关口 | 检查内容 | 责任组件 | 核心规则 |
|---|---|---|---|
| **1. 服务真在跑且归属正确** | `127.0.0.1:<worktree_port>` 上存在监听进程或 Docker 容器 | 项目 `testbench.up` + `client_env_contract` | 监听 PID 的 `cwd` 或容器 Label 必须严格匹配当前 Worktree；禁止监听 `0.0.0.0` 暴露到局域网 |
| **2. Tailscale Serve 全生命周期自动托管** | `https://<tailscale_host>:<worktree_port + 10000>` 正确反代至本地端口，并在收尾时精确回收 | `prepare` / `restore` / `teardown` 自动托管 | 采用确定性公式 **`对外端口 = 本机端口 + 10000`**；`prepare` 与宿主机重启 `restore` 自动核验本地进程归属后执行 `expose`；**严禁开启公网 Funnel**；`teardown` 仅在配置排他精确匹配 `127.0.0.1:<port>` 时才执行 Fail-Closed `unexpose` 并读回复核，防止误撤其他服务 |
| **3. Tailscale ACL 放行** | `policy.hujson` 中手机所在设备组允许访问 `<port_range + 10000>` | `onboard` + GitOps ACL 仓库 | 新项目接入时体检自动检查端口段是否在 ACL 放行范围；缺口由工具自动生成分支和 PR，**交由人类在 GitHub 合并上线**，Agent 不直接修改 ACL 线上控制台 |

> **本机代理与 Fake-IP 避坑提示**：开发机若开启了本机 HTTP/SOCKS 或 TUN 透明代理（典型特征是域名被劫持解析到 `198.18.0.0/15` Fake-IP 网段），直接访问 `https://dev-box.example.ts.net:...` 往往会超时或握手失败。契约校验器提供两层严格 TLS 逃生模式：
> 1. 常规 HTTPS 失败时，可通过 `connect_ip_command`（如 `tailscale ip -4`）结合 `curl --noproxy '*' --resolve <host>:<port>:<tailscale_ip>` 重试；
> 2. 在纯 Python 进程内或检测到目标域名解析落入 `198.18.0.0/15` Fake-IP 段时，可在进程内起一个临时 `127.0.0.1:0` 回环转发器直连真实 Tailnet IP，并**始终对原 `dev-box.example.ts.net` 主机名执行完整的 TLS SNI 与证书链校验**（严禁降级 `verify=False`），同时在校验结果中诚实标注 `route: "explicit-resolve"`。

### Tailscale Serve 全生命周期闭环与交付地址协议

Tailscale 映射不再依赖某个发包脚本“顺手开一下”，而是纳入热测试台的完整生命周期托管：
- **启动与恢复自动暴露（`prepare` / `restore`）**：热测试台就绪并完成归属核验后自动执行 `expose`，宿主机重启恢复热现场时同步重建对应端口映射；
- **排他精确匹配自动撤销（`teardown`）**：Worktree 安全回收前，先读取当前 Serve 配置，**仅当该对外端口排他且精确指向 `127.0.0.1:<worktree_port>` 时**才执行 `unexpose`，撤销后再次读回复核（Fail-Closed）；若发现端口已被其他宿主机服务占用，拒绝盲删并告警；
- **交付评论强制贴远程访问地址**：只要 `gate prepare` 起好了测试台并输出 Tailscale 地址，交付评论的「结果 / 你来验证」栏**必须直接贴出完整远程 HTTPS 地址**（`https://dev-box.example.ts.net:<port+10000>/<具体验证路径>`），禁止只给手机无法打开的 `http://127.0.0.1:<port>`；若远端暴露未开通须如实说明。

---

## 内部 OTA 安装页（Install Hub）与自动下架

移动端分支测试包彻底绕开 TestFlight 审核等待与 USB 插线，通过只对个人 Tailnet 开放的内部安装页分发：

1. **严格按项目来源自动归组**：安装页读取安装包所在 Worktree 的 `main_root`，归入主项目卡片下，程序自动命名为 `项目 · ISSUE-17 · iOS` 或 `项目 · ISSUE-17 · Android`，禁止人工传参拼名导致页签分裂。
2. **仅展示正在 `in_review` 的分支包**：静态页面在打开时实时向本机安装页守护进程查询状态，**只有当前状态为 `in_review` 的任务才展示对应分支包卡片**，并同时列出测试台的电脑端地址与手机端 Tailscale 地址；尚未进审阅或已合并关闭的卡片一律隐藏或自动下架（`hub remove`）。
3. **双端安装机制**：
   - **iOS**：生成与 `.ipa` 摘要绑定的版本化 `manifest.plist`，通过 `itms-services://?action=download-manifest&url=...` 触发无线 OTA 安装（分支测试包使用独立测试 `bundle_id`，与手机上日常使用的正式版共存、数据完全隔离）。
   - **Android**：提供签名 `.apk` 直链，手机浏览器下载后一键安装，并通过只读 `aapt2` / `apksigner` 校验真实签名证书指纹与来源构建回执。

---

## 核心可信闭环：包内后端地址与环境契约自动绑定

异地验收最容易发生的“幽灵事故”是：**测试包以为自己连的是 `ISSUE-17` 测试台，实际上因为打包缓存或默认值漂移连回了正式线上库，或者装了一个旧提交打出来的包**。

本蓝图通过 [`reference/client-env-contract/`](../reference/client-env-contract/) 中的环境契约机制，用密码学哈希和只读运行探针彻底封死这个漏洞：

### 阶段 1：`resolve` 生成不可变契约

在 `gate prepare` 准备发包前，先固化一份不可变契约（含唯一 `fingerprint`）：
- **代码基准**：当前干净 Git 提交完整 SHA（`sha`）；
- **隔离端口与公开地址**：任务 Worktree 槽位端口（`worktree_port`）与派生出的任务专属 Tailscale 地址 `public_url`（例如 `https://dev-box.example.ts.net:51709`）；
- **隔离数据快照**：读取初始化时落盘的快照清单（`mode="isolated-copy"`、`clone_id`、`source_id`、`database_id`、`snapshot.sha256`），禁止 `clone_id == source_id`。

### 阶段 2：构建注入与候选包落盘

构建器/发包脚本把该契约确定的 `public_url` 与 `sha` 打入测试包内部的运行时配置（例如 `Payload/App.app/runtime-config.json` 与 `Info.plist`）。

### 阶段 3：`verify_artifact` 发包后反向全链路核验

安装页覆盖旧包之前，必须通过严格核验（Fail-Closed，任意一步失败立刻保留原安装包并阻断进入验收）：

1. **检前检后双哈希防 TOCTOU**：先算安装包文件 `SHA-256`，调用包内 inspector，验证完成后再算一次文件 `SHA-256`，确保文件在验证过程中未被替换。
2. **只认包内真实配置，不信外围元数据**：inspector 必须真正解压/读取 `.ipa` 或 `.apk` 内部配置文件，明确给出读取位置证据（`evidence`）；**严禁用安装页旁边的 `meta.json` 或环境变量期待值冒充包内配置**。
3. **地址与提交强一致**：
   - `inspected.build_commit` 必须匹配 `contract.sha`；
   - `inspected.api_url` 必须逐字等于 `contract.public_url`（`https://dev-box.example.ts.net:51709`）；若为无后台本地应用（`mode="local"`），则强制要求 `api_url` 为空。
4. **反向打通三条路由与数据库同一性**：沿 `backend`（`127.0.0.1:<api_port>`）、`testbench`（`127.0.0.1:<worktree_port>`）与安装包里读出的 `public_url` 分别请求健康端点，确认：
   - 三条路径返回的 `commit` 均匹配当前提交；
   - 三条路径返回的运行实例标识（`[pid, started_at]`）**完全一致**（确保 Tailscale 暴露的公网端口没有意外指到另一个 Worktree 的测试台）；
   - 数据库只读事务探针确认当前后端实际连接的正是契约登记的那份 `isolated-copy` 快照副本。

---

## 异地真机验收的人类操作体验

对人而言，所有底层端口计算、证书校验、容器核验与契约比对都完全透明。一次完整的异地真机验收只需 4 步：

1. **收到 IM 通知**：手机收到「`ISSUE-17` 已过代码审，等你验收」消息（附带产品语言改动摘要、安装页直达链接与任务专属测试台地址）。
2. **点开安装页装包**：确认手机开启 Tailscale，点击卡片上的安装按钮无线安装分支测试包。
3. **直连热现场真机测试**：打开新装的分支测试 App，它内部已自动硬编码连回 `https://dev-box.example.ts.net:<port+10000>` 对应的隔离后端和克隆测试数据，随手点测交互与真实接口。
4. **手机一字拍板触发上线**：确认无误后，直接在手机端把任务状态改成「测试通过」（或直接在 PR 下回复口令）。开发机上的合并闸立刻接管：**复核确认人 → 钉死 SHA 合并 → 回收热现场与端口 → 下架分支测试包 → 后台重打正式主包并盯梢到线上生效**。

---

## 扩展注记：非原生客户端双层验收策略

除原生 iOS（`.ipa`）与 Android（`.apk`）直装分支包外，多端产品线还常包含微信小程序与 Expo / React Native 跨端应用。本蓝图同样为它们设计了「**自动化预览层 + 真机终验层**」的双层验收契约：

### 1. 微信小程序（`mp-weixin`）：同源 H5 预览自动化 + 体验版双层恢复

微信开发者工具在后台无人值守场景下稳定性差、登录态易过期。底座将验证拆成两层：
- **第一层（开发自测与 `agent_test` 自动化）**：使用本地隔离编译的**同源 H5 预览测试台**（统一手机竖屏视口），由无头/有头浏览器测试工具执行增量 UI 断言与截图看图裁决，零依赖微信桌面客户端；
- **第二层（人类真机扫码终验）**：仅在代码审与 H5 预览均通过（或 `agent_test` 输出 `handoff_human`）后，才延迟触发 `publish-branch` 上传微信小程序**分支体验版**并流转 `in_review`；涉及静默登录、授权弹窗、真机扫码/拍照与微信支付等微信原生专属能力时，留给人类真机扫码验证，同时在测试台支持「本地服务探活 + 体验版版本号核对」的双层恢复机制。

### 2. Expo / React Native：纯 JS 热重载与原生指纹变动分流交付

Expo 项目每次改动都全量重打原生 `.ipa/.apk` 会严重拖慢验收节奏。底座引入**原生指纹（native fingerprint）**分流策略：
- **纯 JS / TS 业务层改动（原生指纹未变）**：直接通过热重载或 OTA JS Bundle 推送至已装好的开发客户端，数秒内完成真机与模拟器增量验收，免去冗长的 Xcode / Gradle 原生重编；
- **原生依赖 / 插件 / 权限声明改动（原生指纹变化）**：自动判定必须走完整分支原生包构建路径，重新生成并校验 `client-env-contract` 包内地址契约后发布至内部 OTA 安装页，确保人类验收手机上永远不会出现「新 JS 调用旧原生模块」导致的运行时闪退。
