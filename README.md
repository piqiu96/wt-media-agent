# wt-media-agent

WT Media 的 Python 受控执行端，包含运行在运营电脑上的 Local Agent（由 Desktop 作为 Sidecar 托管）与运行在服务端的 Cloud Agent。

## 核心目录

| 目录 | 说明 |
| :--- | :--- |
| `src/wt_media_agent/bootstrap/` | 唯一生产初始化链路及各运行模式入口 |
| `src/wt_media_agent/runtime/` | 配置加载、运行目录解析、日志与内置证书挂载 |
| `src/wt_media_agent/clients/` | BitBrowser、Cloud 与第三方平台基础客户端 |
| `src/wt_media_agent/platforms/` | 平台发布、原稿核验与公开数据采集能力 |
| `src/wt_media_agent/services/` | 浏览器 CDP 控制、Cookie、代理与本地文件校验 |
| `src/wt_media_agent/runner/`、`executors/` | 任务租约编排、异常恢复与文件下载执行 |
| `src/wt_media_agent/local_api/` | 仅监听本机回环的控制 API（由 Desktop Rust 桥代理） |
| `src/wt_media_agent/storage/` | 本地 SQLite 状态与 Schema 迁移 |
| `contracts/` | Agent 维护的本地 API、事件、状态枚举与错误码契约 |

## 配置与本地存储

- **配置加载**：运行期只读取 `config/agent.toml`，支持按环境变量逐键覆盖（如 `WT_MEDIA_BITBROWSER_API_URL`、`WT_MEDIA_BITBROWSER_TIMEOUT_SECONDS`，详见 [config/README.md](config/README.md)）。打包发布时以 `config_online/` 整体覆盖 `config/`；敏感凭据仅从运行环境注入，不落配置文件。
- **环境标识**：应用环境 `environment`（`WT_MEDIA_ENV`）与目标云端 `cloud_env`（`WT_MEDIA_CLOUD_ENV`）均只接受 `dev / test / pre / prod` 且相互独立（如开发态 Agent 可连接 `prod` Cloud）。
- **SQLite 路径**：迁移脚本 `scripts/migrate-storage.sh` 按 `--db-path` $\rightarrow$ `--data-dir` / `WT_MEDIA_AGENT_DATA_DIR` $\rightarrow$ 默认目录（源码态为 `<repo>/.local/data`，冻结或生产态为系统应用数据目录如 macOS `~/Library/Application Support/WTMedia/Agent`）初始化 `local-agent.sqlite3`，记录在 `schema_migrations` 中且幂等可重入。

## 常用开发与验证命令

```bash
scripts/bootstrap.sh                              # 初始化虚拟环境与依赖
scripts/test.sh                                   # 运行单元与契约测试
scripts/build.sh                                  # 构建检查
scripts/migrate-storage.sh --data-dir /tmp/agent  # 本地 SQLite 迁移验证
scripts/verify-health.sh                          # 临时实例健康探针校验
```

本地健康进程控制（`status` 同时校验进程存活与 HTTP 健康响应）：

```bash
bin/control.sh start
bin/control.sh status
bin/control.sh stop
```

## 浏览器发布依赖与 Sidecar 验证

浏览器发布通过 Playwright 连接本机已运行的 BitBrowser Profile（无需单独执行 `playwright install` 下载浏览器；Cloud 模式不启动浏览器驱动）：

```bash
# 安装 Local Agent 浏览器依赖（构建 Desktop Sidecar 同样须使用该环境）
uv pip install --python .venv/bin/python -e ".[local]"

# 隔离浏览器回归（需本机安装 Chrome，自动阻断外网请求，不触发真实平台发布）
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests/browser -p "test_*.py"

# 校验打包后的冻结 Sidecar 二进制
PYTHONPATH=src .venv/bin/python scripts/verify/smoke_frozen_browser.py --binary <packaged-sidecar>
```
