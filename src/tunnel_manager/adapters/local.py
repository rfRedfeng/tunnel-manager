"""本地适配器：主控节点自身，直接跑命令验证。

Local 不套用 SSH 三层检测——它没有网络与认证环节，只有「能不能执行」。
"""
from __future__ import annotations

import subprocess
from time import monotonic

from ..models import CheckResult, Device, ErrorCode, Operation, Probe, Status, Tunnel
from .base import Adapter


class LocalAdapter(Adapter):
    name = "local"

    def check(self, tunnel: Tunnel, device: Device | None,
              dep_status: dict[str, Status] | None = None) -> CheckResult:
        started = monotonic()
        p = tunnel.connection_profile
        cmd = p.get("command", "hostname")
        timeout = float(p.get("timeout_seconds", 5))

        # 执行层强制校验：没授权就一个命令都不跑
        if device is not None and not device.allows(Operation.HEALTH_CHECK):
            return self._result(tunnel, Status.UNAVAILABLE,
                                error=ErrorCode.OPERATION_NOT_ALLOWED,
                                message=f"设备 {device.device_id} 未授权 health_check",
                                probes=[Probe("permission", False,
                                              {"allowed": device.allowed_operations})],
                                started=started)

        try:
            proc = subprocess.run(cmd, shell=True, capture_output=True,
                                  text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return self._result(tunnel, Status.UNAVAILABLE,
                                error=ErrorCode.CONNECTION_TIMEOUT,
                                message=f"本地命令超时: {cmd}",
                                probes=[Probe("exec", False, {"command": cmd})],
                                started=started)
        except Exception as exc:  # noqa: BLE001
            return self._result(tunnel, Status.UNAVAILABLE, error=ErrorCode.UNKNOWN,
                                message=f"本地命令异常: {exc}",
                                probes=[Probe("exec", False, {"error": str(exc)})],
                                started=started)

        ok = proc.returncode == 0
        probe = Probe("exec", ok, {
            "command": cmd,
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip()[:200],
            "stderr": proc.stderr.strip()[:200],
        })
        if ok:
            return self._result(tunnel, Status.HEALTHY, message="本地执行正常",
                                probes=[probe], started=started)
        return self._result(tunnel, Status.DEGRADED, error=ErrorCode.EXECUTION_FAILED,
                            message=f"命令返回 {proc.returncode}",
                            probes=[probe], started=started)
