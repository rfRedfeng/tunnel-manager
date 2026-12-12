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

## 可选操作

- `tm execute DEVICE --command hostname` 根据设备的 `execute:readonly` 配置权限和命令白名单运行诊断。CLI 权限变更标志和审计用于减少误操作，调用者及其配置仍应受信。
- `tm fs remove DEVICE /absolute/path` 把文件移至目标设备的回收站。目录需要 `--recursive`。回收与恢复分别需要 `fs:trash` 和 `fs:restore`，`tm trash reconcile --device DEVICE` 使用 `fs:read` 核对索引与文件状态。
- `tm trash list` 列出索引，`tm trash restore ENTRY_ID` 按记录恢复文件，原路径已有内容时拒绝覆盖。`tm trash cleanup --dry-run` 预览到期项目。

在测试目录验证所用系统命令和文件系统的行为后再使用 SafeFS。当前永久删除和自动清理均未实现。
