"""Read-only MCP over stdio. Only the launcher selects the inventory and cache."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from pydantic import BaseModel, Field, FiniteFloat, OnErrorOmit, ValidationError, field_validator

from . import __version__, api
from .models import ErrorCode, Status
from .registry import Registry


# Whitelist fields at every level. Cache files may include private diagnostics
# and samples from devices that are no longer in the selected inventory.
class _TunnelSample(BaseModel):
    status: Status = Status.UNKNOWN
    checked_at: datetime | None = None
    duration_ms: int | None = None
    error: ErrorCode | None = None

    @field_validator("checked_at", mode="before")
    @classmethod
    def empty_timestamp(cls, value):
        return None if value == "" else value


class _CPU(BaseModel):
    logical_cores: int | None = None
    usage_percent: FiniteFloat | None = None
    per_core_percent: list[FiniteFloat | None] | None = None


class _Memory(BaseModel):
    total_bytes: int | None = None
    available_bytes: int | None = None
    used_bytes: int | None = None
    usage_percent: FiniteFloat | None = None


class _Metrics(BaseModel):
    cpu: _CPU | None = None
    memory: _Memory | None = None
    load: list[FiniteFloat] | None = None


class _DeviceSample(BaseModel):
    collection_status: Literal["ok", "unavailable"]
    sampled_at: datetime | None = None
    stale: bool = False
    metrics: _Metrics | None = None
    error: ErrorCode | Literal["timeout", "no_healthy_tunnel", "no_tunnel"] | None = None

    @field_validator("error", mode="wrap")
    @classmethod
    def redact_error_text(cls, value, handler):
        try:
            return handler(value)
        except ValidationError:
            # Some collection failures carry free-form exception text.
            return ErrorCode.UNKNOWN


class _Event(BaseModel):
    ts: datetime
    event: Literal["down", "recovered"]
    tunnel_id: str
    previous: Status = Field(alias="from")
    to: Status


class _Cache(BaseModel):
    updated_at: datetime | None = None
    interval_seconds: FiniteFloat | None = Field(default=None, gt=0)
    tunnels: dict[str, OnErrorOmit[_TunnelSample]] = Field(default_factory=dict)
    devices: dict[str, _DeviceSample] = Field(default_factory=dict)
    events: list[OnErrorOmit[_Event]] = Field(default_factory=list)


def _read_snapshot(registry: Registry, path: Path) -> dict[str, Any]:
    try:
        cache = _Cache.model_validate(api.load_monitor(path))
    except ValidationError:
        # Keep topology usable during a malformed or incomplete cache write.
        cache = _Cache()

    updated = cache.updated_at.isoformat() if cache.updated_at else None
    freshness = api.monitor_freshness({
        "updated_at": updated, "interval_seconds": cache.interval_seconds,
    })
    freshness.pop("pid")
    tunnels = {}
    for tid, tunnel in registry.tunnels.items():
        sample = cache.tunnels.get(tid)
        if not tunnel.enabled:
            sample = _TunnelSample(status=Status.DISABLED)
        elif sample is None:
            sample = _TunnelSample()
        tunnels[tid] = {**sample.model_dump(mode="json"), "recovery_owner": tunnel.recovery_owner}

    devices = {
        did: sample.model_dump(mode="json")
        for did, sample in cache.devices.items() if did in registry.devices
    }
    events = [
        event.model_dump(mode="json", by_alias=True)
        for event in cache.events if event.tunnel_id in registry.tunnels
    ]
    infrastructure = api.judge_infrastructure(tunnels, devices)
    overall = "ok" if infrastructure["ok"] else "degraded"
    return {
        "schema_version": api.SCHEMA_VERSION,
        "snapshot_id": api.snapshot_id_of(updated, tunnels, devices),
        "generated_at": api.now_iso(),
        "monitor_updated_at": updated,
        "monitor_age_seconds": freshness["age_seconds"],
        "collection_interval_seconds": cache.interval_seconds,
        "stale": freshness["stale"],
        "monitor_status": freshness,
        "infrastructure_status": infrastructure,
        "status": {"overall": "unknown" if freshness["stale"] else overall},
        "tunnels": tunnels,
        "devices": devices,
        "events": events[-50:],
    }


def _tool(name: str, description: str, **properties: dict) -> types.Tool:
    return types.Tool(
        name=name, description=description,
        inputSchema={"type": "object", "properties": properties, "additionalProperties": False},
        annotations=types.ToolAnnotations(
            readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
        ),
    )


def create_server(registry: Registry, monitor_path: Path) -> Server:
    server = Server("tunnel-manager", version=__version__)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            _tool("get_tunnel_status", "Read last monitored tunnel states. Check stale before use. "
                  "Omit tunnel_id for all registered tunnels. No active probing.",
                  tunnel_id={"type": "string", "minLength": 1}),
            _tool("get_topology", "List registered devices, tunnels and services without endpoints."),
            _tool("get_monitor_snapshot", "Read cached tunnel states, device metrics, freshness "
                  "and up to 50 recent events. No new collection."),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "get_topology":
            topology = api.build_topology(registry)
            for service in topology["services"]:
                service.pop("endpoint", None)
            return topology
        if name == "get_monitor_snapshot":
            return _read_snapshot(registry, monitor_path)
        if name != "get_tunnel_status":
            raise ValueError("Unknown tool")

        tunnel_id = arguments.get("tunnel_id")
        if tunnel_id is not None and tunnel_id not in registry.tunnels:
            raise ValueError("Unknown tunnel_id. Use get_topology to list registered tunnels.")
        snapshot = _read_snapshot(registry, monitor_path)
        tunnels = snapshot["tunnels"]
        if tunnel_id is not None:
            tunnels = {tunnel_id: tunnels[tunnel_id]}
        return {
            "schema_version": snapshot["schema_version"],
            "snapshot_id": snapshot["snapshot_id"],
            "monitor_updated_at": snapshot["monitor_updated_at"],
            "stale": snapshot["stale"],
            "tunnels": tunnels,
        }

    return server


async def _run_stdio(server: Server) -> None:
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def serve(registry: Registry, monitor_path: Path) -> None:
    asyncio.run(_run_stdio(create_server(registry, monitor_path)))
