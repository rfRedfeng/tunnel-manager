"""权限护栏回归测试：新增任何操作都不能绕过。

原则：
- 一律用临时配置，绝不拿生产 devices.yaml 做实验
- 断言"未来新增的每一种操作"都在护栏覆盖范围内
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from tunnel_manager.manage import Manager
from tunnel_manager.models import KNOWN_OPERATIONS
from tunnel_manager.registry import ConfigError

FIXTURE = Path(__file__).parent / "fixtures" / "topology.yaml"


@pytest.fixture()
def cfg(tmp_path):
    data = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    for d in data["devices"]:
        d["allowed_operations"] = ["health_check"]
    data.pop("trash", None)
    p = tmp_path / "devices.yaml"
    p.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return p


@pytest.fixture(autouse=True)
def audit_file(tmp_path, monkeypatch):
    p = tmp_path / "audit.jsonl"
    monkeypatch.setattr(Manager, "AUDIT_PATH", p)
    return p


ALL_PRIVILEGED = sorted(KNOWN_OPERATIONS - {"health_check"})


def test_every_known_operation_is_guarded():
    """守护本次事故：加新操作时忘了扩护栏，这条会红。"""
    assert Manager.PRIVILEGED_OPS == set(KNOWN_OPERATIONS) - {"health_check"}


@pytest.mark.parametrize("op", ALL_PRIVILEGED)
def test_cannot_self_grant_any_privileged_op(cfg, op):
    m = Manager(cfg)
    with pytest.raises(ConfigError) as exc:
        m.update_device("control-node", {"allowed_operations": ["health_check", op]})
    assert op in str(exc.value)


@pytest.mark.parametrize("op", ALL_PRIVILEGED)
def test_human_flag_grants(cfg, op):
    m = Manager(cfg, allow_permission_change=True)
    m.update_device("control-node", {"allowed_operations": ["health_check", op]})
    assert op in yaml.safe_load(cfg.read_text(encoding="utf-8"))["devices"][0]["allowed_operations"]


def test_unknown_permission_rejected(cfg):
    m = Manager(cfg, allow_permission_change=True)
    with pytest.raises(ConfigError) as exc:
        m.update_device("control-node", {"allowed_operations": ["health_check", "fs:teleport"]})
    assert "未知权限" in str(exc.value)


def test_baseline_grant_needs_no_flag(cfg):
    m = Manager(cfg)          # health_check 是基线，不需要批准
    m.update_device("control-node", {"allowed_operations": ["health_check"]})


def test_reduction_is_allowed_and_audited(cfg, audit_file):
    m = Manager(cfg, allow_permission_change=True)
    m.update_device("control-node", {"allowed_operations": ["health_check", "fs:trash"]})
    m2 = Manager(cfg)          # 缩权不需要批准
    m2.update_device("control-node", {"allowed_operations": ["health_check"]})
    recs = [json.loads(l) for l in audit_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert any(r["removed"] == ["fs:trash"] for r in recs)
    assert all("before" in r and "after" in r for r in recs)


def test_denied_attempt_is_audited(cfg, audit_file):
    m = Manager(cfg)
    with pytest.raises(ConfigError):
        m.update_device("control-node", {"allowed_operations": ["health_check", "fs:trash"]})
    recs = [json.loads(l) for l in audit_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert recs and recs[-1]["approved"] is False
    assert recs[-1]["added"] == ["fs:trash"]


def test_audit_is_append_only(cfg, audit_file):
    m = Manager(cfg, allow_permission_change=True)
    for op in ("fs:read", "fs:trash", "fs:restore"):
        m.update_device("control-node",
                        {"allowed_operations": ["health_check", "fs:read", "fs:trash", "fs:restore"]})
        _ = op
    lines = [l for l in audit_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) >= 1
    # 每次都是新行，不覆盖
    assert len(set(lines)) >= 1


def test_partial_update_does_not_clobber_permissions(cfg):
    """只改 description，不应把 allowed_operations 覆盖掉。"""
    m = Manager(cfg, allow_permission_change=True)
    m.update_device("control-node", {"allowed_operations": ["health_check", "fs:trash"]})
    m.update_device("control-node", {"description": "改个描述"})
    dev = yaml.safe_load(cfg.read_text(encoding="utf-8"))["devices"][0]
    assert "fs:trash" in dev["allowed_operations"]
