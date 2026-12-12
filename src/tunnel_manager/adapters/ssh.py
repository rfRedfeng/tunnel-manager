"""SSH 适配器：三层证据 —— TCP 可达 / 认证通过 / 命令真的能执行。

三层是**逻辑证据**，不要求开三次会话：TCP 探测独立做，认证与执行由同一次
ssh 调用的退出码与 stderr 推断。无法可靠区分时返回 unknown，不猜。
"""
from __future__ import annotations

import os
import socket
import subprocess
from time import monotonic

from ..models import CheckResult, Device, ErrorCode, Operation, Probe, Status, Tunnel
from .base import Adapter

AUTH_HINTS = ("permission denied", "publickey", "authentication failed")
HOSTKEY_HINTS = ("host key verification failed", "remote host identification has changed")


class SshAdapter(Adapter):
    name = "ssh"

    def check(self, tunnel: Tunnel, device: Device | None,
              dep_status: dict[str, Status] | None = None) -> CheckResult:
        started = monotonic()
        p = tunnel.connection_profile
        host = p.get("host", "127.0.0.1")
        port = int(p.get("port", 22))
        user = p.get("user", "")
        key = p.get("key", "")
        if key:
            key = os.path.expanduser(key)
        timeout = float(p.get("timeout_seconds", 8))
        command = p.get("command", "hostname")

        # 执行层强制校验
        if device is not None and not device.allows(Operation.HEALTH_CHECK):
            return self._result(tunnel, Status.UNAVAILABLE,
                                error=ErrorCode.OPERATION_NOT_ALLOWED,
                                message=f"设备 {device.device_id} 未授权 health_check",
                                probes=[Probe("permission", False,
                                              {"allowed": device.allowed_operations})],
                                started=started)

        # ── 证据 1：TCP ──
        try:
            with socket.create_connection((host, port), timeout=timeout):
                pass
        except socket.timeout:
            return self._result(tunnel, Status.UNAVAILABLE,
                                error=ErrorCode.CONNECTION_TIMEOUT,
                                message=f"{host}:{port} 连接超时（设备离线或反向隧道未建立）",
                                probes=[Probe("tcp", False, {"target": f"{host}:{port}"},
                                              ErrorCode.CONNECTION_TIMEOUT)],
                                started=started)
        except ConnectionRefusedError:
            return self._result(tunnel, Status.UNAVAILABLE,
                                error=ErrorCode.CONNECTION_REFUSED,
                                message=f"{host}:{port} 拒绝连接（端口无监听者）",
                                probes=[Probe("tcp", False, {"target": f"{host}:{port}"},
                                              ErrorCode.CONNECTION_REFUSED)],
                                started=started)
        except OSError as exc:
            return self._result(tunnel, Status.UNAVAILABLE, error=ErrorCode.UNKNOWN,
                                message=f"{host}:{port} 连接失败: {exc}",
                                probes=[Probe("tcp", False, {"error": str(exc)})],
                                started=started)
        tcp_probe = Probe("tcp", True, {"target": f"{host}:{port}"})

        # ── 证据 2+3：认证与执行（一次调用）──
        cmd = ["ssh", "-p", str(port), "-o", "BatchMode=yes",
               "-o", "StrictHostKeyChecking=yes",
               "-o", f"ConnectTimeout={int(timeout)}"]
        if key:
            cmd += ["-i", key]
        cmd += [f"{user}@{host}" if user else host, command]

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 5)
        except subprocess.TimeoutExpired:
            return self._result(tunnel, Status.DEGRADED,
                                error=ErrorCode.CONNECTION_TIMEOUT,
                                message="TCP 通但命令执行超时",
                                probes=[tcp_probe, Probe("exec", False, {"command": command},
                                                         ErrorCode.CONNECTION_TIMEOUT)],
                                started=started)
        except Exception as exc:  # noqa: BLE001
            return self._result(tunnel, Status.UNKNOWN, error=ErrorCode.UNKNOWN,
                                message=f"ssh 调用异常: {exc}",
                                probes=[tcp_probe, Probe("exec", None, {"error": str(exc)})],
                                started=started)

        err = (proc.stderr or "").lower()
        if proc.returncode == 255:
            if any(h in err for h in HOSTKEY_HINTS):
                return self._result(tunnel, Status.UNAVAILABLE,
                                    error=ErrorCode.HOST_KEY_MISMATCH,
                                    message="主机指纹不匹配，需人工确认（不自动绕过）",
                                    probes=[tcp_probe, Probe("host_key", False,
                                                             {"stderr": proc.stderr.strip()[:200]},
                                                             ErrorCode.HOST_KEY_MISMATCH)],
                                    started=started)
            if any(h in err for h in AUTH_HINTS):
                return self._result(tunnel, Status.UNAVAILABLE,
                                    error=ErrorCode.AUTHENTICATION_FAILED,
                                    message="TCP 通但认证失败（密钥或用户名不对）",
                                    probes=[tcp_probe, Probe("auth", False,
                                                             {"stderr": proc.stderr.strip()[:200]},
                                                             ErrorCode.AUTHENTICATION_FAILED)],
                                    started=started)
            # 监听端口在、但转发不出去（反向隧道设备端不在线时的典型表现）
            if "timed out" in err or "connection timed out" in err:
                return self._result(tunnel, Status.UNAVAILABLE,
                                    error=ErrorCode.CONNECTION_TIMEOUT,
                                    message="监听端口存在，但转发超时（设备端可能不可达）",
                                    probes=[tcp_probe,
                                            Probe("exec", False,
                                                  {"stderr": proc.stderr.strip()[:200],
                                                   "note": "tcp 只证明云端有监听，不证明隧道通"},
                                                  ErrorCode.CONNECTION_TIMEOUT)],
                                    started=started)
            # 255 但无法识别原因 → 不猜
            return self._result(tunnel, Status.UNKNOWN, error=ErrorCode.UNKNOWN,
                                message="ssh 退出码 255，无法判定是认证还是执行问题",
                                probes=[tcp_probe, Probe("exec", None,
                                                         {"stderr": proc.stderr.strip()[:200]})],
                                started=started)

        if proc.returncode != 0:
            return self._result(tunnel, Status.DEGRADED, error=ErrorCode.EXECUTION_FAILED,
                                message=f"认证通过但命令返回 {proc.returncode}",
                                probes=[tcp_probe, Probe("auth", True),
                                        Probe("exec", False,
                                              {"command": command,
                                               "returncode": proc.returncode,
                                               "stderr": proc.stderr.strip()[:200]},
                                              ErrorCode.EXECUTION_FAILED)],
                                started=started)

        return self._result(tunnel, Status.HEALTHY,
                            message=f"三层证据齐全（输出: {proc.stdout.strip()[:40]}）",
                            probes=[tcp_probe, Probe("auth", True),
                                    Probe("exec", True,
                                          {"command": command, "returncode": 0,
                                           "stdout": proc.stdout.strip()[:200]})],
                            started=started)
