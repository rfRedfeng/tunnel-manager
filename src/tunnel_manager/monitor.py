"""最小持续监测：通道状态 + 主机资源 + 断开/恢复事件。

约束（来自项目定义）：
- 只在已登记通道上采集，不额外部署设备端程序
- 拿不到的指标写 unavailable / null，不用 0 顶替
- 通道断开只表示「观测不到」，不断言设备关机
- 数据只进统一缓存文件，供后续 HTTP API / 面板读取
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from .health import check_tunnel
from .models import CheckResult, Status, Tunnel
from .registry import Registry

DEFAULT_STATE = Path(os.environ.get(
    "TM_MONITOR_FILE",
    Path.home() / ".local" / "state" / "tunnel-manager" / "monitor.json"))

MAX_EVENTS = 200

# 采集脚本：只读，纯 /proc 与系统命令
METRICS_SCRIPT = (
    "cat /proc/stat 2>/dev/null; echo '---MEM---'; "
    "grep -E '^(MemTotal|MemAvailable|MemFree):' /proc/meminfo 2>/dev/null; "
    "echo '---LOAD---'; cat /proc/loadavg 2>/dev/null; "
    "echo '---NPROC---'; nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null"
)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# ── 解析（纯函数，便于测试）────────────────────────────
def parse_proc_stat(text: str) -> dict[str, Any]:
    """返回 {'total': (total, idle), 'cores': [(total, idle), ...]}"""
    total = None
    cores: list[tuple[int, int]] = []
    for line in text.splitlines():
        if not line.startswith("cpu"):
            continue
        parts = line.split()
        if len(parts) < 5:
            continue
        name = parts[0]
        values = [int(x) for x in parts[1:]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)   # idle + iowait
        busy_total = sum(values)
        if name == "cpu":
            total = (busy_total, idle)
        elif name[3:].isdigit():
            cores.append((busy_total, idle))
    return {"total": total, "cores": cores}


def parse_meminfo(text: str) -> dict[str, int | None]:
    out: dict[str, int | None] = {"total_bytes": None, "available_bytes": None}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        key = parts[0].rstrip(":")
        try:
            kb = int(parts[1])
        except ValueError:
            continue
        if key == "MemTotal":
            out["total_bytes"] = kb * 1024
        elif key == "MemAvailable":
            out["available_bytes"] = kb * 1024
    return out


def parse_metrics_output(text: str) -> dict[str, Any]:
    """把采集脚本输出切成三段解析。"""
    sections = {"stat": "", "mem": "", "load": "", "nproc": ""}
    current = "stat"
    for line in text.splitlines():
        if line.strip() == "---MEM---":
            current = "mem"; continue
        if line.strip() == "---LOAD---":
            current = "load"; continue
        if line.strip() == "---NPROC---":
            current = "nproc"; continue
        sections[current] += line + "\n"

    stat = parse_proc_stat(sections["stat"])
    mem = parse_meminfo(sections["mem"])
    load = sections["load"].strip().split()[:3] if sections["load"].strip() else []
    nproc_raw = sections["nproc"].strip()
    return {
        "cpu": {"total": stat["total"], "cores": stat["cores"]},
        "memory": mem,
        "load": [float(x) for x in load] if load else None,
        "logical_cores": int(nproc_raw) if nproc_raw.isdigit() else None,
    }


def cpu_usage(prev: dict | None, cur: dict | None) -> dict[str, Any]:
    """由两次采样差分算使用率；只有一次采样时返回 None（不编造）。"""
    if not cur or not cur.get("total"):
        return {"usage_percent": None, "per_core_percent": None}
    if not prev or not prev.get("total"):
        return {"usage_percent": None, "per_core_percent": None, "note": "首次采样，等待下次差分"}

    def pct(a, b):
        dt = b[0] - a[0]
        di = b[1] - a[1]
        if dt <= 0:
            return None
        return round(max(0.0, min(100.0, (dt - di) * 100.0 / dt)), 1)

    usage = pct(prev["total"], cur["total"])
    per_core = []
    for a, b in zip(prev.get("cores", []), cur.get("cores", [])):
        per_core.append(pct(a, b))
    return {"usage_percent": usage, "per_core_percent": per_core or None}


# ── 监测器 ────────────────────────────────────────────
class Monitor:
    def __init__(self, registry: Registry, state_path: Path | str = DEFAULT_STATE,
                 workers: int = 3, interval: float = 15.0) -> None:
        self.registry = registry
        self.path = Path(state_path)
        self.workers = max(1, workers)
        self.interval = float(interval)
        self._raw_prev: dict[str, dict] = {}
        self.data: dict[str, Any] = self._load()

    # ---- 持久化 ----
    def _load(self) -> dict[str, Any]:
        try:
            if self.path.exists():
                return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
        return {"tunnels": {}, "devices": {}, "events": [], "updated_at": None}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def _event(self, kind: str, tunnel_id: str, **extra: Any) -> None:
        self.data["events"].append({"ts": now_iso(), "event": kind,
                                    "tunnel_id": tunnel_id, **extra})
        self.data["events"] = self.data["events"][-MAX_EVENTS:]

    # ---- 单轮 ----
    def check_tunnels_parallel(self) -> list[CheckResult]:
        tunnels = list(self.registry.tunnels.values())
        # 有依赖的先算依赖（依赖本身无依赖，简化处理：两阶段）
        plain = [t for t in tunnels
                 if not ((t.connection_profile or {}).get("probe_dependencies"))]
        dependent = [t for t in tunnels if t not in plain]

        results: list[CheckResult] = []
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            results.extend(pool.map(lambda t: check_tunnel(self.registry, t), plain))
        cache = {r.tunnel_id: r for r in results}
        for t in dependent:
            cache[t.tunnel_id] = check_tunnel(self.registry, t, cache)
        results.extend(cache[t.tunnel_id] for t in dependent)
        return results

    def collect_device_metrics(self, device_id: str) -> dict[str, Any]:
        from .executor import pick_tunnel, _run_local, _run_ssh
        try:
            tunnel = pick_tunnel(self.registry, device_id)
        except Exception as exc:  # noqa: BLE001
            return {"device_id": device_id, "collection_status": "unavailable",
                    "error": str(exc), "metrics": None, "sampled_at": now_iso()}
        if tunnel.type == "local":
            raw = _run_local(METRICS_SCRIPT, 10)
        else:
            raw = _run_ssh(tunnel, METRICS_SCRIPT, 10)
        if not raw.get("success"):
            return {"device_id": device_id, "collection_status": "unavailable",
                    "error": raw.get("error") or "execution_failed",
                    "metrics": None, "sampled_at": now_iso()}

        parsed = parse_metrics_output(raw["stdout"])
        prev = self.data.get("devices", {}).get(device_id, {}).get("_raw_cpu")
        usage = cpu_usage(prev, parsed["cpu"])
        self._raw_prev[device_id] = parsed["cpu"]

        mem = parsed["memory"]
        total, avail = mem.get("total_bytes"), mem.get("available_bytes")
        mem_pct = round((total - avail) * 100.0 / total, 1) if total and avail is not None else None
        return {
            "device_id": device_id,
            "collection_status": "ok",
            "error": None,
            "sampled_at": now_iso(),
            "stale": False,
            "metrics": {
                "cpu": {
                    "logical_cores": parsed["logical_cores"] or len(parsed["cpu"]["cores"]) or None,
                    "usage_percent": usage["usage_percent"],
                    "per_core_percent": usage["per_core_percent"],
                },
                "memory": {"total_bytes": total, "available_bytes": avail,
                           "used_bytes": (total - avail) if (total and avail is not None) else None,
                           "usage_percent": mem_pct},
                "load": parsed["load"],
            },
        }

    def run_once(self) -> dict[str, Any]:
        results = self.check_tunnels_parallel()
        tunnels_state: dict[str, Any] = {}
        for r in results:
            prev = self.data["tunnels"].get(r.tunnel_id, {})
            prev_status = prev.get("status")
            if prev_status and prev_status != r.status.value:
                self._event("recovered" if r.status == Status.HEALTHY else "down",
                            r.tunnel_id, **{"from": prev_status, "to": r.status.value})
            tunnels_state[r.tunnel_id] = {
                "status": r.status.value,
                "error": r.error.value if r.error else None,
                "checked_at": r.checked_at,
                "duration_ms": r.duration_ms,
                "recovery_owner": (self.registry.tunnel(r.tunnel_id).recovery_owner
                                   if self.registry.tunnel(r.tunnel_id) else None),
            }
        self.data["tunnels"] = tunnels_state

        # 只为 healthy 的设备采集资源
        reachable = {r.tunnel_id for r in results if r.status == Status.HEALTHY}
        device_ids = []
        for t in self.registry.tunnels.values():
            if t.tunnel_id in reachable and t.target and t.target not in device_ids:
                device_ids.append(t.target)

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            samples = list(pool.map(self.collect_device_metrics, device_ids))

        devices_state = self.data.get("devices", {})
        for device_id, prev in devices_state.items():
            if device_id not in device_ids and not prev.get("stale"):
                devices_state[device_id] = {
                    **prev, "stale": True, "collection_status": "unavailable",
                    "error": "no_healthy_tunnel", "stale_since": now_iso(),
                }
        for s in samples:
            if s["collection_status"] == "ok":
                s["_raw_cpu"] = self._raw_prev.get(s["device_id"])   # 供下次差分
                devices_state[s["device_id"]] = s
            else:
                prev = devices_state.get(s["device_id"])
                if prev:
                    prev = {**prev, "stale": True, "collection_status": "unavailable",
                            "error": s["error"], "stale_since": prev.get("stale_since") or now_iso()}
                    devices_state[s["device_id"]] = prev
                else:
                    devices_state[s["device_id"]] = s
        self.data["devices"] = devices_state
        self.data["updated_at"] = now_iso()
        self.data["interval_seconds"] = self.interval
        self.data["monitor_pid"] = os.getpid()
        self._save()
        return {"tunnels": tunnels_state, "devices": devices_state,
                "events": self.data["events"][-10:], "updated_at": self.data["updated_at"]}

    # ---- 常驻 ----
    def acquire_lock(self) -> bool:
        """单实例：状态文件旁边放一把 flock，第二个进程直接退出。"""
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_file = open(str(self.path) + ".lock", "w")
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_file.write(str(os.getpid()))
            self._lock_file.flush()
            return True
        except OSError:
            self._lock_file.close()
            self._lock_file = None
            return False

    def run_forever(self, interval: float = 10.0) -> None:
        self.interval = float(interval)
        if not self.acquire_lock():
            print("已有监测进程在运行（状态文件被锁定），退出", flush=True)
            raise SystemExit(3)
        while True:
            started = time.monotonic()
            try:
                snap = self.run_once()
                summary = {k: v["status"] for k, v in snap["tunnels"].items()}
                print(f"[{snap['updated_at']}] " + " ".join(f"{k}={v}" for k, v in summary.items()),
                      flush=True)
            except Exception as exc:  # noqa: BLE001 —— 常驻进程不能因单轮失败退出
                print(f"[{now_iso()}] 本轮异常: {exc}", flush=True)
            elapsed = time.monotonic() - started
            time.sleep(max(1.0, interval - elapsed))
