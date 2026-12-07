# Agent 脚本索引

本目录按职责组织开发、打包与验证脚本；本地进程启停统一收口在 [`../bin/control.sh`](../bin/control.sh)，运行时连接与超时参数以 `config/` 为准。

## 现有脚本分类

| 类别 | 用途 | 脚本 |
| :--- | :--- | :--- |
| 进程控制 | 本地健康进程启停与探活 | [`../bin/control.sh`](../bin/control.sh) |
| 开发与打包 | 依赖初始化、构建、Sidecar 打包、SQLite 迁移、单测 | `bootstrap.sh`、`build.sh`、`build_desktop_sidecar.py`、`migrate-storage.sh`、`test.sh` |
| 验证检查 | 单元/契约测试、健康探针与冻结包浏览器冒烟 | `test.sh`、`verify-health.sh`、`verify/smoke_frozen_browser.py` |

## 新增脚本规则与覆盖变量

- 新增开发辅助脚本放入 `scripts/dev/`，新增验证/验收脚本放入 `scripts/verify/`，启停脚本只放 `bin/`；既有根目录平铺脚本保持原位不搬迁。
- 脚本级运行覆盖环境变量：`PYTHON_BIN`、`WT_MEDIA_AGENT_HEALTH_HOST`、`WT_MEDIA_AGENT_HEALTH_PORT`、`WT_MEDIA_AGENT_PID_FILE`、`WT_MEDIA_AGENT_LOG_FILE`。
