"""资源注册表的写操作：新增 / 修改 / 删除 / 校验 / 原子保存。

原则：
- 所有改动先写临时文件，再用 Registry 完整校验，通过后才原子替换
- 保存前自动备份一份 .bak（只保留最近一份）
- 删除设备前检查是否仍被通道引用
"""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

from .models import KNOWN_OPERATIONS
from .registry import ConfigError, Registry


class NotFound(Exception):
    pass


class Manager:
    def __init__(self, path: Path | str, allow_permission_change: bool = False) -> None:
        self.path = Path(path).expanduser()
        self.allow_permission_change = allow_permission_change
        if not self.path.exists():
            raise ConfigError(f"配置文件不存在: {self.path}")

    # ---------- 权限护栏 ----------
    # 由 KNOWN_OPERATIONS 推导：未来新增任何操作都会自动纳入护栏，不会漏
    BASELINE_OPS = {"health_check"}
    PRIVILEGED_OPS = set(KNOWN_OPERATIONS) - BASELINE_OPS

    AUDIT_PATH = Path.home() / ".local" / "state" / "tunnel-manager" / "permission-audit.jsonl"

    def _audit(self, device_id: str, before: list[str], after: list[str],
               added: list[str], removed: list[str], allowed: bool) -> None:
        """权限变更留痕：增加和减少都要记，便于事后核对。"""
        import json as _json
        from datetime import datetime
        self.AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "device_id": device_id,
            "before": sorted(before),
            "after": sorted(after),
            "added": sorted(added),
            "removed": sorted(removed),
            "approved": allowed,
            "actor": os.environ.get("USER", ""),
        }
        with open(self.AUDIT_PATH, "a", encoding="utf-8") as fh:
            fh.write(_json.dumps(rec, ensure_ascii=False) + "\n")

    def _guard_ops(self, new_ops: list[str], current_ops: list[str] | None,
                   device_id: str = "-") -> None:
        """任何非基线权限的**新增**都必须显式批准；减少也要留痕。"""
        unknown = [op for op in new_ops if op not in KNOWN_OPERATIONS]
        if unknown:
            raise ConfigError(f"未知权限，拒绝写入: {unknown}")
        current = set(current_ops or [])
        incoming = set(new_ops)
        added = sorted(incoming - current)
        removed = sorted(current - incoming)
        privileged_added = [op for op in added if op in self.PRIVILEGED_OPS]
        allowed = bool(privileged_added) and self.allow_permission_change

        if (added or removed):
            self._audit(device_id, sorted(current), sorted(incoming),
                        added, removed, allowed or not privileged_added)

        if privileged_added and not self.allow_permission_change:
            raise ConfigError(
                f"拒绝自行扩大权限: {privileged_added}。"
                f"如确需授权，请人执行时加 --allow-permission-change")

    # ---------- 底层读写 ----------
    def _load_raw(self) -> dict[str, Any]:
        return yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}

    def _save_raw(self, raw: dict[str, Any]) -> None:
        self._validate_raw(raw)
        backup = self.path.with_suffix(self.path.suffix + ".bak")
        if self.path.exists():
            backup.write_text(self.path.read_text(encoding="utf-8"), encoding="utf-8")
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
                       encoding="utf-8")
        os.replace(tmp, self.path)

    def _validate_raw(self, raw: dict[str, Any]) -> None:
        """写临时文件后交给 Registry 做全量校验（引用、重复、依赖环）。"""
        probe = self.path.with_suffix(self.path.suffix + ".validate")
        probe.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
                         encoding="utf-8")
        try:
            Registry.load(probe)
        finally:
            probe.unlink(missing_ok=True)

    # ---------- 设备 ----------
    def add_device(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw = self._load_raw()
        devices = raw.setdefault("devices", [])
        if any(d["device_id"] == payload.get("device_id") for d in devices):
            raise ConfigError(f"设备已存在: {payload.get('device_id')}")
        self._guard_ops(list(payload.get("allowed_operations", [])), None,
                        device_id=str(payload.get("device_id", "-")))
        devices.append(payload)
        self._save_raw(raw)
        return payload

    def update_device(self, device_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        raw = self._load_raw()
        for d in raw.get("devices", []):
            if d["device_id"] == device_id:
                if "allowed_operations" in patch:
                    self._guard_ops(list(patch["allowed_operations"]),
                                    list(d.get("allowed_operations", [])),
                                    device_id=device_id)
                d.update(patch)
                self._save_raw(raw)
                return d
        raise NotFound(f"设备不存在: {device_id}")

    def remove_device(self, device_id: str) -> None:
        raw = self._load_raw()
        used_by = [
            t["tunnel_id"] for t in raw.get("tunnels", [])
            if device_id in (t.get("source"), t.get("target"))
        ]
        if used_by:
            raise ConfigError(
                f"设备 {device_id} 仍被通道引用，先删通道: {', '.join(used_by)}")
        before = len(raw.get("devices", []))
        raw["devices"] = [d for d in raw.get("devices", []) if d["device_id"] != device_id]
        if len(raw["devices"]) == before:
            raise NotFound(f"设备不存在: {device_id}")
        # 一并清掉指向它的服务登记
        raw["services"] = [s for s in raw.get("services", []) if s.get("device_id") != device_id]
        self._save_raw(raw)

    # ---------- 通道 ----------
    def add_tunnel(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw = self._load_raw()
        tunnels = raw.setdefault("tunnels", [])
        if any(t["tunnel_id"] == payload.get("tunnel_id") for t in tunnels):
            raise ConfigError(f"通道已存在: {payload.get('tunnel_id')}")
        tunnels.append(payload)
        self._save_raw(raw)
        return payload

    def update_tunnel(self, tunnel_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        raw = self._load_raw()
        for t in raw.get("tunnels", []):
            if t["tunnel_id"] == tunnel_id:
                # connection_profile 允许局部覆盖
                if "connection_profile" in patch and isinstance(patch["connection_profile"], dict):
                    merged = copy.deepcopy(t.get("connection_profile") or {})
                    merged.update(patch["connection_profile"])
                    patch = {**patch, "connection_profile": merged}
                t.update(patch)
                self._save_raw(raw)
                return t
        raise NotFound(f"通道不存在: {tunnel_id}")

    def remove_tunnel(self, tunnel_id: str) -> None:
        raw = self._load_raw()
        for t in raw.get("tunnels", []):
            deps = (t.get("connection_profile") or {}).get("probe_dependencies") or {}
            if tunnel_id in deps.values():
                raise ConfigError(f"通道 {t['tunnel_id']} 的检测依赖引用了 {tunnel_id}")
        before = len(raw.get("tunnels", []))
        raw["tunnels"] = [t for t in raw.get("tunnels", []) if t["tunnel_id"] != tunnel_id]
        if len(raw["tunnels"]) == before:
            raise NotFound(f"通道不存在: {tunnel_id}")
        raw["services"] = [s for s in raw.get("services", []) if s.get("tunnel_id") != tunnel_id]
        self._save_raw(raw)

    # ---------- 校验 ----------
    def validate(self) -> dict[str, Any]:
        reg = Registry.load(self.path)
        return {
            "ok": True,
            "devices": len(reg.devices),
            "tunnels": len(reg.tunnels),
            "services": len(reg.services),
            "path": str(self.path),
        }
