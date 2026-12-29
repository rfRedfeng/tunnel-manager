"""最小只读 HTTP API。

原则：
- 只读监测缓存，不重新采集、不连接设备
- 只监听回环地址
- 不输出私钥路径、主机地址等不必要字段
- 三种健康分开报告：API 自身 / 监测服务 / 被监测基础设施
"""
from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .monitor import DEFAULT_STATE as DEFAULT_MONITOR_STATE
from .registry import Registry

SCHEMA_VERSION = "1.0"
API_VERSION = "0.2.0"
DEFAULT_STALE_SECONDS = 90
_STARTED_AT = time.time()


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _parse_iso(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except Exception:  # noqa: BLE001
        return None


def load_monitor(path: Path) -> dict[str, Any]:
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:  # noqa: BLE001
        pass
    return {"tunnels": {}, "devices": {}, "events": [], "updated_at": None}


def sanitize_devices(devices: dict[str, Any]) -> dict[str, Any]:
    """去掉内部字段（_raw_cpu 等），只留展示所需。"""
    out = {}
    for dev_id, d in (devices or {}).items():
        out[dev_id] = {
            "collection_status": d.get("collection_status"),
            "sampled_at": d.get("sampled_at"),
            "stale": d.get("stale", False),
            "error": d.get("error"),
            "metrics": d.get("metrics"),
        }
    return out


def snapshot_id_of(updated_at: str | None, tunnels: dict, devices: dict) -> str:
    """同一份监测快照得到同一个 ID（不是随机数），便于前端去重。"""
    raw = f"{updated_at}|{len(tunnels)}|{len(devices)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def monitor_freshness(data: dict[str, Any]) -> dict[str, Any]:
    ts = _parse_iso(data.get("updated_at"))
    age = round(time.time() - ts, 1) if ts is not None else None
    return judge_monitor(data, age)


def judge_monitor(data: dict[str, Any], age: float | None) -> dict[str, Any]:
    """监测服务自身的健康：数据够不够新。"""
    interval = data.get("interval_seconds")
    threshold = max(float(interval) * 3, 45.0) if interval else 90.0
    alive = age is not None and age <= threshold
    return {
        "ok": bool(alive),
        "last_round_at": data.get("updated_at"),
        "age_seconds": age,
        "interval_seconds": interval,
        "pid": data.get("monitor_pid"),
        "stale": not alive,
        "threshold_seconds": round(threshold, 1),
    }


def judge_infrastructure(tunnels: dict[str, Any], devices: dict[str, Any]) -> dict[str, Any]:
    """被监测对象本身：通道通不通、设备有没有数据。"""
    counts: dict[str, int] = {}
    bad: list[str] = []
    for tid, t in (tunnels or {}).items():
        status = t.get("status", "unknown")
        counts[status] = counts.get(status, 0) + 1
        if status != "healthy":
            bad.append(tid)
    no_metrics = [d for d, v in (devices or {}).items()
                  if v.get("stale") or v.get("collection_status") != "ok"]
    ok = bool(tunnels) and not bad and not no_metrics
    return {
        "ok": ok,
        "tunnels_total": len(tunnels or {}),
        "tunnels_by_status": counts,
        "unhealthy_tunnels": sorted(bad),
        "devices_total": len(devices or {}),
        "devices_without_metrics": sorted(no_metrics),
    }


def api_status() -> dict[str, Any]:
    return {
        "ok": True,
        "version": API_VERSION,
        "schema_version": SCHEMA_VERSION,
        "started_at": datetime.fromtimestamp(_STARTED_AT).astimezone().isoformat(timespec="seconds"),
        "uptime_seconds": round(time.time() - _STARTED_AT, 1),
    }


def build_snapshot(registry: Registry, monitor_path: Path,
                   stale_seconds: int = DEFAULT_STALE_SECONDS) -> dict[str, Any]:
    data = load_monitor(monitor_path)
    updated_at = data.get("updated_at")

    tunnels = data.get("tunnels", {})
    devices = sanitize_devices(data.get("devices", {}))
    mstat = monitor_freshness(data)
    istat = judge_infrastructure(tunnels, devices)

    overall = "unknown" if not mstat["ok"] else ("ok" if istat["ok"] else "degraded")

    return {
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": snapshot_id_of(updated_at, tunnels, devices),
        "generated_at": now_iso(),
        "api_status": api_status(),
        "monitor_status": mstat,
        "infrastructure_status": istat,
        "status": {
            "overall": overall,
            "api": "ok",
            "monitor": "ok" if mstat["ok"] else "stale",
            "infrastructure": "ok" if istat["ok"] else "degraded",
        },
        "collection_interval_seconds": mstat["interval_seconds"],
        "monitor_updated_at": updated_at,
        "monitor_age_seconds": mstat["age_seconds"],
        "stale": not mstat["ok"],
        "tunnels": tunnels,
        "devices": devices,
        "events": data.get("events", [])[-50:],
    }


def build_topology(registry: Registry) -> dict[str, Any]:
    """只给结构，不给连接参数。"""
    nodes = [
        {"id": d.device_id, "name": d.name, "platform": d.platform,
         "environment": d.environment, "enabled": d.enabled}
        for d in registry.devices.values()
    ]
    edges = [
        {"id": t.tunnel_id, "name": t.name, "type": t.type,
         "source": t.source, "target": t.target,
         "initiator": t.initiator, "recovery_owner": t.recovery_owner,
         "controllable": t.controllable, "enabled": t.enabled}
        for t in registry.tunnels.values()
    ]
    services = [
        {"id": s.service_id, "device_id": s.device_id, "tunnel_id": s.tunnel_id,
         "kind": s.kind, "endpoint": s.endpoint, "enabled": s.enabled}
        for s in registry.services.values()
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now_iso(),
        "nodes": nodes,
        "edges": edges,
        "services": services,
    }


def build_health(registry: Registry, monitor_path: Path,
                 stale_seconds: int = DEFAULT_STALE_SECONDS) -> dict[str, Any]:
    snap = build_snapshot(registry, monitor_path, stale_seconds)
    m, i, a = snap["monitor_status"], snap["infrastructure_status"], snap["api_status"]
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": bool(a["ok"] and m["ok"] and i["ok"]),
        "generated_at": snap["generated_at"],
        "snapshot_id": snap["snapshot_id"],
        "status": snap["status"],
        "api_status": a,
        "monitor_status": m,
        "infrastructure_status": i,
    }


