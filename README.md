# Tunnel Manager

面向个人基础设施的通道监测与故障诊断 CLI。统一登记本地节点、SSH、反向 SSH 和 Cloudflare Tunnel，查看故障发生在网络、认证、远端执行还是公网入口。

Tunnel Manager monitors existing tunnels and serves local, read-only health snapshots. It runs on Linux with Python 3.12 and uses the system OpenSSH client for SSH targets.

## 能力

- **登记与校验**。用 YAML 管理设备、通道和服务，检查引用关系和探测依赖环，区分反向 SSH 的访问方向、连接发起方和恢复责任方。
- **分层探测**。SSH 检查 TCP、认证和远端执行，Cloudflare 分别检查连接器进程与公网 HTTP。单条通道异常时继续检查其他通道。
- **持续监测**。采集 Linux CPU、内存和系统负载，保留最近一次有效样本、过期标记和通道状态事件。
- **只读接口**。本地 HTTP API 提供健康、拓扑和快照。MCP 客户端可通过 stdio 获取通道状态、拓扑和监测快照。
- **辅助操作**。提供 SSH 配置渲染、受限诊断命令，以及可选的 SafeFS 回收、恢复和对账。

## 五分钟本地演示

需要 Linux、Python 3.12、用于演示探测的 `hostname`，以及用于请求 HTTP API 的 `curl`。演示配置只含本机通道。

```bash
git clone https://github.com/rfRedfeng/tunnel-manager.git
cd tunnel-manager
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install .

tm --config config/demo.yaml config validate
tm --config config/demo.yaml tunnels check --no-state --json
```

预期登记 1 台设备和 1 条通道，`local-demo` 返回 `healthy`。继续采集两次并启动 API。

```bash
tm --config config/demo.yaml monitor start --once --state ./monitor.json
sleep 1
tm --config config/demo.yaml monitor start --once --state ./monitor.json
tm --config config/demo.yaml api serve --monitor-state ./monitor.json
```

在另一个终端读取快照和拓扑。CPU 百分比用两次采样的差值计算，第一轮显示为 `null`。

```bash
curl -fsS http://127.0.0.1:8787/api/v1/health
curl -fsS http://127.0.0.1:8787/api/v1/topology
curl -fsS http://127.0.0.1:8787/api/v1/snapshot
```

演示结束后按 Ctrl+C 退出 API。单次采集的快照会随时间过期，持续运行请参考使用指南。

## 接入只读 MCP

在已激活的虚拟环境中安装可选依赖，然后生成一份本机快照。

```bash
python -m pip install '.[mcp]'
tm --config config/demo.yaml monitor start --once --state ./monitor.json
```

在 MCP 客户端中选择 stdio，启动命令为 `tm --config config/demo.yaml mcp serve --monitor-state ./monitor.json`。客户端负责启动进程，若工作目录不同，请使用绝对路径。可直接复制[使用指南中的客户端配置](docs/USAGE.md#只读-mcp)并替换路径。

连接后先调用 `get_topology`，再用 `get_tunnel_status` 查询 `local-demo`，或用 `get_monitor_snapshot` 查看指标和最近事件。查询只读配置与缓存，无需启动 HTTP API。若返回 `stale: true`，请查看采集时间或重新运行监测。

## 文档

- [使用指南](docs/USAGE.md)涵盖真实设备配置、探测结果、常驻运行、API、MCP 与 SafeFS。
- [项目介绍与简历表述](docs/PROJECT.md)介绍架构、设计取舍和首版范围。
- [Agent 使用手册](SKILL.md)说明如何调用 CLI 并解释结果。

自动恢复尚未实现。SafeFS 适用于受信环境内的可恢复回收，保留期限用于到期预览。

## 开发与测试

```bash
python -m pip install -e '.[test,mcp]'
python -m pytest -q
```

回归使用合成拓扑，替换外部探测，并将权限审计和回收文件写到临时目录。Linux 上的原生 SSH 与 systemd 依赖对应的运行环境。
