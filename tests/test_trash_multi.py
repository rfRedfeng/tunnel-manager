"""SafeFS round trips run against local files created by each test."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from tunnel_manager.registry import Registry
from tunnel_manager.trash import REMOTE_TRASH_REL, Runner, TrashConfig, TrashError, TrashManager

FIXTURE = Path(__file__).parent / "fixtures" / "topology.yaml"


@pytest.fixture()
def reg() -> Registry:
    return Registry.load(FIXTURE)


@pytest.fixture()
def tm(reg, tmp_path, monkeypatch):
    def run_local(self, device_id, script):
        assert device_id == "control-node"
        return original(self, device_id, script.replace(f"$HOME/{REMOTE_TRASH_REL}", str(trash)))

    trash = tmp_path / "device-trash"
    original = Runner.run
    monkeypatch.setattr(Runner, "run", run_local)
    return TrashManager(reg, TrashConfig(max_size_gb=0.5),
                        index_dir=tmp_path / "index")


@pytest.fixture()
def work(tmp_path):
    base = tmp_path / "work"
    base.mkdir(parents=True)
    return base


def test_remove_and_restore_file(tm, work):
    f = work / "example's note.txt"
    f.write_text("hello", encoding="utf-8")
    out = tm.remove("control-node", str(f))
    assert out["ok"] and not f.exists()
    assert out["size_bytes"] == 5
    again = tm.restore(out["id"])
    assert again["ok"] and f.read_text(encoding="utf-8") == "hello"


def test_operation_id_must_be_a_single_identifier(tm, work):
    f = work / "a.txt"
    f.write_text("hello", encoding="utf-8")
    with pytest.raises(TrashError) as exc:
        tm.remove("control-node", str(f), operation_id="bad/segment")
    assert exc.value.code == "invalid_operation_id"
    assert f.read_text(encoding="utf-8") == "hello"


def test_directory_requires_recursive(tm, work):
    d = work / "dir"
    d.mkdir()
    with pytest.raises(TrashError) as exc:
        tm.remove("control-node", str(d))
    assert exc.value.code == "recursive_required"


def test_directory_restore(tm, work):
    d = work / "dir"
    (d / "sub").mkdir(parents=True)
    (d / "sub" / "x.txt").write_text("deep", encoding="utf-8")
    out = tm.remove("control-node", str(d), recursive=True)
    tm.restore(out["id"])
    assert (d / "sub" / "x.txt").read_text(encoding="utf-8") == "deep"


def test_protected_paths(tm):
    for path in ("/etc/passwd", "/usr/bin/env", "/proc/stat"):
        with pytest.raises(TrashError) as exc:
            tm.remove("control-node", path)
        assert exc.value.code == "protected_path"


def test_path_traversal_rejected(tm, work):
    with pytest.raises(TrashError) as exc:
        tm.remove("control-node", str(work / ".." / ".." / "etc" / "hostname"))
    assert exc.value.code == "path_rejected"


def test_home_itself_rejected(tm):
    with pytest.raises(TrashError) as exc:
        tm.remove("control-node", "~")
    assert exc.value.code == "path_rejected"


def test_symlink_refused(tm, work):
    target = work / "real.txt"
    target.write_text("x", encoding="utf-8")
    link = work / "link.txt"
    link.symlink_to(target)
    with pytest.raises(TrashError) as exc:
        tm.remove("control-node", str(link))
    assert exc.value.code == "symlink_refused"
    assert target.exists()          # 指向的文件没被动


def test_duplicate_operation_id(tm, work):
    f = work / "d.txt"
    f.write_text("v1", encoding="utf-8")
    first = tm.remove("control-node", str(f), operation_id="op-test-1")
    f.write_text("v2", encoding="utf-8")
    second = tm.remove("control-node", str(f), operation_id="op-test-1")
    assert second.get("duplicate") is True
    assert f.read_text(encoding="utf-8") == "v2"     # 第二次没动文件


def test_capacity_refusal_keeps_file(tm, work):
    big = work / "big.bin"
    big.write_bytes(b"0" * (600 * 1024))             # 600KB > 0.5GB? 不，需要更小上限
    tm.config.max_size_gb = 0.0001                   # ≈100KB
    with pytest.raises(TrashError) as exc:
        tm.remove("control-node", str(big))
    assert exc.value.code == "capacity_exceeded"
    assert big.exists()


def test_restore_refuses_existing_target(tm, work):
    f = work / "x.txt"
    f.write_text("orig", encoding="utf-8")
    out = tm.remove("control-node", str(f))
    f.write_text("new", encoding="utf-8")
    with pytest.raises(TrashError) as exc:
        tm.restore(out["id"])
    assert exc.value.code == "target_exists"
    assert f.read_text(encoding="utf-8") == "new"


def test_cleanup_preview_is_readonly(tm, work):
    f = work / "e.txt"
    f.write_text("x", encoding="utf-8")
    out = tm.remove("control-node", str(f))
    preview = tm.cleanup_preview()
    assert preview["dry_run"] is True
    assert preview["purge_implemented"] is False
    assert preview["auto_purge_enabled"] is False
    # 预览之后文件仍在回收站
    entries = {e["id"]: e for e in tm.list()}
    assert entries[out["id"]]["status"] == "in_trash"


def test_reconcile_reports_state(tm, work):
    f = work / "r.txt"
    f.write_text("x", encoding="utf-8")
    out = tm.remove("control-node", str(f))
    res = tm.reconcile("control-node")
    states = {e["id"]: e["state"] for e in res["entries"]}
    assert states[out["id"]] == "in_trash"


def test_stats_shape(tm, work):
    f = work / "s.txt"
    f.write_text("abc", encoding="utf-8")
    tm.remove("control-node", str(f))
    st = tm.stats()
    assert st["total_entries"] >= 1
    assert st["config"]["auto_purge_expired"] is False
    dev = [d for d in st["devices"] if d["device_id"] == "control-node"][0]
    assert dev["entries"] >= 1


def test_permission_denied_without_op(reg, tmp_path):
    """临时改内存里的设备权限，验证执行层拦截（不写配置文件）。"""
    dev = reg.devices["workstation"]
    original = list(dev.allowed_operations)
    dev.allowed_operations = ["health_check"]
    try:
        mgr = TrashManager(reg, TrashConfig(), index_dir=tmp_path / "i2")
        with pytest.raises(TrashError) as exc:
            mgr.remove("workstation", "~/tm-fs-test/x.txt")
        assert exc.value.code == "permission_denied"
    finally:
        dev.allowed_operations = original