def make_handler(registry: Registry, monitor_path: Path, stale_seconds: int):
    class Handler(BaseHTTPRequestHandler):
        server_version = "TunnelManagerAPI/" + API_VERSION
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, payload: dict[str, Any], code: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Schema-Version", SCHEMA_VERSION)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?")[0].rstrip("/") or "/"
            if path == "/api/v1/snapshot":
                self._send(build_snapshot(registry, monitor_path, stale_seconds))
            elif path == "/api/v1/topology":
                self._send(build_topology(registry))
            elif path == "/api/v1/health":
                self._send(build_health(registry, monitor_path, stale_seconds))
            else:
                self._send({"schema_version": SCHEMA_VERSION,
                            "error": "not_found", "path": path}, 404)

        def do_HEAD(self) -> None:  # noqa: N802
            """只回头部，供探活使用，不产生完整快照。"""
            path = self.path.split("?")[0].rstrip("/") or "/"
            known = path in ("/api/v1/snapshot", "/api/v1/topology", "/api/v1/health")
            self.send_response(200 if known else 404)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Schema-Version", SCHEMA_VERSION)
            self.end_headers()

    return Handler


def serve(registry: Registry, host: str = "127.0.0.1", port: int = 8787,
          monitor_path: Path | str = DEFAULT_MONITOR_STATE,
          stale_seconds: int = DEFAULT_STALE_SECONDS) -> None:
    httpd = ThreadingHTTPServer((host, port), make_handler(registry, Path(monitor_path), stale_seconds))
    print(f"Tunnel Manager API 监听 http://{host}:{port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
