"""适配器与状态测试：全部用 mock，不触碰任何真实设备。"""
from __future__ import annotations

import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tunnel_manager.adapters.cloudflare import CloudflareAdapter
from tunnel_manager.adapters.ssh import SshAdapter
from tunnel_manager.health import check_all
from tunnel_manager.models import CheckResult, Device, ErrorCode, Operation, Probe, Status, Tunnel
from tunnel_manager.registry import Registry
from tunnel_manager.state import StateStore

CONFIG = Path(__file__).parent / "fixtures" / "topology.yaml"


def mk_tunnel(**kw) -> Tunnel:
    base = dict(tunnel_id="t", name="T", type="ssh", source="a", target="b",
                initiator="local", recovery_owner="local", controllable=True,
                connection_profile={"host": "127.0.0.1", "port": 22, "user": "u",
                                    "command": "hostname", "timeout_seconds": 1})
    base.update(kw)
    return Tunnel(**base)


def mk_device(**kw) -> Device:
    base = dict(device_id="d", name="D", platform="linux",
                allowed_operations=[Operation.HEALTH_CHECK.value])
    base.update(kw)
    return Device(**base)


class DummySock:
    """socket.create_connection 的替身：只需要支持 with 语法。"""
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ── SSH：三类错误必须区分开 ──────────────────────────────
def test_ssh_timeout(monkeypatch):
    def boom(*a, **k):
        raise socket.timeout()
    monkeypatch.setattr(socket, "create_connection", boom)
    r = SshAdapter().check(mk_tunnel(), mk_device())
    assert r.status == Status.UNAVAILABLE
    assert r.error == ErrorCode.CONNECTION_TIMEOUT
    assert r.probes[0].name == "tcp"


def test_ssh_refused(monkeypatch):
    def boom(*a, **k):
        raise ConnectionRefusedError()
    monkeypatch.setattr(socket, "create_connection", boom)
    r = SshAdapter().check(mk_tunnel(), mk_device())
    assert r.error == ErrorCode.CONNECTION_REFUSED


def test_ssh_auth_failed(monkeypatch):
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: DummySock())
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=255, stdout="", stderr="u@h: Permission denied (publickey)."))
    r = SshAdapter().check(mk_tunnel(), mk_device())
    assert r.status == Status.UNAVAILABLE
    assert r.error == ErrorCode.AUTHENTICATION_FAILED


def test_ssh_host_key_mismatch(monkeypatch):
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: DummySock())
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=255, stdout="", stderr="Host key verification failed."))
    r = SshAdapter().check(mk_tunnel(), mk_device())
    assert r.error == ErrorCode.HOST_KEY_MISMATCH


def test_ssh_unknown_255_is_not_guessed(monkeypatch):
    """255 但看不出原因 → unknown，不能猜成认证失败。"""
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: DummySock())
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=255, stdout="", stderr="some weird failure"))
    r = SshAdapter().check(mk_tunnel(), mk_device())
    assert r.status == Status.UNKNOWN
    assert r.error == ErrorCode.UNKNOWN


def test_ssh_healthy(monkeypatch):
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: DummySock())
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout="host-1\n", stderr=""))
    r = SshAdapter().check(mk_tunnel(), mk_device())
    assert r.status == Status.HEALTHY
    assert [p.name for p in r.probes] == ["tcp", "auth", "exec"]


# ── 权限：执行层强制，不靠配置自觉 ──────────────────────
def test_permission_blocks_before_connecting(monkeypatch):
    called = {"n": 0}
    def spy(*a, **k):
        called["n"] += 1
        raise AssertionError("未授权时不应发起任何连接")
    monkeypatch.setattr(socket, "create_connection", spy)
    r = SshAdapter().check(mk_tunnel(), mk_device(allowed_operations=[]))
    assert r.error == ErrorCode.OPERATION_NOT_ALLOWED
    assert called["n"] == 0


# ── 检测依赖：依赖挂了只能记 unknown ─────────────────────
def test_cloudflare_dependency_unavailable_keeps_public_probe(monkeypatch):
    t = mk_tunnel(tunnel_id="cf", type="cloudflare", connection_profile={
        "connector_on": "ssh", "connector_pattern": "cloudflared",
        "probe_dependencies": {"connector": "dep"},
        "ssh_profile": {"host": "127.0.0.1"},
        "public_url": "https://example.invalid/", "timeout_seconds": 1,
    })
    # 公网探测成功
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: SimpleNamespace(status=200))
    r = CloudflareAdapter().check(t, mk_device(), {"dep": Status.UNAVAILABLE})
    conn = next(p for p in r.probes if p.name == "connector")
    pub = next(p for p in r.probes if p.name == "public")
    assert conn.ok is None and conn.error == ErrorCode.DEPENDENCY_UNAVAILABLE
    assert pub.ok is True
    # 依赖失败不能判成服务不可用
    assert r.status == Status.UNKNOWN
    assert r.error == ErrorCode.DEPENDENCY_UNAVAILABLE


def test_cloudflare_all_ok(monkeypatch):
    t = mk_tunnel(tunnel_id="cf", type="cloudflare", connection_profile={
        "connector_on": "local", "connector_pattern": "python",
        "public_url": "https://example.invalid/", "timeout_seconds": 1,
    })
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: SimpleNamespace(status=200))
    monkeypatch.setattr(CloudflareAdapter, "_connector_alive", lambda self, *a, **k: True)
    r = CloudflareAdapter().check(t, mk_device())
    assert r.status == Status.HEALTHY


# ── 故障隔离 ────────────────────────────────────────────
def test_one_failure_does_not_stop_others(monkeypatch):
    reg = Registry.load(CONFIG)
    calls = {"n": 0}
    def fake_create_connection(addr, timeout=None):
        calls["n"] += 1
        if addr[1] == 2223:      # 让手机通道超时
            raise socket.timeout()
        return SimpleNamespace()
    monkeypatch.setattr(socket, "create_connection", fake_create_connection)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout="ok", stderr=""))
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: SimpleNamespace(status=200))
    results = check_all(reg)
    assert len(results) == len(reg.tunnels)
    phone = next(r for r in results if r.tunnel_id == "mobile-ssh")
    assert phone.status == Status.UNAVAILABLE
    assert any(r.status == Status.HEALTHY for r in results)


# ── 状态存储 ────────────────────────────────────────────
def test_state_tracks_success_and_failures(tmp_path):
    store = StateStore(tmp_path / "s.json")
    ok = CheckResult("t", Status.HEALTHY, checked_at="2026-12-08T10:00:00+08:00")
    ok = store.update(ok)
    assert ok.last_success_at == "2026-12-08T10:00:00+08:00"
    assert ok.status_changed_at == ok.checked_at

    bad = CheckResult("t", Status.UNAVAILABLE, checked_at="2026-12-08T10:05:00+08:00")
    bad = store.update(bad)
    assert bad.last_success_at == "2026-12-08T10:00:00+08:00"   # 保留最后成功
    assert bad.consecutive_failures == 1
    assert bad.status_changed_at == "2026-12-08T10:05:00+08:00"  # 状态变了

    bad2 = store.update(CheckResult("t", Status.UNAVAILABLE,
                                    checked_at="2026-12-08T10:10:00+08:00"))
    assert bad2.consecutive_failures == 2
    assert bad2.status_changed_at == "2026-12-08T10:05:00+08:00"  # 没变就不动


def test_state_file_survives_corruption(tmp_path):
    p = tmp_path / "s.json"
    p.write_text("{not json", encoding="utf-8")
    store = StateStore(p)          # 不应抛异常
    assert store.get("x") == {}
