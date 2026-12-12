"""加固项测试：命令边界、权限护栏、反向隧道一致性。"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tunnel_manager.executor import CommandRejected, is_allowed_command, validate_command
from tunnel_manager.manage import Manager
from tunnel_manager.registry import ConfigError, Registry

FIXTURE = Path(__file__).parent / "fixtures" / "topology.yaml"


@pytest.mark.parametrize("cmd", [
    "cat /proc/../../etc/shadow",      # 穿越
    "cat /etc/shadow",                 # 不在允许根
    "cat /proc/self/environ",
])
def test_path_traversal_rejected(cmd):
    with pytest.raises(CommandRejected):
        validate_command(cmd)


@pytest.mark.parametrize("cmd", [
    "systemctl restart nginx",         # 非只读子命令
    "systemctl is-active nginx extra",  # 参数过多
    "systemctl is-active ../../bin/sh",  # 非法 unit 名
    "ls -la --color /",
    "cat /proc/stat /etc/passwd",
    "hostname -f",
])
def test_command_boundaries(cmd):
    assert not is_allowed_command(cmd)


@pytest.mark.parametrize("cmd", [
    "hostname", "whoami", "uname -a", "df -h",
    "cat /proc/stat", "cat /proc/meminfo",
    "cat /etc/os-release", "ls /", "ls -l /var",
    "systemctl is-active nginx", "docker ps", "ip addr", "ss -lnt",
])
def test_allowed_still_works(cmd):
    assert is_allowed_command(cmd)


def test_too_long_command():
    assert not is_allowed_command("hostname " + "a" * 300)


# ── 权限护栏 ────────────────────────────────────────────
@pytest.fixture()
def cfg(tmp_path):
    """临时配置：所有设备只留 health_check，模拟"尚未授权"。"""
    import yaml
    dst = tmp_path / "d.yaml"
    data = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    for d in data["devices"]:
        d["allowed_operations"] = ["health_check"]
    dst.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return dst


def test_agent_cannot_self_grant_execute(cfg):
    m = Manager(cfg)          # 未加 --allow-permission-change
    with pytest.raises(ConfigError) as exc:
        m.update_device("workstation", {"allowed_operations": ["health_check", "execute:readonly"]})
    assert "拒绝自行扩大权限" in str(exc.value)


def test_human_can_grant_with_flag(cfg):
    m = Manager(cfg, allow_permission_change=True)
    m.update_device("workstation", {"allowed_operations": ["health_check", "execute:readonly"]})
    reg = Registry.load(cfg)
    assert "execute:readonly" in reg.devices["workstation"].allowed_operations


def test_reducing_permissions_is_allowed(cfg):
    """缩权不需要额外授权。"""
    m = Manager(cfg)
    m.update_device("workstation", {"allowed_operations": ["health_check"]})
    assert Registry.load(cfg).devices["workstation"].allowed_operations == ["health_check"]


def test_health_check_grant_not_blocked(tmp_path):
    dst = tmp_path / "d.yaml"
    shutil.copy(FIXTURE, dst)
    m = Manager(dst)
    m.add_device({"device_id": "plain", "name": "P", "platform": "linux",
                  "allowed_operations": ["health_check"]})   # 基线能力，不触发护栏
    assert "plain" in Registry.load(dst).devices


# ── 反向隧道一致性 ──────────────────────────────────────
@pytest.mark.parametrize("field,value", [
    ("initiator", "local"),
    ("recovery_owner", "local"),
    ("controllable", True),
])
def test_reverse_tunnel_must_be_consistent(tmp_path, field, value):
    dst = tmp_path / "d.yaml"
    shutil.copy(FIXTURE, dst)
    m = Manager(dst)
    with pytest.raises(ConfigError):
        m.update_tunnel("workstation-ssh", {field: value})
