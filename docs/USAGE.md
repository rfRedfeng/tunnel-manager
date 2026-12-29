# 使用指南

## 安装与配置

先按 [README](../README.md) 安装并运行本机演示。真实 SSH 或远端 Cloudflare 连接器检查需要本机有 OpenSSH 客户端，并能以配置中的身份访问已登记设备。

```bash
tm --help
tm --config config/topology.example.yaml config validate
```

配置定位优先使用全局 `--config`，通常放在子命令之前。默认读取 `$XDG_CONFIG_HOME/tunnel-manager/devices.yaml`，在未设置 XDG 配置目录时使用 `~/.config/tunnel-manager/devices.yaml`。

```bash
install -d -m 700 "${XDG_CONFIG_HOME:-$HOME/.config}/tunnel-manager"
install -m 600 config/topology.example.yaml \
  "${XDG_CONFIG_HOME:-$HOME/.config}/tunnel-manager/devices.yaml"
tm config validate
```

完整示例中的远程通道默认禁用。换成你自己的值并手工确认连通后，再逐条启用。配置可包含主机名、用户和私钥路径，私钥由 OpenSSH 管理。使用预先确认的主机指纹初始化 `known_hosts`。

| 通道类型 | 配置要点 |
| --- | --- |
| `local` | `source` 和 `target` 指向本机，检查命令从内置白名单中选取。 |
| `ssh` | `connection_profile` 写入对应的 `host`、`port`、`user`，可选填 `key`。 |
| `reverse-ssh` | 登记已建立的反向监听端口。将 `initiator` 和 `recovery_owner` 设为 `target`，将 `controllable` 设为 `false`。 |
| `cloudflare` | 登记连接器运行位置和 `public_url`。如通过 SSH 检查连接器，可把 SSH 通道 ID 填入 `probe_dependencies.connector`。 |

## 检查与定位故障

```bash
tm devices list --json
tm topology show --json
tm tunnels check --no-state
tm tunnels check edge-ssh -v
tm tunnels check edge-ssh --json
tm ssh-config render
```

检查结果中的 `status` 包括 `healthy`、`degraded`、`unavailable`、`unknown` 和 `disabled`。同时查看 `error` 与 `probes` 可区分连接被拒、认证失败、指纹不符、命令执行失败或依赖不可用。检查命令正常完成时退出码为 0，脚本应读取 JSON 中每条通道的 `status`。

配置可通过 `devices add/update/remove` 和 `tunnels add/update/remove` 修改。新增、更新接受 `--data` JSON 或 `--data @文件`。`ssh-config render` 默认打印，可用 `--write --path` 写入单独的 SSH 配置文件。

## 持续监测与 HTTP API

```bash
# 终端一
tm monitor start --interval 15 --workers 3

# 终端二
tm api serve
```

两个进程默认使用 `~/.local/state/tunnel-manager/monitor.json`。如果采集时传 `--state`，启动 API 时用 `--monitor-state` 指向同一文件。持续监测会读取可达 Linux 执行环境的 `/proc` 指标，使用最近一次有效样本标记采集失败后的过期数据。

| 端点 | 内容 |
| --- | --- |
| `GET /api/v1/health` | API 自身、监测数据新鲜度和基础设施健康。 |
| `GET /api/v1/topology` | 登记的设备、通道和服务。 |
| `GET /api/v1/snapshot` | 最近快照、通道状态、指标与状态事件。 |

三个端点均支持 `HEAD`，响应包含 `X-Schema-Version`。HTTP 状态表示请求能否处理，被监测对象的健康读 JSON 字段。服务仅绑定 `127.0.0.1`，无 HTTP 鉴权。实际拓扑含设备标识和服务地址，详细 CLI 探测也可能含主机地址或命令输出。公开展示使用示例数据。

### systemd 用户服务

部署模板约定虚拟环境位于 `~/.local/share/tunnel-manager/venv`，使用默认的设备配置和快照路径。从仓库目录执行。

```bash
python3.12 -m venv "$HOME/.local/share/tunnel-manager/venv"
"$HOME/.local/share/tunnel-manager/venv/bin/python" -m pip install .
install -d "$HOME/.config/systemd/user"
install -m 644 deploy/*.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now tunnel-monitor.service tunnel-api.service
journalctl --user -u tunnel-monitor.service -u tunnel-api.service -n 30
```

