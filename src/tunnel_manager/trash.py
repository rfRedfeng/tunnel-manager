"""多设备回收站（SafeFS Trash）。

设计：
- 文件实体留在目标设备，管理器只保存记录（每设备一个索引文件）
- 所有远程动作都是一组**固定模板**，参数经过 shlex 引用，不接受自由 shell
- 跨文件系统直接拒绝，绝不"复制后删除"
- 回收记录写在管理器侧，设备离线也不丢；恢复需要设备在线
"""
from __future__ import annotations

import fcntl
import json
import os
import base64
import re
import shlex
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .models import Operation
from .registry import Registry

DEFAULT_RETENTION_DAYS = 30
DEFAULT_MAX_SIZE_GB = 5

PROTECTED_ABS = (
    "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/proc",
    "/sys", "/dev", "/var/lib", "/var/log", "/opt", "/srv",
)
PROTECTED_HOME_REL = (".ssh", ".gnupg", ".hermes", ".config/systemd",
                      ".local/share/tunnel-manager/trash")

REMOTE_TRASH_REL = ".local/share/tunnel-manager/trash"


class TrashError(Exception):
    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": self.message, **self.extra}


@dataclass
class TrashEntry:
    id: str
    device_id: str
    original_path: str
    trash_path: str
    kind: str
    size_bytes: int
    removed_at: str
    expires_at: str
    status: str = "in_trash"          # in_trash | restored | purged
    restored_at: str | None = None
    purged_at: str | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def human_size(num: int) -> str:
    v = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(v) < 1024.0:
            return f"{v:.0f}{unit}" if unit == "B" else f"{v:.1f}{unit}"
        v /= 1024.0
    return f"{v:.1f}PB"


class TrashConfig:
    def __init__(self, retention_days: int = DEFAULT_RETENTION_DAYS,
                 max_size_gb: float = DEFAULT_MAX_SIZE_GB,
                 auto_purge_expired: bool = False,
                 require_purge_confirmation: bool = True,
                 fallback_to_delete: bool = False) -> None:
        self.retention_days = retention_days
        self.max_size_gb = max_size_gb
        self.auto_purge_expired = auto_purge_expired      # 默认关闭，且本版无实现
        self.require_purge_confirmation = require_purge_confirmation
        self.fallback_to_delete = fallback_to_delete      # 永远 False，写死拒绝

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "TrashConfig":
        raw = raw or {}
        return cls(
            retention_days=int(raw.get("retention_days", DEFAULT_RETENTION_DAYS)),
            max_size_gb=float(raw.get("max_size_gb", DEFAULT_MAX_SIZE_GB)),
            auto_purge_expired=bool(raw.get("auto_purge_expired", False)),
            require_purge_confirmation=bool(raw.get("require_purge_confirmation", True)),
            fallback_to_delete=False,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "retention_days": self.retention_days,
            "max_size_gb": self.max_size_gb,
            "auto_purge_expired": self.auto_purge_expired,
            "auto_purge_implemented": False,
            "require_purge_confirmation": self.require_purge_confirmation,
            "fallback_to_delete": self.fallback_to_delete,
        }


# ── 执行层：只跑固定模板 ────────────────────────────────
class Runner:
    """把动作翻译成 argv，交给 Tunnel Manager 的通道执行。"""

    def __init__(self, registry: Registry, timeout: float = 15.0) -> None:
        self.registry = registry
        self.timeout = timeout

    def run(self, device_id: str, script: str) -> dict[str, Any]:
        from .executor import run_script
        return run_script(self.registry, device_id, script, self.timeout)


def _q(value: str) -> str:
    return shlex.quote(value)


PATH_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f]")
ENTRY_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")


def _validate_entry_id(value: str) -> None:
    if not ENTRY_ID.fullmatch(value):
        raise TrashError("invalid_operation_id", "操作 ID 只能包含字母、数字、下划线和连字符")


