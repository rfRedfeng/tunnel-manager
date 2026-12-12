"""注册表与配置测试：不触碰任何真实设备。"""
from __future__ import annotations

from pathlib import Path

import pytest

from tunnel_manager.registry import ConfigError, Registry

CONFIG = Path(__file__).parent / "fixtures" / "topology.yaml"


def test_loads_fixture_config():
    reg = Registry.load(CONFIG)
    assert len(reg.devices) == 4
    assert len(reg.tunnels) == 6
    assert reg.device("workstation").environment == "wsl2"
    assert reg.device("mobile-node").platform == "android"


def test_reverse_tunnel_semantics():
    """反向隧道：发起方是设备端，恢复责任也在设备端，管理器不可控。"""
    reg = Registry.load(CONFIG)
    t = reg.tunnel("workstation-ssh")
    assert t.type == "reverse-ssh"
    assert t.initiator == "target"
    assert t.recovery_owner == "target"
    assert t.controllable is False
    # 访问方向：从云端看过去，目标仍是设备
    assert t.source == "control-node" and t.target == "workstation"


def test_forward_tunnel_is_controllable():
    reg = Registry.load(CONFIG)
    t = reg.tunnel("edge-ssh")
    assert t.initiator == "local"
    assert t.controllable is True


def test_duplicate_device_rejected(tmp_path):
    cfg = tmp_path / "d.yaml"
    cfg.write_text("""
devices:
  - {device_id: a, name: A, platform: linux}
  - {device_id: a, name: B, platform: linux}
tunnels: []
services: []
""", encoding="utf-8")
    with pytest.raises(ConfigError):
        Registry.load(cfg)


def test_unknown_tunnel_target_rejected(tmp_path):
    cfg = tmp_path / "d.yaml"
    cfg.write_text("""
devices:
  - {device_id: a, name: A, platform: linux}
tunnels:
  - {tunnel_id: t1, name: T, type: ssh, source: a, target: ghost}
services: []
""", encoding="utf-8")
    with pytest.raises(ConfigError):
        Registry.load(cfg)


def test_topology_shape():
    reg = Registry.load(CONFIG)
    topo = reg.topology()
    assert len(topo["nodes"]) == 4
    assert {e["id"] for e in topo["edges"]} >= {"workstation-ssh", "cf-control"}
