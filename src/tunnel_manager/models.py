"""核心对象模型：Device / Tunnel / Service / Probe / CheckResult。

设计约束（来自项目定义与 2026-12-07 决策）：
- 必须区分物理设备与执行环境（Windows 与 WSL2 是两个 Device）
- 必须区分连接建立方向（initiator）与访问方向（source → target）
- 必须区分「谁负责恢复」（recovery_owner）与「我能不能控制」（controllable）
- 权限 = 登录身份（login_user）+ 允许的操作集合（allowed_operations），不是单一等级枚举
- 一条通道可有多项检测证据（Probe），各自独立成败；依赖失败只能记为「看不见」
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Status(str, Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"
    DISABLED = "disabled"


class ErrorCode(str, Enum):
    CONNECTION_TIMEOUT = "connection_timeout"
    CONNECTION_REFUSED = "connection_refused"
    AUTHENTICATION_FAILED = "authentication_failed"
    HOST_KEY_MISMATCH = "host_key_mismatch"
    EXECUTION_FAILED = "execution_failed"
    SERVICE_UNAVAILABLE = "service_unavailable"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"
    # 检测依赖不可用：不是目标坏了，是我们看不见
    DEPENDENCY_UNAVAILABLE = "dependency_unavailable"
    # 操作未被授权（执行层拦截）
    OPERATION_NOT_ALLOWED = "operation_not_allowed"


class Operation(str, Enum):
    """Phase 1 只允许健康检测；本轮新增只读执行；指标采集随后。"""
    HEALTH_CHECK = "health_check"
    METRICS_COLLECT = "metrics_collect"
    EXECUTE_READONLY = "execute:readonly"
    # SafeFS：文件级权限，独立于"执行命令"的权限
    FS_READ = "fs:read"          # 查看文件/目录信息、历史
    FS_WRITE = "fs:write"        # 修改/覆盖/移动（阶段二）
    FS_TRASH = "fs:trash"        # 回收（删除进回收站）
    FS_RESTORE = "fs:restore"    # 从回收站恢复
    FS_PURGE = "fs:purge"        # 永久删除（需人工授权，本版未实现）


# 允许出现在配置里的操作（拼错直接拒绝，不静默失效）
KNOWN_OPERATIONS = {op.value for op in Operation}

# 健康检测只允许这几条只读命令，防止把配置当任意 shell 用
SAFE_CHECK_COMMANDS = {"hostname", "whoami", "true", "uname -s"}


@dataclass
class Device:
    device_id: str
    name: str
    platform: str                 # linux / windows / android
    environment: str = ""         # wsl2 / native / termux
    description: str = ""
    capabilities: list[str] = field(default_factory=list)
    login_user: str = ""          # 实际执行身份（仅登记，不等于授权范围）
    allowed_operations: list[str] = field(default_factory=lambda: [Operation.HEALTH_CHECK.value])
    enabled: bool = True

    def allows(self, op: "Operation | str") -> bool:
        value = op.value if isinstance(op, Operation) else str(op)
        return value in self.allowed_operations


@dataclass
class Tunnel:
    tunnel_id: str
    name: str
    type: str                     # local / ssh / reverse-ssh / cloudflare
    source: str                   # 访问起点（谁发起访问）
    target: str                   # 访问终点（设备 id）
    initiator: str                # 谁建立连接：local / target / source
    recovery_owner: str           # 谁能恢复：local / target / source / remote_device
    controllable: bool = False    # 管理器能否直接控制生命周期
    enabled: bool = True
    connection_profile: dict[str, Any] = field(default_factory=dict)
    services: list[str] = field(default_factory=list)


@dataclass
class Service:
    service_id: str
    device_id: str
    tunnel_id: str
    kind: str                     # shell / http / sftp / powershell / db
    endpoint: str = ""
    enabled: bool = True


@dataclass
class Probe:
    """一项检测证据。一条通道可以有多项，各自独立成功或失败。

    ok=None 表示「无法确定」——例如检测依赖不可用时，我们不知道目标好坏。
    """
    name: str
    ok: bool | None
    detail: dict[str, Any] = field(default_factory=dict)
    error: ErrorCode | None = None
    note: str = ""


@dataclass
class CheckResult:
    tunnel_id: str
    status: Status
    error: ErrorCode | None = None
    message: str = ""
    probes: list[Probe] = field(default_factory=list)
    duration_ms: int = 0
    checked_at: str = ""
    # 以下三项由状态存储合并，不在适配器内产生
    last_success_at: str | None = None
    status_changed_at: str | None = None
    consecutive_failures: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "tunnel_id": self.tunnel_id,
            "status": self.status.value,
            "error": self.error.value if self.error else None,
            "message": self.message,
            "probes": [
                {
                    "name": p.name,
                    "ok": p.ok,
                    "error": p.error.value if p.error else None,
                    "note": p.note,
                    "detail": p.detail,
                }
                for p in self.probes
            ],
            "duration_ms": self.duration_ms,
            "checked_at": self.checked_at,
            "last_success_at": self.last_success_at,
            "status_changed_at": self.status_changed_at,
            "consecutive_failures": self.consecutive_failures,
        }
