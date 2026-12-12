"""监测器测试：解析、差分、过期标记、事件。全部用假数据。"""
from __future__ import annotations

import json
from pathlib import Path

from tunnel_manager.monitor import (Monitor, cpu_usage, parse_meminfo, parse_metrics_output,
                         parse_proc_stat)
from tunnel_manager.registry import Registry

FIXTURE = Path(__file__).parent / "fixtures" / "topology.yaml"

STAT_SAMPLE = """cpu  100 0 100 800 0 0 0 0 0 0
cpu0 50 0 50 400 0 0 0 0 0 0
cpu1 50 0 50 400 0 0 0 0 0 0
intr 12345
"""

MEM_SAMPLE = """MemTotal:        1800000 kB
MemFree:          200000 kB
MemAvailable:     600000 kB
"""

FULL = STAT_SAMPLE + "---MEM---\n" + MEM_SAMPLE + "---LOAD---\n0.10 0.20 0.30 1/100 1234\n---NPROC---\n2\n"


def test_parse_proc_stat():
    d = parse_proc_stat(STAT_SAMPLE)
    assert d["total"] == (1000, 800)          # 100+0+100+800 总量，idle=800
    assert len(d["cores"]) == 2
    assert d["cores"][0] == (500, 400)


def test_parse_meminfo():
    d = parse_meminfo(MEM_SAMPLE)
    assert d["total_bytes"] == 1800000 * 1024
    assert d["available_bytes"] == 600000 * 1024


def test_parse_full_output():
    d = parse_metrics_output(FULL)
    assert d["logical_cores"] == 2
    assert d["load"] == [0.1, 0.2, 0.3]
    assert d["cpu"]["total"] == (1000, 800)


def test_cpu_usage_needs_two_samples():
    first = parse_metrics_output(FULL)["cpu"]
    assert cpu_usage(None, first)["usage_percent"] is None
    assert cpu_usage(first, first)["usage_percent"] is None   # 无增量即未知


def test_cpu_usage_delta():
    prev = {"total": (1000, 900), "cores": [(500, 450), (500, 450)]}
    cur = {"total": (1200, 1000), "cores": [(600, 500), (600, 500)]}
    d = cpu_usage(prev, cur)
    assert d["usage_percent"] == 50.0          # 200 增量中 100 空闲 → 50%
    assert d["per_core_percent"] == [50.0, 50.0]


def test_monitor_persists_raw_for_next_round(tmp_path, monkeypatch):
    reg = Registry.load(FIXTURE)
    mon = Monitor(reg, tmp_path / "m.json", workers=2)

    # 让检测与采集都走假数据
    from tunnel_manager.models import CheckResult, Status
    monkeypatch.setattr(mon, "check_tunnels_parallel", lambda: [
        CheckResult("local-main", Status.HEALTHY),
        CheckResult("workstation-ssh", Status.HEALTHY),
    ])
    monkeypatch.setattr(mon, "collect_device_metrics", lambda dev: {
        "device_id": dev, "collection_status": "ok", "error": None,
        "sampled_at": "2026-12-08T10:00:00+08:00", "stale": False,
        "metrics": {"cpu": {"logical_cores": 2, "usage_percent": 10.0,
                            "per_core_percent": [10.0, 10.0]},
                    "memory": {"total_bytes": 100, "available_bytes": 40,
                               "used_bytes": 60, "usage_percent": 60.0},
                    "load": [0.1, 0.1, 0.1]},
    })

    mon.run_once()
    data = json.loads((tmp_path / "m.json").read_text(encoding="utf-8"))
    assert data["tunnels"]["local-main"]["status"] == "healthy"
    assert data["devices"]["control-node"]["metrics"]["memory"]["usage_percent"] == 60.0
    assert data["updated_at"]


def test_events_on_status_change(tmp_path, monkeypatch):
    reg = Registry.load(FIXTURE)
    mon = Monitor(reg, tmp_path / "m.json")
    from tunnel_manager.models import CheckResult, Status

    seq = [
        [CheckResult("local-main", Status.HEALTHY)],
        [CheckResult("local-main", Status.UNAVAILABLE)],
        [CheckResult("local-main", Status.HEALTHY)],
    ]
    monkeypatch.setattr(mon, "collect_device_metrics", lambda dev: {
        "device_id": dev, "collection_status": "unavailable", "error": "x",
        "sampled_at": "t", "metrics": None})
    for round_ in seq:
        monkeypatch.setattr(mon, "check_tunnels_parallel", lambda r=round_: r)
        mon.run_once()

    kinds = [e["event"] for e in mon.data["events"]]
    assert "down" in kinds and "recovered" in kinds


def test_stale_marking_keeps_last_values(tmp_path, monkeypatch):
    reg = Registry.load(FIXTURE)
    mon = Monitor(reg, tmp_path / "m.json")
    from tunnel_manager.models import CheckResult, Status

    monkeypatch.setattr(mon, "check_tunnels_parallel",
                        lambda: [CheckResult("local-main", Status.HEALTHY)])
    monkeypatch.setattr(mon, "collect_device_metrics", lambda dev: {
        "device_id": dev, "collection_status": "ok", "error": None,
        "sampled_at": "2026-12-08T10:00:00+08:00", "stale": False,
        "metrics": {"cpu": {"logical_cores": 2, "usage_percent": 5.0},
                    "memory": {"total_bytes": 100, "available_bytes": 50,
                               "used_bytes": 50, "usage_percent": 50.0},
                    "load": [0, 0, 0]}})
    mon.run_once()

    monkeypatch.setattr(mon, "collect_device_metrics", lambda dev: {
        "device_id": dev, "collection_status": "unavailable", "error": "timeout",
        "sampled_at": "2026-12-08T10:01:00+08:00", "metrics": None})
    mon.run_once()

    d = mon.data["devices"]["control-node"]
    assert d["stale"] is True
    assert d["metrics"]["memory"]["usage_percent"] == 50.0     # 旧值保留


def test_disconnect_marks_previously_sampled_device_stale(tmp_path, monkeypatch):
    from tunnel_manager.models import CheckResult, Status

    mon = Monitor(Registry.load(FIXTURE), tmp_path / "monitor.json")
    mon.data["devices"]["control-node"] = {
        "collection_status": "ok", "stale": False, "metrics": {"memory": {"used_bytes": 42}},
    }
    monkeypatch.setattr(mon, "check_tunnels_parallel", lambda: [
        CheckResult("local-main", Status.UNAVAILABLE),
    ])
    result = mon.run_once()["devices"]["control-node"]
    assert result["stale"] is True
    assert result["collection_status"] == "unavailable"
    assert result["metrics"]["memory"]["used_bytes"] == 42
