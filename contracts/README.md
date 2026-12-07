# Agent 契约总览

## 1. 本仓维护的本地契约

每个子目录在 `v1/` 下维护正式契约定义，并由 `tests/test_contract_docs.py` 自动校验 `README.md` 中的文件名、端点列表与 `revision` 一致性：

| 子目录 | 说明 |
| :--- | :--- |
| [`local-agent-api/`](local-agent-api/README.md) | Desktop 通过回环地址调用的 Local Agent HTTP 控制接口 |
| [`local-event-schemas/`](local-event-schemas/README.md) | 面向 Desktop 本地状态页的 SSE 事件载荷 Schema |
| [`local-status-enums/`](local-status-enums/README.md) | Local Agent 进程与组件运行状态枚举 |
| [`local-error-codes/`](local-error-codes/README.md) | BitBrowser、文件下载、发布草稿与人工现场恢复错误码 |

## 2. 消费的 Cloud 契约

Agent 作为消费方调用 `wt-media-cloud` 维护的 Cloud-Agent API（源码锁定预期主版本与修订号，不在本仓重复复制 OpenAPI 文件）：

- 覆盖兼容检查、Agent Token 鉴权、文件下载租约（`file-transfer`）、B 站公开指标采集及发布执行链路（`/api/v1/cloud-agent/publication-task/claim`、`/{id}/report`、`/{id}/complete` 与原尝试恢复查询 `/{id}/attempt/{attempt_id}`）。