要停止并取消自启，执行 `systemctl --user disable --now tunnel-api.service tunnel-monitor.service`。自定义安装路径时修改服务模板的 `ExecStart`。

## 只读 MCP

### 1. 准备同一份配置和缓存

在项目根目录执行以下命令。演示只采集本机，正式接入时可直接使用现有监测器写出的 `monitor.json`。

```bash
source .venv/bin/activate
python -m pip install '.[mcp]'
tm --config config/demo.yaml monitor start --once --state monitor.json
tm mcp serve --help
```

若要持续更新，把采集命令中的 `--once` 换成 `--interval 15`，保留该终端运行。单次采集后 CPU 使用率可以为 `null`，第二次采样才有差值。

### 2. 配置客户端

支持 `mcpServers` 的客户端可以使用下列 JSON。将三处 `/absolute/path/tunnel-manager` 替换成项目的绝对路径。使用其他配置格式时，选择 stdio 并分别填入相同的可执行文件与参数列表。

```json
{
  "mcpServers": {
    "tunnel-manager": {
      "command": "/absolute/path/tunnel-manager/.venv/bin/tm",
      "args": [
        "--config", "/absolute/path/tunnel-manager/config/demo.yaml",
        "mcp", "serve",
        "--monitor-state", "/absolute/path/tunnel-manager/monitor.json"
      ]
    }
  }
}
```

客户端负责启动和停止进程。手动运行 `mcp serve` 时，进程会等待标准输入中的 MCP 请求。标准输出留给协议消息，无需另开 HTTP 服务。

- `--config` 位于 `mcp` 之前。默认使用用户配置目录下的 `tunnel-manager/devices.yaml`。配置在启动时加载，修改拓扑后请重启监测器并重新连接 MCP。
- `--monitor-state` 位于 `serve` 之后，指向监测器的 `--state` 文件。省略时依次使用进程环境变量 `TM_MONITOR_FILE` 和 `~/.local/state/tunnel-manager/monitor.json`。每次查询都读取最新缓存。`tunnels check` 的 `state.json` 与监测快照用途不同。

### 3. 验证工具

重新连接客户端后，列出工具并依次调用。支持结构化结果的客户端可以读取 `structuredContent`，其余客户端可以解析文本中的同一份 JSON。

| 工具 | 示例参数 | 核对结果 |
| --- | --- | --- |
| `get_topology` | `{}` | `nodes` 包含 `demo-local`，`edges` 包含 `local-demo`，`services` 为服务登记列表。 |
| `get_tunnel_status` | `{"tunnel_id":"local-demo"}` | 检查 `stale` 和 `tunnels["local-demo"].status`。刚采集成功时分别为 `false` 和 `healthy`。传 `{}` 查询全部已登记通道。 |
| `get_monitor_snapshot` | `{}` | 查看 `monitor_updated_at`、`devices["demo-local"].metrics` 和最近最多 50 条 `events`。 |

**如何理解旧数据**。缓存过期时，`stale` 为 `true`，快照的 `status.overall` 为 `unknown`，通道仍展示最后一次观测值。缓存缺失或无法解析时，已启用且无样本的通道显示 `unknown`，已禁用的显示 `disabled`。先核对两端的文件路径，再检查监测器是否仍在写入。查询未登记的通道会返回工具错误，可从 `get_topology` 取正确的 ID。

**可见范围**。工具只读取所选注册表及其对应的监测数据，客户端可见设备和通道的 ID、名称、拓扑关系及资源指标。连接参数、登录用户、密钥路径、服务 endpoint 和原始探测输出均被省略。工具调用不会执行命令、主动探测或写入状态。

## 可选操作

- `tm execute DEVICE --command hostname` 根据设备的 `execute:readonly` 配置权限和命令白名单运行诊断。CLI 权限变更标志和审计用于减少误操作，调用者及其配置仍应受信。
- `tm fs remove DEVICE /absolute/path` 把文件移至目标设备的回收站。目录需要 `--recursive`。回收与恢复分别需要 `fs:trash` 和 `fs:restore`，`tm trash reconcile --device DEVICE` 使用 `fs:read` 核对索引与文件状态。
- `tm trash list` 列出索引，`tm trash restore ENTRY_ID` 按记录恢复文件，原路径已有内容时拒绝覆盖。`tm trash cleanup --dry-run` 预览到期项目。

在测试目录验证所用系统命令和文件系统的行为后再使用 SafeFS。当前永久删除和自动清理均未实现。