def _trash_entry_path(entry_id: str, name: str | None = None) -> str:
    path = entry_id if name is None else f"{entry_id}/{name}"
    return f'"$HOME/{REMOTE_TRASH_REL}/files/"{_q(path)}'


def validate_path_arg(path: str) -> None:
    """在拼命令之前就把可疑路径挡住，shlex 只是兜底不是唯一防线。"""
    if not path or len(path) > 1024:
        raise TrashError("path_rejected", "路径为空或过长（>1024）")
    if PATH_FORBIDDEN.search(path):
        raise TrashError("path_rejected", "路径包含控制字符")
    if ".." in Path(path).parts:
        raise TrashError("path_rejected", "路径包含 .. ，拒绝处理")
    if not (path.startswith("/") or path.startswith("~")):
        raise TrashError("path_rejected", "必须是绝对路径或 ~ 开头")
    if path in ("/", "~", "~/", "/."):
        raise TrashError("path_rejected", "不允许操作根目录或家目录本身")


def _remote_path(path: str) -> str:
    """把 ~ 转成远程可展开的表达式；绝对路径直接引用。"""
    if path == "~":
        return '"$HOME"'
    if path.startswith("~/"):
        return '"$HOME"/' + _q(path[2:])
    return _q(path)


class TrashManager:
    def __init__(self, registry: Registry, config: TrashConfig | None = None,
                 index_dir: Path | str | None = None,
                 runner: Runner | None = None) -> None:
        self.registry = registry
        self.config = config or TrashConfig()
        self.index_dir = Path(index_dir or (Path.home() / ".local" / "state"
                                            / "tunnel-manager" / "trash")).expanduser()
        self.index_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.index_dir, 0o700)
        self.runner = runner or Runner(registry)

    # ---------- 索引 ----------
    def _index_path(self, device_id: str) -> Path:
        return self.index_dir / f"{device_id}.json"

    def _read(self, device_id: str) -> list[TrashEntry]:
        p = self._index_path(device_id)
        if not p.exists():
            return []
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise TrashError("index_corrupt", f"{device_id} 的回收索引损坏：{exc}") from exc
        return [TrashEntry(**e) for e in raw.get("entries", [])]

    def _write(self, device_id: str, entries: list[TrashEntry]) -> None:
        p = self._index_path(device_id)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"version": 1, "device_id": device_id,
                                   "updated_at": now_iso(),
                                   "entries": [e.to_dict() for e in entries]},
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)

    def _lock(self, device_id: str):
        fh = open(self.index_dir / f".{device_id}.lock", "a+")
        fcntl.flock(fh, fcntl.LOCK_EX)
        return fh

    # ---------- 权限 ----------
    def _require(self, device_id: str, op: Operation) -> None:
        device = self.registry.devices.get(device_id)
        if device is None:
            raise TrashError("device_not_found", f"设备不存在：{device_id}")
        if not device.enabled:
            raise TrashError("device_disabled", f"设备已禁用：{device_id}")
        if not device.allows(op):
            raise TrashError("permission_denied",
                             f"设备 {device_id} 未授权 {op.value}",
                             allowed_operations=device.allowed_operations)

    # ---------- 远程探测 ----------
    def _probe(self, device_id: str, expr: str) -> dict[str, Any]:
        """expr 是已构造好的 shell 表达式（绝对路径已引用，或 "$HOME"/rel）。"""
        script = (
            f'P={expr}\n'
            'if [ -L "$P" ]; then K=link; '
            'elif [ -d "$P" ]; then K=dir; '
            'elif [ -e "$P" ]; then K=file; '
            'else echo MISSING; exit 3; fi\n'
            'R=$(realpath -m "$P" 2>/dev/null) || R="$P"\n'
            'if [ "$K" = dir ]; then S=$(( $(du -sk "$P" 2>/dev/null | cut -f1) * 1024 )); '
            'else S=$(stat -c %s "$P" 2>/dev/null || echo 0); fi\n'
            'printf "%s\\n%s\\n%s\\n%s\\n" "$K" "$R" "$HOME" "$S"\n'
        )
        out = self.runner.run(device_id, script)
        if not out.get("success") and "MISSING" in (out.get("stdout") or ""):
            raise TrashError("path_not_found", f"路径不存在：{expr}")
        if not out.get("success"):
            raise TrashError("device_offline",
                             f"无法访问设备 {device_id}：{(out.get('stderr') or '').strip()[:160]}",
                             device_id=device_id)
        lines = (out.get("stdout") or "").splitlines()
        if len(lines) < 4:
            raise TrashError("probe_failed", f"探测结果异常：{lines}")
        kind, real, home, size_raw = lines[0], lines[1], lines[2], lines[3]
        size_bytes = int(size_raw) if size_raw.strip().isdigit() else 0
        return {"kind": kind, "real": real, "home": home, "size_bytes": size_bytes}

    def _is_protected(self, real: str, home: str) -> bool:
        for base in PROTECTED_ABS:
            if real == base or real.startswith(base + "/"):
                return True
        for rel in PROTECTED_HOME_REL:
            base = f"{home.rstrip('/')}/{rel}"
            if real == base or real.startswith(base + "/"):
                return True
        if real.rstrip("/") == home.rstrip("/"):
            return True                      # 家目录本身不许整块删
        return False

    def _trash_usage_kb(self, device_id: str) -> int:
        script = f'D="$HOME/{REMOTE_TRASH_REL}"; mkdir -p "$D" && du -sk "$D" 2>/dev/null | cut -f1'
        out = self.runner.run(device_id, script)
        if not out.get("success"):
            raise TrashError("device_offline", f"无法统计 {device_id} 回收站容量")
        raw = (out.get("stdout") or "").strip()
        return int(raw) if raw.isdigit() else 0

    # ---------- 回收 ----------
    def remove(self, device_id: str, path: str, recursive: bool = False,
               operation_id: str | None = None) -> dict[str, Any]:
        self._require(device_id, Operation.FS_TRASH)
        validate_path_arg(path)
        if operation_id is not None:
            _validate_entry_id(operation_id)
            for e in self._read(device_id):
                if e.id == operation_id:
                    out = e.to_dict()
                    out.update({"ok": True, "duplicate": True,
                                "size_human": human_size(e.size_bytes),
                                "message": "该 operation_id 已处理过，未重复回收"})
                    return out
        target = _remote_path(path)

        info = self._probe(device_id, target)
        if self._is_protected(info["real"], info["home"]):
            raise TrashError("protected_path", f"受保护路径不可操作：{info['real']}")
        if info["kind"] == "dir" and not recursive:
            raise TrashError("recursive_required", "目标是目录，需要显式 --recursive")
        if info["kind"] == "dir":
            # 递归移动会把整棵树带走，必须确认里面没有受保护的东西
            for base in PROTECTED_ABS + tuple(f"{info['home'].rstrip('/')}/{r}" for r in PROTECTED_HOME_REL):
                if base.startswith(info["real"].rstrip("/") + "/"):
                    raise TrashError("protected_content",
                                     f"目标是受保护路径 {base} 的上层目录，拒绝递归回收")
            find_script = ('find ' + _q(info["real"]) +
                           r' -maxdepth 4 \( -name .ssh -o -name .gnupg -o -name .hermes \)'
                           ' -print -quit 2>/dev/null')
            fo = self.runner.run(device_id, find_script)
            if (fo.get("stdout") or "").strip():
                raise TrashError("protected_content",
                                 f"目录内包含受保护子目录：{(fo.get('stdout') or '').strip()}")

        if info["kind"] == "link":
            # 只移动链接本身；若指向受保护区域则拒绝，避免"删链接=删目标"的误解
            raise TrashError("symlink_refused",
                             "目标是符号链接，SafeFS 不处理链接，请人确认后用其他方式",
                             real=info["real"])

        size_bytes = info["size_bytes"]
        used_kb = self._trash_usage_kb(device_id)
        limit_kb = int(self.config.max_size_gb * 1024 * 1024)
        if used_kb + (size_bytes // 1024) > limit_kb:
            raise TrashError(
                "capacity_exceeded",
                f"回收站容量不足：已用 {human_size(used_kb * 1024)}，"
                f"本条需要 {human_size(size_bytes)}，上限 {self.config.max_size_gb}GB。"
                f"不会降级为直接删除，请先人工清理",
                used_bytes=used_kb * 1024, need_bytes=size_bytes,
                limit_bytes=limit_kb * 1024)

        entry_id = operation_id or (time.strftime("%Y%m%dT%H%M%S", time.localtime())
                                    + "-" + uuid.uuid4().hex[:8])
        base = Path(info["real"]).name or "root"
        trash_path_display = f"~/{REMOTE_TRASH_REL}/files/{entry_id}/{base}"
        removed_at = now_iso()
        expires_at = (datetime.now().astimezone()
                      + timedelta(days=self.config.retention_days)).isoformat(timespec="seconds")

        meta = {"operation_id": entry_id, "device_id": device_id,
                "original_path": info["real"], "kind": info["kind"],
                "size_bytes": size_bytes, "removed_at": removed_at,
                "expires_at": expires_at}
        meta_b64 = base64.b64encode(json.dumps(meta, ensure_ascii=False).encode("utf-8")).decode()

        script = (
            f'D={_trash_entry_path(entry_id)}\n'
            f'P={target}\n'
            'mkdir -p "$D" || exit 11\n'
            'FROM=$(stat -c %d -- "$P") && TO=$(stat -c %d -- "$D") || exit 11\n'
            'if [ "$FROM" != "$TO" ]; then echo CROSS_DEVICE; rmdir "$D" 2>/dev/null; exit 13; fi\n'
            'mv -- "$P" "$D"/ || { echo "MOVE_FAILED"; rmdir "$D" 2>/dev/null; exit 12; }\n'
            f'printf %s {_q(meta_b64)} | base64 -d > "$D/meta.json" 2>/dev/null || true\n'
            'echo MOVED\n'
        )

        lock = self._lock(device_id)
        try:
            out = self.runner.run(device_id, script)
            if not out.get("success"):
                stderr = (out.get("stderr") or "").lower()
                if "cross-device" in stderr or "CROSS_DEVICE" in (out.get("stdout") or ""):
                    raise TrashError("cross_device",
                                     "目标与回收站不在同一文件系统，拒绝处理（不做拷贝后删除）")
                raise TrashError("move_failed",
                                 f"回收失败，文件应保持原样：{(out.get('stderr') or '').strip()[:200]}",
                                 exit_code=out.get("exit_code"))

            entry = TrashEntry(
                id=entry_id, device_id=device_id, original_path=info["real"],
                trash_path=trash_path_display, kind=info["kind"],
                size_bytes=size_bytes, removed_at=removed_at,
                expires_at=(datetime.now().astimezone()
                            + timedelta(days=self.config.retention_days)).isoformat(timespec="seconds"))
            entries = self._read(device_id)
            entries.append(entry)
            try:
                self._write(device_id, entries)
            except Exception as exc:  # noqa: BLE001
                # 记录没落盘 → 把文件搬回去
                back = (f'mv -- {_trash_entry_path(entry_id, base)} '
                        f'{_q(info["real"])} && rmdir {_trash_entry_path(entry_id)}')
                self.runner.run(device_id, back)
                raise TrashError("index_write_failed",
                                 f"记录写入失败，已尝试把文件搬回原处：{exc}") from exc
            result = entry.to_dict()
            result["ok"] = True
            result["size_human"] = human_size(size_bytes)
            return result
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()

    # ---------- 对账 ----------
    def reconcile(self, device_id: str) -> dict[str, Any]:
        """设备重连后核对真实状态：不假设成功，也不假设失败。"""
        self._require(device_id, Operation.FS_READ)
        if not self._index_path(device_id).exists():
            return {"ok": True, "device_id": device_id, "checked": 0, "entries": []}
        entries = self._read(device_id)
        results = []
        for e in entries:
            if e.status != "in_trash":
                continue
            name = Path(e.original_path).name
            script = (
                f'T={_trash_entry_path(e.id, name)}\n'
                f'O={_q(e.original_path)}\n'
                '[ -e "$T" ] && echo "T=1" || echo "T=0"\n'
                '[ -e "$O" ] || [ -L "$O" ] && echo "O=1" || echo "O=0"\n'
            )
            out = self.runner.run(device_id, script)
            if not out.get("success"):
                results.append({"id": e.id, "state": "device_unreachable"})
                continue
            txt = out.get("stdout") or ""
            in_trash = "T=1" in txt
            at_original = "O=1" in txt
            state = ("in_trash" if in_trash and not at_original else
                     "not_moved" if at_original and not in_trash else
                     "both_exist" if in_trash and at_original else "both_missing")
            if state != "in_trash":
                e.notes = sorted(set(e.notes + [f"reconcile:{state}@{now_iso()}"]))
            results.append({"id": e.id, "state": state})
        self._write(device_id, entries)
        summary = {}
        for r in results:
            summary[r["state"]] = summary.get(r["state"], 0) + 1
        return {"ok": True, "device_id": device_id, "checked": len(results),
                "summary": summary, "entries": results}

    # ---------- 查询 ----------
    def _decorate(self, entry: TrashEntry) -> dict[str, Any]:
        d = entry.to_dict()
        try:
            exp = datetime.fromisoformat(entry.expires_at)
            now = datetime.now().astimezone()
            secs = (exp - now).total_seconds()
            d["days_left"] = max(0, int(secs // 86400))
            d["expired"] = secs <= 0
        except Exception:  # noqa: BLE001
            d["days_left"] = None
            d["expired"] = False
        d["size_human"] = human_size(entry.size_bytes)
        return d

    def list(self, device_id: str | None = None, include_restored: bool = False) -> list[dict[str, Any]]:
        devices = [device_id] if device_id else list(self.registry.devices)
        out: list[dict[str, Any]] = []
        for dev in devices:
            if not self._index_path(dev).exists():
                continue
            for e in self._read(dev):
                if not include_restored and e.status != "in_trash":
                    continue
                out.append(self._decorate(e))
        out.sort(key=lambda x: x["removed_at"], reverse=True)
        return out

    def stats(self) -> dict[str, Any]:
        per_device = []
        total_entries = total_bytes = 0
        for dev_id in self.registry.devices:
            entries = [e for e in self._read(dev_id) if e.status == "in_trash"] \
                if self._index_path(dev_id).exists() else []
            if not entries and not self._index_path(dev_id).exists():
                per_device.append({"device_id": dev_id, "entries": 0, "bytes": 0,
                                   "bytes_human": human_size(0), "online": None,
                                   "capacity_used_bytes": None, "capacity_limit_bytes":
                                   int(self.config.max_size_gb * 1024 ** 3),
                                   "oldest": None, "expiring_7d": 0})
                continue
            bytes_sum = sum(e.size_bytes for e in entries)
            total_entries += len(entries)
            total_bytes += bytes_sum
            per_device.append({
                "device_id": dev_id,
                "entries": len(entries),
                "bytes": bytes_sum,
                "bytes_human": human_size(bytes_sum),
                "oldest": min((e.removed_at for e in entries), default=None),
                "expiring_7d": sum(1 for e in entries
                                   if self._decorate(e)["expired"] is False
                                   and (self._decorate(e)["days_left"] or 99) <= 7),
                "capacity_limit_bytes": int(self.config.max_size_gb * 1024 ** 3),
            })
        return {
            "ok": True,
            "config": self.config.to_dict(),
            "total_entries": total_entries,
            "total_bytes": total_bytes,
            "total_human": human_size(total_bytes),
            "devices": per_device,
            "generated_at": now_iso(),
        }

    def cleanup_preview(self) -> dict[str, Any]:
        """只读预览：哪些到期了。不做任何删除。"""
        expired = [e for e in self.list() if e["expired"]]
        soon = [e for e in self.list() if not e["expired"] and (e["days_left"] or 99) <= 7]
        return {
            "ok": True,
            "dry_run": True,
            "purge_implemented": False,
            "note": "本版不执行永久删除；此命令仅预览",
            "expired_count": len(expired),
            "expired_bytes": sum(e["size_bytes"] for e in expired),
            "expired": expired,
            "expiring_within_7d": soon,
            "retention_days": self.config.retention_days,
            "auto_purge_enabled": self.config.auto_purge_expired,
        }

    # ---------- 恢复 ----------
    def _online(self, device_id: str) -> bool:
        out = self.runner.run(device_id, "echo OK")
        return bool(out.get("success"))

    def restore(self, entry_id: str) -> dict[str, Any]:
        _validate_entry_id(entry_id)
        # 先定位记录（跨设备搜索）
        found: tuple[str, TrashEntry] | None = None
        for dev_id in self.registry.devices:
            if not self._index_path(dev_id).exists():
                continue
            for e in self._read(dev_id):
                if e.id == entry_id:
                    found = (dev_id, e)
                    break
            if found:
                break
        if not found:
            raise TrashError("not_found", f"回收记录不存在：{entry_id}")
        device_id, entry = found
        self._require(device_id, Operation.FS_RESTORE)
        if entry.status != "in_trash":
            raise TrashError("not_in_trash", f"该记录状态为 {entry.status}")

        if not self._online(device_id):
            raise TrashError("device_offline",
                             f"设备 {device_id} 当前不可达，记录已保留，恢复稍后重试",
                             entry_id=entry.id, device_id=device_id, retryable=True)

        name = Path(entry.original_path).name
        script = (
            f'SRC={_trash_entry_path(entry_id, name)}\n'
            f'DST={_q(entry.original_path)}\n'
            '[ -e "$SRC" ] || { echo TRASH_MISSING; exit 21; }\n'
            'if [ -e "$DST" ] || [ -L "$DST" ]; then echo TARGET_EXISTS; exit 22; fi\n'
            'mkdir -p "$(dirname "$DST")" || exit 23\n'
            'mv -- "$SRC" "$DST" || { echo RESTORE_FAILED; exit 24; }\n'
            'echo RESTORED\n'
        )
        out = self.runner.run(device_id, script)
        stdout = (out.get("stdout") or "")
        if "TARGET_EXISTS" in stdout:
            raise TrashError("target_exists", f"原路径已存在，默认不覆盖：{entry.original_path}")
        if "TRASH_MISSING" in stdout:
            raise TrashError("trash_missing", "回收站里的实体不存在，记录已保留待人工核对")
        if "RESTORE_FAILED" in stdout or not out.get("success"):
            raise TrashError("restore_failed",
                             f"恢复失败：{(out.get('stderr') or stdout).strip()[:200]}")

        lock = self._lock(device_id)
        try:
            entries = self._read(device_id)
            for e in entries:
                if e.id == entry_id:
                    e.status = "restored"
                    e.restored_at = now_iso()
            self._write(device_id, entries)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()

        self.runner.run(device_id,
                        f'rmdir {_trash_entry_path(entry_id)} 2>/dev/null || true')
        return {"ok": True, "id": entry_id, "device_id": device_id,
                "restored_to": entry.original_path, "restored_at": now_iso()}
