# WT Media Agent：目录地图

用于定位模块、区分运行模式与查找验证入口；架构约束见 `AGENT-INDEX.md`。

## Python 源码与配置

| 位置 | 职责 | 运行模式 | 适用任务 |
| :--- | :--- | :--- | :--- |
| `src/wt_media_agent/bootstrap/` | 统一资源装配与各模式进程入口 | Local / Cloud / Sidecar | 启动顺序、服务注册 |
| `src/wt_media_agent/runtime/` | 配置解析、路径、日志、内置 CA 选择与版本信息 | 共用 | 配置项、日志与冻结包环境 |
| `src/wt_media_agent/clients/cloud/` | Cloud 协议客户端与版本兼容握手 | 共用 | Agent Token、文件传输与发布/指标租约 |
| `src/wt_media_agent/clients/bitbrowser/` | BitBrowser 本地 API 客户端 | Local | Profile 扫描、窗口开关与配置读写 |
| `src/wt_media_agent/clients/` | 各平台基础 HTTP 客户端与身份查询 | 主要为 Local | 平台接口调用与响应解析 |
| `src/wt_media_agent/platforms/` | 平台级发布、原稿核验与公开指标采集实现 | 主要为 Local | 百度/B 站等浏览器与 API 组合能力 |
| `src/wt_media_agent/services/` | 浏览器会话/CDP、Cookie、代理与本地文件校验（`files/`） | Local / 共用 | 浏览器控制细节与文件摘要校验 |
| `src/wt_media_agent/runner/`、`executors/` | 任务租约循环、恢复编排与文件下载执行 | 共用 | 租约续期、断点恢复与结果结算 |
| `src/wt_media_agent/storage/` | 本地 SQLite 状态存储与迁移 | 共用 | 检查点、发布草稿与本地幂等记录 |
| `src/wt_media_agent/local_api/` | 供 Desktop Rust 层代理的回环 HTTP 控制接口 | Local | 本机状态、Profile/Cookie/代理操作、草稿 |
| `src/wt_media_agent/adapters/` | 适配扩展预留目录 | 按需 | 新执行器适配 |
| `contracts/` | 本地 API、事件、状态枚举与错误码契约 | Local / 共用 | 对 Desktop 接口与契约演进 |
| `config/`、`config_online/`、`resources/` | 开发运行配置、发布替换配置与内置根证书 | 共用 | 配置默认值、打包替换与 HTTPS 信任链 |

## 测试与工具入口

- **单元与契约测试**：`tests/`（如契约一致性 `tests/test_contract_docs.py`、发布配置检查 `tests/test_config_shipping.py`、隔离浏览器测试 `tests/browser/`）。
- **开发与打包脚本**：`scripts/`（详见 `scripts/README.md`，含 Sidecar 打包 `scripts/build_desktop_sidecar.py` 与冻结包冒烟 `scripts/verify/smoke_frozen_browser.py`）。
- **本地启停**：`bin/control.sh {start|status|stop|help}`。

## 默认跳过目录

日常检索默认跳过：`__pycache__/`、`.pytest_cache/`、`.venv/`、构建产物、日志/覆盖率输出、锁文件与 `.git/`。
