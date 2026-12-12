"""最小 Executor：按 device_id 执行**受约束的只读命令**。

设计要点：
- 连接参数只有一个来源：config/devices.yaml 的 connection_profile
  （ssh-config 只是给人用的导出，执行层不读它，避免两套参数漂移）
- 权限在执行层强制：设备未授予 execute:readonly 就拒绝，连连接都不建
- 首轮只开放只读诊断命令白名单，不开放任意 shell
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from typing import Any

from .models import Device, ErrorCode, Operation, Tunnel
from .registry import Registry

# 精确匹配的命令
EXACT_ALLOW = {
    "hostname", "whoami", "id", "true", "uptime", "date", "nproc",
    "uname", "uname -a", "uname -s", "uname -r",
    "df", "df -h", "df -k",
    "free", "free -m", "free -h",
    "ps", "ps aux", "ps -ef",
    "ls", "pwd",
}
# 任何命令都不许出现这些字符（防注入、防管道拼命令）
FORBIDDEN_CHARS = re.compile(r"[;&|`$><\n\r]|\$\(")

# 即使将来有人往白名单里加，也永远不允许的结构化危险动作
DANGEROUS_VERBS = {
    "rm", "rmdir", "unlink", "truncate", "shred", "dd", "mkfs", "mv", "cp",
    "install", "chmod", "chown", "tee", "eval", "exec", "sh", "bash", "source",
    "python", "python3", "perl", "ruby", "node", "sed", "awk", "find", "xargs",
}

MAX_TOKENS = 8
MAX_LEN = 200
SAFE_NAME = re.compile(r"^[A-Za-z0-9@._:-]+$")
READABLE_FILES = {
    "/etc/hostname", "/etc/os-release", "/proc/cpuinfo", "/proc/loadavg",
    "/proc/meminfo", "/proc/stat", "/proc/uptime", "/proc/version",
}


class CommandRejected(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _check_path_arg(token: str, root: str) -> None:
    """路径类参数：必须落在允许的根下，且不含 .. 穿越。"""
    if ".." in token:
        raise CommandRejected("路径包含 .. 穿越")
    if not token.startswith(root):
        raise CommandRejected(f"路径不在允许范围 {root}")
    rest = token[len(root):]
    if not re.fullmatch(r"[A-Za-z0-9_./-]*", rest):
        raise CommandRejected(f"路径含非法字符: {token}")


def validate_command(command: str) -> None:
    """严格校验。不通过抛 CommandRejected，理由要能直接回给用户。"""
    cmd = command.strip()
    if not cmd:
        raise CommandRejected("命令为空")
    if len(cmd) > MAX_LEN:
        raise CommandRejected(f"命令过长（>{MAX_LEN}）")
    if FORBIDDEN_CHARS.search(cmd):
        raise CommandRejected("命令含 shell 元字符（; | & $ > < ` 或 $()）")

    tokens = cmd.split()
    if len(tokens) > MAX_TOKENS:
        raise CommandRejected(f"参数过多（>{MAX_TOKENS} 个）")

    head = tokens[0]
    if head in DANGEROUS_VERBS:
        raise CommandRejected(f"危险动作不在只读执行范围内：{head}（请使用 SafeFS 接口）")

    if cmd in EXACT_ALLOW:
        return
    if head == "cat":
        if len(tokens) != 2:
            raise CommandRejected("cat 只接受单个路径参数")
        if tokens[1] in READABLE_FILES:
            return
        raise CommandRejected(f"cat 不允许读取 {tokens[1]}")
    if head == "ls":
        if len(tokens) > 3:
            raise CommandRejected("ls 参数过多")
        for tok in tokens[1:]:
            if tok.startswith("-"):
                if not re.fullmatch(r"-[a-zA-Z]+", tok):
                    raise CommandRejected(f"非法 ls 选项: {tok}")
                continue
            _check_path_arg(tok, "/")
        return
    if head == "systemctl":
        if len(tokens) != 3 or tokens[1] not in ("is-active", "status"):
            raise CommandRejected("只允许 systemctl is-active|status <unit>")
        if not SAFE_NAME.fullmatch(tokens[2]):
            raise CommandRejected(f"非法的 unit 名: {tokens[2]}")
        return
    if cmd in ("docker ps", "docker ps -a", "docker ps --all"):
        return
    if cmd in ("ip addr", "ip a", "ss -lnt", "ss -lntu"):
        return

    raise CommandRejected(f"命令不在只读白名单内: {command!r}")


def is_allowed_command(command: str) -> bool:
    try:
        validate_command(command)
        return True
    except CommandRejected:
        return False


class ExecError(Exception):
    def __init__(self, error: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.error = error
        self.message = message
        self.extra = extra


def pick_tunnel(registry: Registry, device_id: str) -> Tunnel:
    candidates = [
        t for t in registry.tunnels.values()
        if t.target == device_id and t.enabled and t.type in ("ssh", "reverse-ssh", "local")
    ]
    if not candidates:
        raise ExecError("no_tunnel", f"设备 {device_id} 没有可用的 shell 通道")
    # 优先本机，其次正向，最后反向（反向也能执行，只是不可控）
    order = {"local": 0, "ssh": 1, "reverse-ssh": 2}
    candidates.sort(key=lambda t: order.get(t.type, 9))
    return candidates[0]


def _run_ssh(tunnel: Tunnel, command: str, timeout: float) -> dict[str, Any]:
    p = tunnel.connection_profile
    host = p.get("host", "127.0.0.1")
    port = int(p.get("port", 22))
    user = p.get("user", "")
    key = p.get("key", "")
    if key:
        key = os.path.expanduser(key)

    args = ["ssh", "-p", str(port), "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"ConnectTimeout={int(timeout)}"]
    if key:
        args += ["-i", key]
    args += [f"{user}@{host}" if user else host, command]

    started = time.monotonic()
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout + 5)
    except subprocess.TimeoutExpired as exc:
        return {"success": False, "error": "timeout", "exit_code": None,
                "stdout": (exc.stdout or "") if isinstance(exc.stdout, str) else "",
                "stderr": "命令执行超时", "duration_ms": int((time.monotonic() - started) * 1000)}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": "unknown", "exit_code": None,
                "stdout": "", "stderr": str(exc),
                "duration_ms": int((time.monotonic() - started) * 1000)}

    duration = int((time.monotonic() - started) * 1000)
    if proc.returncode == 255:
        err = (proc.stderr or "").lower()
        if "permission denied" in err or "publickey" in err:
            error = ErrorCode.AUTHENTICATION_FAILED.value
        elif "host key verification failed" in err:
            error = ErrorCode.HOST_KEY_MISMATCH.value
        else:
            error = "unknown"
        return {"success": False, "error": error, "exit_code": proc.returncode,
                "stdout": proc.stdout, "stderr": proc.stderr.strip()[:2000],
                "duration_ms": duration}

    return {
        "success": proc.returncode == 0,
        "error": None if proc.returncode == 0 else ErrorCode.EXECUTION_FAILED.value,
        "exit_code": proc.returncode,
        "stdout": proc.stdout[:20000],
        "stderr": proc.stderr[:4000],
        "duration_ms": duration,
    }


def _run_local(command: str, timeout: float) -> dict[str, Any]:
    started = time.monotonic()
    try:
        proc = subprocess.run(command, shell=True, capture_output=True,
                              text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "timeout", "exit_code": None, "stdout": "",
                "stderr": "命令执行超时", "duration_ms": int((time.monotonic() - started) * 1000)}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": "unknown", "exit_code": None, "stdout": "",
                "stderr": str(exc), "duration_ms": int((time.monotonic() - started) * 1000)}
    return {
        "success": proc.returncode == 0,
        "error": None if proc.returncode == 0 else ErrorCode.EXECUTION_FAILED.value,
        "exit_code": proc.returncode,
        "stdout": proc.stdout[:20000], "stderr": proc.stderr[:4000],
        "duration_ms": int((time.monotonic() - started) * 1000),
    }


def run_script(registry: Registry, device_id: str, script: str,
               timeout: float = 15.0) -> dict[str, Any]:
    """执行结构化脚本（SafeFS 专用）。

    只接受由模板拼接、参数已 shlex 引用的脚本文本；不接受用户原始输入。
    与 execute() 的区别：不受只读白名单限制，但也因此**不对外暴露**。
    """
    device = registry.devices.get(device_id)
    if device is None:
        raise ExecError("device_not_found", f"设备不存在：{device_id}")
    tunnel = pick_tunnel(registry, device_id)
    if tunnel.type == "local":
        return _run_local(script, timeout)
    return _run_ssh(tunnel, script, max(timeout, 10))


def execute(registry: Registry, device_id: str, command: str,
            timeout_seconds: float = 15.0) -> dict[str, Any]:
    """执行入口。永远返回结构化结果，不抛业务异常。"""
    base = {"device_id": device_id, "tunnel_id": None, "success": False,
            "exit_code": None, "stdout": "", "stderr": "", "duration_ms": 0,
            "error": None, "command": command}

    device: Device | None = registry.device(device_id)
    if device is None:
        return {**base, "error": "device_not_found",
                "stderr": f"未登记设备: {device_id}"}

    if not device.enabled:
        return {**base, "error": "device_disabled", "stderr": "设备已禁用"}

    if not device.allows(Operation.EXECUTE_READONLY):
        return {**base, "error": "permission_denied",
                "stderr": f"设备 {device_id} 未授权 execute:readonly"
                          f"（当前: {device.allowed_operations}）"}

    try:
        validate_command(command)
    except CommandRejected as exc:
        return {**base, "error": "command_not_allowed", "stderr": exc.reason}

    try:
        tunnel = pick_tunnel(registry, device_id)
    except ExecError as exc:
        return {**base, "error": exc.error, "stderr": exc.message}

    if not tunnel.controllable and tunnel.type == "reverse-ssh":
        # 反向隧道照样能执行，只是生命周期不可控——记录但不阻断
        base["recovery_owner"] = tunnel.recovery_owner

    if tunnel.type == "local":
        out = _run_local(command, timeout_seconds)
    else:
        out = _run_ssh(tunnel, command, timeout_seconds)

    return {**base, **out, "tunnel_id": tunnel.tunnel_id,
            "recovery_owner": tunnel.recovery_owner,
            "controllable": tunnel.controllable}
