# Agent 发布配置替换源（`config_online/`）

运行期代码不直接读取本目录；构建发布制品时，打包脚本会将本目录整体覆盖至产物内的 `config/`。

- 本目录与 `config/` 的文件名及 TOML 键集合必须保持 `1:1` 对齐，且严禁写入任何凭据（由 `tests/test_config_shipping.py` 强制校验）。
- 环境参数、超时配置与升级规则详见 [`../config/README.md`](../config/README.md)。
