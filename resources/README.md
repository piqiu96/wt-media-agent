# 冻结包内置根证书（`resources/`）

`ca-bundle.pem` 原样提取自官方 PyPI 发布的 `certifi 2026.7.22`（Mozilla 公共根证书库，采用 `ca-bundle.LICENSE` 中的 MPL-2.0 协议），来源版本与文件 SHA-256 锁定在 `ca-bundle.json` 中。

Sidecar 打包时会校验哈希并将 PEM、元数据与许可证嵌入可执行文件的 `certs/` 目录。冻结态 Agent 启动时默认加载该证书包以完成 Cloud HTTPS 校验（始终开启证书链与主机名校验）；私有 CA 环境可通过显式设置 `SSL_CERT_FILE` 覆盖。

## 升级步骤

1. 从官方 PyPI 获取新版本 `certifi` wheel 包，原样复制其中的 `certifi/cacert.pem` 与许可证文件（禁止手工编辑证书内容、导出开发机系统钥匙串或绑定单站点业务证书）。
2. 更新 `ca-bundle.json` 中的版本号与 PEM 文件 SHA-256。
3. 运行 `python3 -m unittest tests.test_bundled_ca`，重新构建 Sidecar，并在不设置 `SSL_CERT_FILE` 的前提下验证冻结进程可正常访问线上 Cloud HTTPS。
