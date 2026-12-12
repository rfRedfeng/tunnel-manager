"""健康检测编排。

职责：
1. 按检测依赖（probe_dependencies）先解析依赖通道的状态，再检测本通道
2. 单条通道失败绝不影响其他通道
3. 依赖不可用只让对应证据变成 unknown，不阻断其余证据
"""
from __future__ import annotations

from .adapters.base import Adapter
from .adapters.cloudflare import CloudflareAdapter
from .adapters.local import LocalAdapter
from .adapters.ssh import SshAdapter
from .models import CheckResult, ErrorCode, Status, Tunnel
from .registry import Registry

ADAPTERS: dict[str, Adapter] = {
    "local": LocalAdapter(),
    "ssh": SshAdapter(),
    "reverse-ssh": SshAdapter(),   # 反向与正向检测方式相同，差异在语义字段
    "cloudflare": CloudflareAdapter(),
}


def _probe_deps(tunnel: Tunnel) -> list[str]:
    deps = (tunnel.connection_profile or {}).get("probe_dependencies") or {}
    return [v for v in deps.values() if v]


def check_tunnel(registry: Registry, tunnel: Tunnel,
                 cache: dict[str, CheckResult] | None = None) -> CheckResult:
    if not tunnel.enabled:
        return CheckResult(tunnel_id=tunnel.tunnel_id, status=Status.DISABLED,
                           message="配置中已禁用")
    adapter = ADAPTERS.get(tunnel.type)
    if adapter is None:
        return CheckResult(tunnel_id=tunnel.tunnel_id, status=Status.UNKNOWN,
                           error=ErrorCode.UNSUPPORTED,
                           message=f"不支持的通道类型: {tunnel.type}")

    cache = cache if cache is not None else {}

    # 先解析检测依赖（递归，带缓存；registry 已保证无环）
    dep_status: dict[str, Status] = {}
    for dep_id in _probe_deps(tunnel):
        dep_tunnel = registry.tunnel(dep_id)
        if dep_tunnel is None:
            dep_status[dep_id] = Status.UNKNOWN
            continue
        if dep_id not in cache:
            cache[dep_id] = check_tunnel(registry, dep_tunnel, cache)
        dep_status[dep_id] = cache[dep_id].status

    device = registry.device(tunnel.target) if tunnel.target else None
    try:
        return adapter.check(tunnel, device, dep_status)
    except Exception as exc:  # noqa: BLE001 —— 适配器内部也兜了，这里是最后一道
        return CheckResult(tunnel_id=tunnel.tunnel_id, status=Status.UNKNOWN,
                           error=ErrorCode.UNKNOWN,
                           message=f"检测过程异常: {exc}")


def check_all(registry: Registry, only: list[str] | None = None) -> list[CheckResult]:
    cache: dict[str, CheckResult] = {}
    targets = list(registry.tunnels.values())
    if only:
        wanted = set(only)
        targets = [t for t in targets if t.tunnel_id in wanted]
    return [check_tunnel(registry, t, cache) for t in targets]


def summarize(results: list[CheckResult]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in results:
        out[r.status.value] = out.get(r.status.value, 0) + 1
    return out
