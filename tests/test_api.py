"""API 契约测试：schema、三种健康、快照 ID、过期。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from tunnel_manager.api import (SCHEMA_VERSION, build_health, build_snapshot, build_topology,
                     judge_infrastructure, judge_monitor, snapshot_id_of)
from tunnel_manager.registry import Registry

FIXTURE = Path(__file__).parent / "fixtures" / "topology.yaml"


def _iso(seconds_ago: int = 0) -> str:
    return (datetime.now().astimezone() - timedelta(seconds=seconds_ago)).isoformat(timespec="seconds")


def write_state(tmp_path: Path, updated_ago: int = 2, interval: float = 15.0,
                tunnel_status: str = "healthy", device_ok: bool = True) -> Path:
    p = tmp_path / "monitor.json"
    p.write_text(json.dumps({
        "updated_at": _iso(updated_ago),
        "interval_seconds": interval,
        "monitor_pid": 1234,
        "tunnels": {"a": {"status": tunnel_status, "checked_at": _iso(updated_ago)}},
        "devices": {"d1": {"collection_status": "ok" if device_ok else "unavailable",
                           "sampled_at": _iso(updated_ago),
                           "stale": not device_ok,
                           "metrics": {"cpu": {"usage_percent": 12.0, "logical_cores": 4}}}},
        "events": [],
    }), encoding="utf-8")
    return p


def test_schema_and_required_fields(tmp_path):
    reg = Registry.load(FIXTURE)
    snap = build_snapshot(reg, write_state(tmp_path))
    for key in ("schema_version", "snapshot_id", "collection_interval_seconds",
                "api_status", "monitor_status", "infrastructure_status", "status",
                "tunnels", "devices", "events"):
        assert key in snap
    assert snap["schema_version"] == SCHEMA_VERSION
    assert snap["collection_interval_seconds"] == 15.0


def test_snapshot_id_stable_and_unique(tmp_path):
    a = snapshot_id_of("2026-12-08T10:00:00+08:00", {"x": {}}, {"y": {}})
    b = snapshot_id_of("2026-12-08T10:00:00+08:00", {"x": {}}, {"y": {}})
    c = snapshot_id_of("2026-12-08T10:00:05+08:00", {"x": {}}, {"y": {}})
    assert a == b and a != c and len(a) == 16


def test_fresh_data_all_ok(tmp_path):
    reg = Registry.load(FIXTURE)
    snap = build_snapshot(reg, write_state(tmp_path, updated_ago=2))
    assert snap["monitor_status"]["ok"] is True
    assert snap["infrastructure_status"]["ok"] is True
    assert snap["status"]["overall"] == "ok"


def test_stale_monitor_infrastructure_still_reported(tmp_path):
    """数据过期 ≠ 基础设施坏：两者分开。"""
    reg = Registry.load(FIXTURE)
    snap = build_snapshot(reg, write_state(tmp_path, updated_ago=600))
    assert snap["monitor_status"]["ok"] is False
    assert snap["status"]["monitor"] == "stale"
    # 通道本身仍是 healthy，不能被"数据过期"污染
    assert snap["infrastructure_status"]["ok"] is True
    assert snap["status"]["overall"] == "unknown"


def test_tunnel_down_marks_infrastructure_degraded(tmp_path):
    reg = Registry.load(FIXTURE)
    snap = build_snapshot(reg, write_state(tmp_path, tunnel_status="unavailable"))
    assert snap["infrastructure_status"]["ok"] is False
    assert "a" in snap["infrastructure_status"]["unhealthy_tunnels"]
    assert snap["status"]["overall"] == "degraded"
    assert snap["monitor_status"]["ok"] is True    # 监测本身没问题


def test_api_status_always_ok(tmp_path):
    reg = Registry.load(FIXTURE)
    snap = build_snapshot(reg, write_state(tmp_path))
    assert snap["api_status"]["ok"] is True
    assert snap["api_status"]["schema_version"] == SCHEMA_VERSION
    assert snap["api_status"]["uptime_seconds"] >= 0


def test_missing_state_file(tmp_path):
    reg = Registry.load(FIXTURE)
    snap = build_snapshot(reg, tmp_path / "nope.json")
    assert snap["monitor_status"]["ok"] is False
    assert snap["monitor_status"]["age_seconds"] is None
    assert snap["devices"] == {}


def test_health_aggregates(tmp_path):
    reg = Registry.load(FIXTURE)
    ok = build_health(reg, write_state(tmp_path))
    assert ok["ok"] is True
    bad = build_health(reg, write_state(tmp_path, updated_ago=600))
    assert bad["ok"] is False
    assert bad["schema_version"] == SCHEMA_VERSION


def test_topology_has_no_secrets():
    reg = Registry.load(FIXTURE)
    topo = build_topology(reg)
    blob = json.dumps(topo)
    for secret in ("IdentityFile", "id_tm_example", "ssh.example.invalid", "127.0.0.1:2222"):
        assert secret not in blob
    assert topo["schema_version"] == SCHEMA_VERSION
    assert len(topo["nodes"]) == 4 and len(topo["edges"]) == 6
    # 服务是设备的能力登记，必须一起输出（否则面板看不到"谁能提供什么"）
    assert len(topo["services"]) == 6
    assert {"id", "device_id", "tunnel_id", "kind"} <= set(topo["services"][0])


def test_monitor_threshold_scales_with_interval():
    m = judge_monitor({"updated_at": _iso(50), "interval_seconds": 10}, age=50)
    assert m["ok"] is False                    # 3×10=30s 阈值
    m2 = judge_monitor({"updated_at": _iso(10), "interval_seconds": 60}, age=10)
    assert m2["ok"] is True


def test_devices_without_metrics_flagged():
    i = judge_infrastructure({"a": {"status": "healthy"}},
                             {"d": {"collection_status": "unavailable", "stale": True}})
    assert i["ok"] is False
    assert i["devices_without_metrics"] == ["d"]
