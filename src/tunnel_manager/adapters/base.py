"""适配器基类：把「一种通信方式」的检测逻辑收敛到一个 check()。

约定：
- 适配器内部绝不抛异常，失败要变成 CheckResult
- 一条通道可以产出多项 Probe（检测证据），由 health 统一汇总
- dep_status 传入「检测依赖」的当前状态；依赖不健康时只能记 unknown，不能判目标坏了
"""
from __future__ import annotations

from datetime import datetime
from time import monotonic

from ..models import CheckResult, Device, ErrorCode, Probe, Status, Tunnel


def now_iso() -> str:
    """带时区的本地时间（运行环境为 Asia/Shanghai）。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Adapter:
    name = "base"

    def check(self, tunnel: Tunnel, device: Device | None,
              dep_status: dict[str, Status] | None = None) -> CheckResult:  # pragma: no cover
        raise NotImplementedError

    def _result(self, tunnel: Tunnel, status: Status, *, error: ErrorCode | None = None,
                message: str = "", probes: list[Probe] | None = None,
                started: float | None = None) -> CheckResult:
        duration = int((monotonic() - started) * 1000) if started else 0
        return CheckResult(
            tunnel_id=tunnel.tunnel_id,
            status=status,
            error=error,
            message=message,
            probes=probes or [],
            duration_ms=duration,
            checked_at=now_iso(),
        )
