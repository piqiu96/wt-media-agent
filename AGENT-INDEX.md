# WT Media Agent Index

本文件定义 Agent 仓长期架构与协作规则，不记录临时任务状态或本机绝对路径。

## 1. 职责边界

- **受控任务执行**：执行 Cloud 授权任务并回报进度与证据；正式业务状态统一由 Cloud 裁决（本地执行成功不直接等同于业务终态成功）。
- **跨端分工**：Local Agent 负责运营电脑上的 BitBrowser、Profile、Cookie、浏览器自动化、代理与本地文件落盘；云端内容发现与 FFmpeg 视频合成归 `wt-media-cloud`；Sidecar 生命周期与原生桥归 `wt-media-desktop`。

## 2. 协作与上下文加载

- **L0 单仓小改**：直接定位目标模块修改并运行对应测试，不自动建 CHG；若存在 `.ai/WORK_STATE.md` 按交接指令执行。
- **L1 / L2 变更**：以 Workspace `delivery/active/<CHG>/change.md` 确定的范围与引用文档为准，完成后按交付规则回写 `change.md`。涉及跨仓契约或职责变更先回 Workspace 定稿。
- **按需加载**：先用 `DIRECTORY_MAP.md` 区分 Local / Cloud / 共用模块，再读直接依赖与测试；禁止默认全仓扫描或遍历 `.venv/`、缓存与构建产物。

## 3. 本仓工程约束

- **统一装配**：`bootstrap/app.py` 统一初始化配置、日志、存储与证书信任链，按 Local、Cloud、Sidecar 运行模式装配服务。冻结二进制默认启用内置 `certs/ca-bundle.pem`，保持 TLS 证书与主机名校验开启。
- **执行与平台分层**：
  - `runner/` 负责任务租约、互斥、检查点与上报编排；`executors/` 负责具体传输执行；底层 `drivers/`、`clients/`、`services/`、`storage/` 不反向依赖上层执行器。
  - 浏览器引擎驱动统一抽象在 `drivers/browser/`（`BrowserRuntimeDriver` 协议、`bitbrowser/` 适配、完整可用的 `local_chromium.py` 与公共 `BrowserSession` / `ProfileReadSession`，经 `browser.driver` 配置切换）；`clients/` 仅保留第一方基础设施客户端（`cloud/` 与 `transfer/`）。
  - 第三方平台能力对称收敛在 `platforms/`（`core/` 为 `BasePlatformApiClient`/`ProfileProxyResolver`/`AnonymousPoolProxyResolver`/`DomOperator`/`PlatformRegistry` 公共底座，各平台包 `platforms/{baidu,bilibili,xhs}/` 独立持有 `manifest`/`rules`/`api`/`identity`/`metrics`/`publisher`/`publication_check`/`interaction`/`adapter` 与集中隔离的 `dom/` 目录；禁止跨平台导入、禁止裸 `urllib` 调平台、禁止在 `dom/` 外编写 Playwright 选择器；不依赖任务存储或 Cloud 任务客户端）。
  - 发布方式由 Cloud `sconf.toml` `publish_policy` 控制（B 站默认 `DIRECT_API` 可切 `BROWSER_UI`，百家号默认 `BROWSER_UI`）；自动 `BROWSER_UI` 恒无头，有头仅由用户显式手动触发（`manual-fill` 与人工开窗）；桌面端短耗时控制走 `local_api/` 回环同步接口。
- **配置与安全**：运行期只读 `config/`，`config_online/` 仅作打包覆盖源；TOML 加载器自动忽略敏感键名（凭据只从环境变量或运行桥注入）。日志由 Agent 自行落盘（严禁打印凭据、签名 URL 或隐私路径），Desktop 不全量转存。
- **外部副作用底线**：所有外部写操作须绑定有效授权；高风险动作结果未知时上报 `result_uncertain`，禁止盲目自动重试。

## 4. 修改与验证

- 最小范围验证优先，不修改依赖锁文件或生成产物，不覆盖他人工作区改动。
- 修改 `contracts/` 时须同步更新对应目录 `README.md` 并通过 `tests/test_contract_docs.py`；修改 Cloud 或本地接口时同步核对消费方。
- 涉及真实浏览器、账号或外部平台的 E2E 验证必须显式 opt-in 并确认环境授权。
