# Agent 运行配置（`config/`）

运行期唯一读取的配置目录。单键优先级为：**环境变量 > `config/agent.toml` > 代码内置默认值**（具体键映射见 `src/wt_media_agent/runtime/config.py`）。

## 核心规则

- **缺失容错与语法强校验**：配置文件不存在时全部回退至内置默认值（保证冻结 Sidecar 在 Desktop 注入参数前可先行启动）；但文件语法或字段类型非法会直接终止启动并指明错误位置。
- **凭据隔离**：`runtime_token` 等敏感信息只从环境变量读取；加载器会自动忽略 TOML 中任何包含 `token`、`password`、`secret`、`cookie` 等敏感词的键名（仅告警键名、不打印值）。
- **发布镜像约束**：`config_online/` 在打包时整体覆盖本目录，两目录的文件名与配置键集合必须保持 `1:1` 一致（由单测强制校验）。
- **环境矩阵**：`environment`（应用自身环境，开发默认 `dev`、发布默认 `prod`）与 `[cloud].cloud_env`（目标云端环境，对应 `WT_MEDIA_CLOUD_ENV`）均仅接受 `dev / test / pre / prod` 且彼此独立；`cloud.base_url` 须与所选 `cloud_env` 匹配。
- **SQLite 与超时参数**：数据库持久化策略与锁等待由 `database.synchronous`、`database.timeout_seconds` 控制（连接统一开启外键与 WAL）；BitBrowser 请求超时独立读取 `bitbrowser.timeout_seconds`。
- **历史本地库升级**：旧版 SQLite 记录若缺失环境或用户归属，迁移会保留原库并拒绝猜测身份；核实后通过 `--legacy-cloud-env`、`--legacy-user-id`（含在途发布领取时补充 `--legacy-cloud-url`）显式迁移，严禁生成新领取键绕过结果未知的历史请求。
