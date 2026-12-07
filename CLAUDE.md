# WT Media Agent（Claude Code 入口）

## 项目定位

`wt-media-agent` 是 Python 受控执行工程。Local Agent 负责运营电脑上的 BitBrowser、Profile、Cookie、代理与本地文件落地；Cloud Agent 与其共用核心运行时框架。正式业务状态由 Cloud 裁决，云端内容发现与视频合成归 Cloud。

## 关联工程

物理路径统一由 Workspace `config/repository-map.yaml` 维护：
- `wt-media-cloud`：业务事实中心、HTTP API、任务状态及云端发现/合成执行。
- `wt-media-desktop`：Tauri 2 原生壳、系统桥与 Local Agent Sidecar 生命周期。
- `wt-media-workspace`：产品、架构、跨仓契约、规范与交付控制面（不作为运行依赖）。

## 接单与导航

1. 先读 [AGENT-INDEX.md](AGENT-INDEX.md) 确认本仓架构与验证约束；位置或运行模式不明时查 [DIRECTORY_MAP.md](DIRECTORY_MAP.md)。
2. **L0 快路径**（单仓小 Bug、局部重构）：不建 CHG，直接定位代码并跑最小单测；或按 `.ai/WORK_STATE.md` 执行。
3. **L1 / L2 变更**：按关联 `delivery/active/<CHG>/change.md` 划定的 Agent 范围实施，禁止默认全仓扫描。

## 核心红线

- Agent 不直接连接 Cloud MySQL，不自行裁决正式业务对象的最终状态。
- 高风险外部动作须经任务授权；结果无法确认时必须上报 `result_uncertain`，严禁盲目重试。
- 涉及跨仓契约、系统架构或变更扩围时，先回 Workspace 更新共同定义。
