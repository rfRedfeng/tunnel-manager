"""注册表写操作测试：全部在临时文件上做，不碰真实配置。"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from tunnel_manager.manage import Manager, NotFound
from tunnel_manager.registry import ConfigError, Registry

FIXTURE = Path(__file__).parent / "fixtures" / "topology.yaml"


@pytest.fixture()
def cfg(tmp_path) -> Path:
    dst = tmp_path / "devices.yaml"
    shutil.copy(FIXTURE, dst)
    return dst


def test_add_device_then_validate(cfg):
    m = Manager(cfg)
    m.add_device({"device_id": "new-box", "name": "新机器", "platform": "linux",
                  "login_user": "root", "allowed_operations": ["health_check"]})
    reg = Registry.load(cfg)
    assert "new-box" in reg.devices
    assert reg.devices["new-box"].login_user == "root"


def test_add_duplicate_device_rejected(cfg):
    m = Manager(cfg)
    with pytest.raises(ConfigError):
        m.add_device({"device_id": "workstation", "name": "dup", "platform": "linux"})


def test_add_tunnel_referencing_unknown_device_rejected(cfg):
    m = Manager(cfg)
    with pytest.raises(ConfigError):
        m.add_tunnel({"tunnel_id": "bad", "name": "bad", "type": "ssh",
                      "source": "control-node", "target": "ghost"})


def test_remove_device_in_use_rejected(cfg):
    m = Manager(cfg)
    with pytest.raises(ConfigError):
        m.remove_device("workstation")     # 仍被 workstation-ssh 引用


def test_remove_tunnel_then_device(cfg):
    m = Manager(cfg)
    m.remove_tunnel("workstation-ssh")
    m.remove_device("workstation")
    reg = Registry.load(cfg)
    assert "workstation" not in reg.devices
    assert "workstation-ssh" not in reg.tunnels


def test_update_device_partial(cfg):
    m = Manager(cfg)
    m.update_device("mobile-node", {"description": "改过的描述"})
    reg = Registry.load(cfg)
    assert reg.devices["mobile-node"].description == "改过的描述"
    assert reg.devices["mobile-node"].login_user == "demo-mobile"   # 未动


def test_update_tunnel_merges_connection_profile(cfg):
    m = Manager(cfg)
    m.update_tunnel("workstation-ssh", {"connection_profile": {"port": 2299}})
    reg = Registry.load(cfg)
    p = reg.tunnels["workstation-ssh"].connection_profile
    assert p["port"] == 2299
    assert p["user"] == "demo-user"       # 其余字段保留


def test_update_missing_raises_not_found(cfg):
    m = Manager(cfg)
    with pytest.raises(NotFound):
        m.update_device("nope", {"name": "x"})


def test_save_is_atomic_and_backs_up(cfg):
    m = Manager(cfg)
    original = cfg.read_text(encoding="utf-8")
    m.update_device("control-node", {"description": "changed"})
    bak = cfg.with_suffix(cfg.suffix + ".bak")
    assert bak.exists() and bak.read_text(encoding="utf-8") == original
    # 没有残留 tmp 文件
    assert not list(cfg.parent.glob("*.tmp"))


def test_invalid_patch_does_not_corrupt_file(cfg):
    """写入前会先校验；不合法就抛错，原文件保持不变。"""
    m = Manager(cfg)
    before = cfg.read_text(encoding="utf-8")
    with pytest.raises(ConfigError):
        m.update_tunnel("workstation-ssh", {"target": "ghost"})
    assert cfg.read_text(encoding="utf-8") == before


def test_dependency_cycle_rejected_on_add(cfg):
    m = Manager(cfg)
    m.add_device({"device_id": "a", "name": "A", "platform": "linux"})
    m.add_tunnel({"tunnel_id": "a1", "name": "A1", "type": "cloudflare",
                  "source": "public", "target": "a", "connection_profile": {}})
    m.add_tunnel({"tunnel_id": "a2", "name": "A2", "type": "cloudflare",
                  "source": "public", "target": "a", "connection_profile": {}})
    m.update_tunnel("a1", {"connection_profile": {"probe_dependencies": {"connector": "a2"}}})
    with pytest.raises(ConfigError):
        m.update_tunnel("a2", {"connection_profile": {"probe_dependencies": {"connector": "a1"}}})


def test_removing_tunnel_used_as_dependency_rejected(cfg):
    m = Manager(cfg)
    with pytest.raises(ConfigError):
        m.remove_tunnel("edge-ssh")      # cf-edge 的 connector 依赖它
