"""Exercise the MCP wire protocol in a real CLI subprocess with synthetic data."""

import asyncio
import json
import sys
from datetime import datetime, timedelta

import pytest

mcp = pytest.importorskip("mcp")
from mcp.client.stdio import stdio_client


CONFIG = """
devices:
  - device_id: lab
    login_user: secret-user
tunnels:
  - tunnel_id: main
    type: ssh
    target: lab
    connection_profile: {host: secret.invalid, key: /secret-key}
  - {tunnel_id: paused, type: local, target: lab, enabled: false}
services:
  - {service_id: web, device_id: lab, tunnel_id: main, kind: http, endpoint: 'https://secret.invalid'}
"""


def test_mcp_stdio(tmp_path):
    config = tmp_path / "inventory.yaml"
    config.write_text(CONFIG, encoding="utf-8")
    state = tmp_path / "monitor.json"
    params = mcp.StdioServerParameters(
        command=sys.executable,
        args=["-m", "tunnel_manager.cli", "--config", str(config), "mcp", "serve",
              "--monitor-state", str(state)],
    )

    async def check():
        async with stdio_client(params) as streams, mcp.ClientSession(*streams) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert {t.name for t in tools} == {
                "get_tunnel_status", "get_topology", "get_monitor_snapshot",
            }
            assert all(t.annotations.readOnlyHint and not t.annotations.destructiveHint for t in tools)

            async def query(tool, **args):
                result = await session.call_tool(tool, args)
                assert not result.isError, result.content
                assert result.structuredContent == json.loads(result.content[0].text)
                assert "secret" not in result.content[0].text
                return result.structuredContent

            topology = await query("get_topology")
            assert topology["nodes"][0]["id"] == "lab"
            assert topology["edges"][0]["target"] == "lab"
            assert topology["services"][0]["id"] == "web"
            assert "endpoint" not in topology["services"][0]
            status = await query("get_tunnel_status")
            assert status["stale"] and status["tunnels"]["main"]["status"] == "unknown"
            assert status["tunnels"]["paused"]["status"] == "disabled"
            assert not state.exists()

            now = datetime.now().astimezone()
            data = {
                "updated_at": now.isoformat(), "interval_seconds": 15, "monitor_pid": 1234,
                "tunnels": {
                    "main": {"status": "healthy", "probes": ["secret"]},
                    "secret-retired": {"status": "unavailable"},
                },
                "devices": {
                    "lab": {"collection_status": "ok", "_raw_cpu": "secret",
                            "metrics": {"cpu": {"usage_percent": 25, "debug": "secret"}}},
                    "secret-retired": {"collection_status": "unavailable"},
                },
                "events": [
                    {"ts": now.isoformat(), "event": "recovered", "tunnel_id": tid,
                     "from": "unavailable", "to": "healthy", "detail": "secret"}
                    for tid in ("main", "secret-retired")
                ],
            }
            state.write_text(json.dumps(data), encoding="utf-8")
            snapshot = await query("get_monitor_snapshot")
            assert not snapshot["stale"]
            assert "pid" not in snapshot["monitor_status"]
            assert snapshot["devices"]["lab"]["metrics"]["cpu"]["usage_percent"] == 25
            assert [e["event"] for e in snapshot["events"]] == ["recovered"]
            status = await query("get_tunnel_status", tunnel_id="main")
            assert list(status["tunnels"]) == ["main"]
            assert status["tunnels"]["main"]["status"] == "healthy"
            assert status["snapshot_id"] == snapshot["snapshot_id"]

            data["updated_at"] = (now - timedelta(hours=1)).isoformat()
            state.write_text(json.dumps(data), encoding="utf-8")
            old = await query("get_monitor_snapshot")
            assert old["stale"] and old["status"]["overall"] == "unknown"
            assert old["tunnels"]["main"]["status"] == "healthy"
            assert (await session.call_tool("get_tunnel_status", {"tunnel_id": "missing"})).isError
            assert (await session.call_tool("get_monitor_snapshot", {"path": str(config)})).isError
            assert (await session.call_tool("execute", {})).isError
            assert state.read_text(encoding="utf-8") == json.dumps(data)

            for invalid in ("{", "[]", '{"tunnels": null}'):
                state.write_text(invalid, encoding="utf-8")
                assert (await query("get_monitor_snapshot"))["stale"]
                assert state.read_text(encoding="utf-8") == invalid

    asyncio.run(asyncio.wait_for(check(), timeout=20))
    assert config.read_text(encoding="utf-8") == CONFIG
    assert set(tmp_path.iterdir()) == {config, state}
