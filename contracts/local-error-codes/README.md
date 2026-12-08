# Local Agent 错误码定义

由 `tests/test_contract_docs.py` 自动校验以下定义文件及其 `revision`：

| 定义文件 | 版本 | 覆盖范围 |
| :--- | :--- | :--- |
| `v1/bitbrowser.yaml` | revision `2026.10.30.2` | BitBrowser 本地接口异常、离线/Cloud 不可达拒绝及响应敏感字段禁出约束 |
| `v1/transfer.yaml` | revision `2026.10.23.1` | 保存目录与 Agent Token 拒绝码（返回 HTTP 状态），以及文件下载执行器终态失败原因（回写 Cloud 任务） |
| `v1/publication-draft.yaml` | revision `2026.11.21.1` | 新建发布输入草稿边界校验、原生身份鉴权、乐观锁修订冲突与本地存储错误 |
| `v1/publication-run.yaml` | revision `2026.11.21.2` | 活跃人工现场身份核验、严格会话续接与现场不可用拒绝码 |
| `v1/interaction-run.yaml` | revision `2026.12.08.3` | 互动人工现场属主鉴权、现场 ID 校验及本机原窗口不可用 |
