"""SSH 运行配置生成。

只写独立文件（默认 ~/.ssh/tunnel-manager.conf），**绝不修改 ~/.ssh/config**；
需要在主配置里 Include 时，由人确认后手动加一行。
"""
from __future__ import annotations

from pathlib import Path

from .models import Tunnel
from .registry import Registry

DEFAULT_OUT = Path.home() / ".ssh" / "tunnel-manager.conf"

HEADER = """# 由 Tunnel Manager 生成。修改设备配置后重新生成。
# 用法：在 ~/.ssh/config 顶部加一行
#   Include ~/.ssh/tunnel-manager.conf
"""


def alias_for(tunnel: Tunnel) -> str:
    return "tm-" + tunnel.tunnel_id.replace("_", "-")


def render(registry: Registry) -> str:
    lines = [HEADER]
    for t in registry.tunnels.values():
        if t.type not in ("ssh", "reverse-ssh") or not t.enabled:
            continue
        p = t.connection_profile or {}
        host = p.get("host")
        if not host:
            continue
        lines.append(f"Host {alias_for(t)}")
        lines.append(f"    # {t.name}（{t.type}，恢复方: {t.recovery_owner}）")
        lines.append(f"    HostName {host}")
        if p.get("port"):
            lines.append(f"    Port {p['port']}")
        if p.get("user"):
            lines.append(f"    User {p['user']}")
        if p.get("key"):
            lines.append(f"    IdentityFile {p['key']}")
        lines.append("    StrictHostKeyChecking yes")
        lines.append("    ServerAliveInterval 30")
        lines.append("    ServerAliveCountMax 3")
        lines.append("")
    return "\n".join(lines)


def write(registry: Registry, path: Path | str | None = None) -> dict:
    target = Path(path).expanduser() if path is not None else DEFAULT_OUT
    target.parent.mkdir(parents=True, exist_ok=True)
    text = render(registry)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(target)
    return {
        "written": str(target),
        "hosts": text.count("Host tm-"),
        "include_hint": f"Include {target}",
        "note": "未修改 ~/.ssh/config，需要时手动加 Include 行",
    }
