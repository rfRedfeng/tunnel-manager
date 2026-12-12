"""配置加载与注册表。

只做三件事：读 YAML、校验引用、按 id 索引。
不做任何连接，不产生副作用。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from .models import Device, SAFE_CHECK_COMMANDS, Service, Tunnel, KNOWN_OPERATIONS

_CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
DEFAULT_CONFIG = _CONFIG_HOME / "tunnel-manager" / "devices.yaml"


class ConfigError(Exception):
    pass


def _assert_no_cycles(tunnels: dict[str, Tunnel]) -> None:
    """检测依赖图不允许成环。"""
    graph = {
        t.tunnel_id: list(((t.connection_profile or {}).get("probe_dependencies") or {}).values())
        for t in tunnels.values()
    }
    WHITE, GREY, BLACK = 0, 1, 2
    color = {k: WHITE for k in graph}

    def visit(node: str, stack: list[str]) -> None:
        color[node] = GREY
        for nxt in graph.get(node, []):
            if color.get(nxt) == GREY:
                raise ConfigError("检测依赖存在循环: " + " → ".join(stack + [nxt]))
            if color.get(nxt) == WHITE:
                visit(nxt, stack + [nxt])
        color[node] = BLACK

    for n in graph:
        if color[n] == WHITE:
            visit(n, [n])


class Registry:
    def __init__(self, devices: dict[str, Device], tunnels: dict[str, Tunnel],
                 services: dict[str, Service]) -> None:
        self.devices = devices
        self.tunnels = tunnels
        self.services = services

    # ---------- 查询 ----------
    def device(self, device_id: str) -> Device | None:
        return self.devices.get(device_id)

    def tunnel(self, tunnel_id: str) -> Tunnel | None:
        return self.tunnels.get(tunnel_id)

    def tunnels_for_device(self, device_id: str) -> list[Tunnel]:
        return [t for t in self.tunnels.values() if t.target == device_id]

    # ---------- 加载 ----------
    @classmethod
    def load(cls, path: Path | str = DEFAULT_CONFIG) -> "Registry":
        p = Path(path)
        if not p.exists():
            raise ConfigError(f"配置文件不存在: {p}")
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}

        devices: dict[str, Device] = {}
        for item in raw.get("devices", []):
            d = Device(
                device_id=item["device_id"],
                name=item.get("name", item["device_id"]),
                platform=item.get("platform", "unknown"),
                environment=item.get("environment", ""),
                description=item.get("description", ""),
                capabilities=list(item.get("capabilities", [])),
                login_user=item.get("login_user", ""),
                allowed_operations=list(item.get("allowed_operations", ["health_check"])),
                enabled=bool(item.get("enabled", True)),
            )
            if d.device_id in devices:
                raise ConfigError(f"device_id 重复: {d.device_id}")
            unknown_ops = [o for o in d.allowed_operations if o not in KNOWN_OPERATIONS]
            if unknown_ops:
                raise ConfigError(
                    f"设备 {d.device_id} 含未知操作: {unknown_ops}（可用: {sorted(KNOWN_OPERATIONS)}）")
            devices[d.device_id] = d

        tunnels: dict[str, Tunnel] = {}
        for item in raw.get("tunnels", []):
            t = Tunnel(
                tunnel_id=item["tunnel_id"],
                name=item.get("name", item["tunnel_id"]),
                type=item.get("type", "unknown"),
                source=item.get("source", ""),
                target=item.get("target", ""),
                initiator=item.get("initiator", ""),
                recovery_owner=item.get("recovery_owner", ""),
                controllable=bool(item.get("controllable", False)),
                enabled=bool(item.get("enabled", True)),
                connection_profile=dict(item.get("connection_profile", {}) or {}),
                services=list(item.get("services", [])),
            )
            if t.tunnel_id in tunnels:
                raise ConfigError(f"tunnel_id 重复: {t.tunnel_id}")
            cmd = (t.connection_profile or {}).get("command")
            if cmd and cmd not in SAFE_CHECK_COMMANDS:
                raise ConfigError(
                    f"通道 {t.tunnel_id} 的检测命令 {cmd!r} 不在白名单内"
                    f"（可用: {sorted(SAFE_CHECK_COMMANDS)}）")
            # 反向隧道：发起方必须是设备端，且管理器不可控——防止把两个概念混写
            if t.type == "reverse-ssh":
                if t.initiator != "target":
                    raise ConfigError(
                        f"通道 {t.tunnel_id} 是反向隧道，initiator 必须是 target（当前 {t.initiator}）")
                if t.recovery_owner != "target":
                    raise ConfigError(
                        f"通道 {t.tunnel_id} 是反向隧道，recovery_owner 必须是 target（当前 {t.recovery_owner}）")
                if t.controllable:
                    raise ConfigError(
                        f"通道 {t.tunnel_id} 是反向隧道，controllable 必须为 false")
            for ref_field in ("source", "target"):
                ref = getattr(t, ref_field)
                if ref and ref not in devices and ref != "public":
                    raise ConfigError(
                        f"通道 {t.tunnel_id} 的 {ref_field} 引用了未登记设备: {ref}")
            tunnels[t.tunnel_id] = t

        # 检测依赖：只允许指向已登记通道，且禁止自依赖/成环
        for t in tunnels.values():
            deps = (t.connection_profile or {}).get("probe_dependencies") or {}
            if not isinstance(deps, dict):
                raise ConfigError(f"通道 {t.tunnel_id} 的 probe_dependencies 必须是映射")
            for probe_name, dep_id in deps.items():
                if dep_id not in tunnels:
                    raise ConfigError(
                        f"通道 {t.tunnel_id} 的检测项 {probe_name} 依赖了未登记通道: {dep_id}")
                if dep_id == t.tunnel_id:
                    raise ConfigError(f"通道 {t.tunnel_id} 的检测项 {probe_name} 依赖自身")
        _assert_no_cycles(tunnels)

        services: dict[str, Service] = {}
        for item in raw.get("services", []):
            s = Service(
                service_id=item["service_id"],
                device_id=item.get("device_id", ""),
                tunnel_id=item.get("tunnel_id", ""),
                kind=item.get("kind", "unknown"),
                endpoint=item.get("endpoint", ""),
                enabled=bool(item.get("enabled", True)),
            )
            if s.tunnel_id and s.tunnel_id not in tunnels:
                raise ConfigError(f"服务 {s.service_id} 引用了未登记通道: {s.tunnel_id}")
            services[s.service_id] = s

        return cls(devices, tunnels, services)

    # ---------- 导出 ----------
    def topology(self) -> dict[str, Any]:
        nodes = [
            {"id": d.device_id, "name": d.name, "platform": d.platform,
             "environment": d.environment, "enabled": d.enabled}
            for d in self.devices.values()
        ]
        edges = [
            {"id": t.tunnel_id, "name": t.name, "type": t.type,
             "source": t.source, "target": t.target,
             "initiator": t.initiator, "recovery_owner": t.recovery_owner,
             "controllable": t.controllable, "enabled": t.enabled}
            for t in self.tunnels.values()
        ]
        services = [
            {"id": s.service_id, "device_id": s.device_id, "tunnel_id": s.tunnel_id,
             "kind": s.kind, "endpoint": s.endpoint, "enabled": s.enabled}
            for s in self.services.values()
        ]
        return {"nodes": nodes, "edges": edges, "services": services}
