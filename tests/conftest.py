"""Isolate tests from local deployment state and external HTTP."""
import urllib.request

import pytest
from tunnel_manager.manage import Manager


@pytest.fixture(autouse=True)
def _isolate_external_io(tmp_path, monkeypatch):
    def offline(*args, **kwargs):
        raise AssertionError("External HTTP calls must be mocked")

    monkeypatch.setattr(Manager, "AUDIT_PATH", tmp_path / "audit.jsonl")
    monkeypatch.setattr(urllib.request, "urlopen", offline)
