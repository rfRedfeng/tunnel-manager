"""Executor 测试：权限、白名单、注入、超时、结构化返回。"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tunnel_manager.executor import execute, is_allowed_command, pick_tunnel
from tunnel_manager.models import Operation
from tunnel_manager.registry import Registry

FIXTURE = Path(__file__).parent / "fixtures" / "topology.yaml"


@pytest.fixture()
def reg() -> Registry:
    return Registry.load(FIXTURE)


# ── 白名单 ──────────────────────────────────────────────
@pytest.mark.parametrize("cmd", ["hostname", "whoami", "uname -a", "df -h",
                                 "cat /proc/stat", "systemctl is-active nginx"])
def test_allowed_commands(cmd):
    assert is_allowed_command(cmd)


@pytest.mark.parametrize("cmd", ["rm -rf /", "hostname; id", "cat /etc/shadow",
                                 "echo $(whoami)", "ls | grep x", "curl http://x"])
def test_blocked_commands(cmd):
    assert not is_allowed_command(cmd)


# ── 执行结果 ────────────────────────────────────────────
def test_unknown_device(reg):
    r = execute(reg, "ghost", "hostname")
    assert r["success"] is False and r["error"] == "device_not_found"


def test_permission_denied(tmp_path):
    import yaml
    cfg = tmp_path / "d.yaml"
    data = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    for d in data["devices"]:
        if d["device_id"] == "control-node":
            d["allowed_operations"] = ["health_check"]
    cfg.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    reg = Registry.load(cfg)
    r = execute(reg, "control-node", "hostname")
    assert r["error"] == "permission_denied"
    assert "execute:readonly" in r["stderr"]


def test_command_not_allowed(reg):
    r = execute(reg, "workstation", "rm -rf /tmp/x")
    assert r["error"] == "command_not_allowed"
    assert r["tunnel_id"] is None


def test_no_tunnel(tmp_path):
    cfg = tmp_path / "d.yaml"
    cfg.write_text("""
devices:
  - {device_id: lonely, name: L, platform: linux, allowed_operations: ["health_check", "execute:readonly"]}
tunnels: []
services: []
""", encoding="utf-8")
    reg = Registry.load(cfg)
    r = execute(reg, "lonely", "hostname")
    assert r["error"] == "no_tunnel"


def test_local_execution(reg):
    r = execute(reg, "control-node", "hostname")
    assert r["success"] is True
    assert r["exit_code"] == 0
    assert r["tunnel_id"] == "local-main"
    assert r["stdout"].strip()


def test_ssh_success(monkeypatch, reg):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout="demo-user\n", stderr=""))
    r = execute(reg, "workstation", "hostname")
    assert r["success"] is True
    assert r["tunnel_id"] == "workstation-ssh"
    assert r["recovery_owner"] == "target"       # 反向隧道信息一并返回
    assert r["controllable"] is False


def test_ssh_auth_failure(monkeypatch, reg):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=255, stdout="", stderr="Permission denied (publickey)."))
    r = execute(reg, "workstation", "hostname")
    assert r["success"] is False
    assert r["error"] == "authentication_failed"


def test_ssh_timeout(monkeypatch, reg):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="ssh", timeout=1)
    monkeypatch.setattr(subprocess, "run", boom)
    r = execute(reg, "workstation", "hostname")
    assert r["error"] == "timeout"
    assert r["exit_code"] is None


def test_structured_keys_always_present(reg):
    r = execute(reg, "workstation", "rm -rf /")
    for key in ("device_id", "tunnel_id", "success", "exit_code", "stdout",
                "stderr", "duration_ms", "error"):
        assert key in r


def test_pick_tunnel_prefers_local(reg):
    assert pick_tunnel(reg, "control-node").type == "local"
