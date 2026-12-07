# Local Agent 事件 Schema

面向 Desktop 本地页面的 SSE 事件载荷定义（由 `tests/test_contract_docs.py` 校验文件名与 `revision`）：

- `v1/status.yaml`（revision `2026.07.14.8`）：Local Agent 运行状态事件：
  ```text
  event: status
  data: {"agent_id":"...","status":"idle","current_task_id":null,"pending_result_count":0}
  ```
- `v1/runtime-environment.yaml`（revision `2026.07.14.9`）：脱敏运行环境事实与已核验 Profile 在线状态载荷。
