---
name: tunnel-manager
description: Inspect registered routes and local infrastructure health using the Tunnel Manager CLI.
---

# Tunnel Manager

使用本技能前，确认用户提供了期望使用的设备配置与目标通道。运行环境需能调用已安装的 `tm`。

1. 先用 `tm --config FILE config validate` 验证配置，再用 `tm --config FILE tunnels list --json` 确定目标 ID。
2. 使用 `tm --config FILE tunnels check TUNNEL_ID --no-state --json` 获取当前状态和分层证据。只检查范围内的通道。
3. 解释 `status`、`error` 与 `probes`。在查看多项探测时分别说明观测结果，依赖不可用时保留未知状态。命令退出 0 说明检查流程完成。
4. 需要已有监测结果时，使用回环 HTTP API 的 `/api/v1/health`、`/api/v1/topology` 和 `/api/v1/snapshot`。

配置变更、诊断执行和文件操作需要明确的用户意图。保留 SSH 主机指纹校验，避免在回复中输出连接配置、探测输出里的环境标识或私有快照。详细参数见 [使用指南](docs/USAGE.md)。
