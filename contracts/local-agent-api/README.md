# Local Agent API 契约

供 Desktop Rust 桥通过本机回环调用的控制接口定义：

- 正式定义文件：`v1/local-agent.openapi.yaml`，revision `2026.12.08.3`（由 `tests/test_contract_docs.py` 强校验方法、路径与版本号一致性）。

## 接口清单

| 分组 | 接口列表 | 说明 |
| :--- | :--- | :--- |
| 健康与状态 | `GET /healthz`、`GET /api/v1/health`、`GET /api/v1/status`、`GET /api/v1/events` | 存活探针、聚合健康、运行状态与 SSE 事件流 |
| 会话与主账号 | `POST /api/v1/agent-token`、`POST /api/v1/bit-account/bind` | Desktop 注入签名 Agent Token、读取并绑定本机 BitBrowser 主账号 |
| BitBrowser Profile | `POST /api/v1/bit-browser/profile-scans`、`POST /api/v1/bit-browser/profile-groups`、`POST /api/v1/bit-browser/profile-create`、`POST /api/v1/bit-browser/profile-open`、`POST /api/v1/bit-browser/profile-close`、`POST /api/v1/bit-browser/profile-update`、`POST /api/v1/bit-browser/profile-delete` | Profile 扫描、分组查询及窗口生命周期管理 |
| 账号核验与 Cookie | `POST /api/v1/account-check`、`POST /api/v1/cookie-read`、`POST /api/v1/account-cookie/prepare`、`POST /api/v1/account-cookie/apply`、`POST /api/v1/account-cookie/inspect` | 平台身份核验、Cookie 快照准备、指纹比对写回与只读对账 |
| 代理操作 | `POST /api/v1/proxy-extract`、`POST /api/v1/proxy-mutation`、`POST /api/v1/proxy-write`、`POST /api/v1/proxy-verification`、`POST /api/v1/proxy-assignment` | 本机动态代理提取、写入、只读比对与 Profile 代理分配 |
| 本地目录与日志 | `GET /api/v1/save-directory`、`POST /api/v1/save-directory`、`POST /api/v1/publication-logs` | 下载保存目录读写、当前归属人发布日志查询与清理 |
| 发布草稿与人工现场 | `GET /api/v1/publication-draft/{draft_type}`、`PUT /api/v1/publication-draft/{draft_type}`、`DELETE /api/v1/publication-draft/{draft_type}`、`POST /api/v1/publication-run/{attempt_id}/scene`、`POST /api/v1/publication-run/{attempt_id}/resume`、`POST /api/v1/publication-run/{publication_id}/manual` | 按环境与 Cloud 登录用户隔离的新建输入草稿（支持 `task / batch / plan`，仅限未提交新建输入，Cloud 创建成功后按匹配修订清理）；本人活跃待人工发布现场查询与恢复，或异步领取手动填表尝试 |
| 互动人工现场 | `POST /api/v1/interaction-run/{task_id}/items/{item_id}/scene`、`POST /api/v1/interaction-run/{task_id}/items/{item_id}/resume` | 唤起属主仍保留的有头互动窗口。人工修复后携本次 `scene_id` 提交明确继续请求，由原 worker 向 Cloud 核验同租约执行许可。 |
