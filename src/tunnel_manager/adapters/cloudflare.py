"""Cloudflare Tunnel 适配器。

两项独立证据，互不牵连：
- connector：connector 所在机器上的 cloudflared 是否在跑
- public：指定公网域名是否真的返回 HTTP

检测依赖（probe_dependencies.connector = edge-ssh）只作用于 connector 一项：
依赖不可用时 connector 记 unknown，**公网探测照常执行**，且不得据此判定服务不可用。
"""
from __future__ import annotations

import os
import subprocess
import urllib.error
import urllib.request
from time import monotonic

from ..models import CheckResult, Device, ErrorCode, Probe, Status, Tunnel
from .base import Adapter


class CloudflareAdapter(Adapter):
    name = "cloudflare"

    def check(self, tunnel: Tunnel, device: Device | None,
              dep_status: dict[str, Status] | None = None) -> CheckResult:
        started = monotonic()
        p = tunnel.connection_profile
        dep_status = dep_status or {}
        probes: list[Probe] = []

        # ── 证据 1：connector ──
        deps = p.get("probe_dependencies") or {}
        dep_id = deps.get("connector")
        if dep_id:
            st = dep_status.get(dep_id, Status.UNKNOWN)
            if st != Status.HEALTHY:
                probes.append(Probe("connector", None,
                                    {"depends_on": dep_id, "dependency_status": st.value},
                                    ErrorCode.DEPENDENCY_UNAVAILABLE,
                                    note=f"依赖通道 {dep_id} 当前 {st.value}，无法确认 connector 状态"))
            else:
                probes.append(self._probe_connector(p))
        else:
            probes.append(self._probe_connector(p))

        # ── 证据 2：公网（不依赖任何通道）──
        probes.append(self._probe_public(p))

        # ── 汇总：证据决定状态，依赖失败不等于服务不可用 ──
        failed = [x for x in probes if x.ok is False]
        unknown = [x for x in probes if x.ok is None]

        if len(failed) == len(probes):
            return self._result(tunnel, Status.UNAVAILABLE,
                                error=ErrorCode.SERVICE_UNAVAILABLE,
                                message="connector 与公网均不可用",
                                probes=probes, started=started)
        if failed:
            return self._result(tunnel, Status.DEGRADED,
                                error=failed[0].error or ErrorCode.SERVICE_UNAVAILABLE,
                                message="部分证据异常：" + "、".join(x.name for x in failed),
                                probes=probes, started=started)
        if unknown:
            return self._result(tunnel, Status.UNKNOWN,
                                error=ErrorCode.DEPENDENCY_UNAVAILABLE,
                                message="部分证据无法确定：" + "、".join(x.name for x in unknown),
                                probes=probes, started=started)
        code = next((x.detail.get("http_code") for x in probes if x.name == "public"), None)
        return self._result(tunnel, Status.HEALTHY,
                            message=f"connector 正常，公网 {code}",
                            probes=probes, started=started)

    # ------------------------------------------------------------------
    def _probe_connector(self, p: dict) -> Probe:
        where = p.get("connector_on", "local")
        pattern = p.get("connector_pattern", "cloudflared")
        alive = self._connector_alive(where, pattern, p)
        return Probe("connector", alive,
                     {"where": where, "pattern": pattern},
                     None if alive else ErrorCode.SERVICE_UNAVAILABLE)

    def _probe_public(self, p: dict) -> Probe:
        url = p.get("public_url", "")
        if not url:
            return Probe("public", None, {"note": "未配置 public_url"}, ErrorCode.UNSUPPORTED)
        code = None
        try:
            req = urllib.request.Request(url, method="HEAD",
                                         headers={"User-Agent": "tunnel-manager/0.1"})
            resp = urllib.request.urlopen(req, timeout=float(p.get("timeout_seconds", 8)))
            try:
                code = getattr(resp, "status", None)
            finally:
                closer = getattr(resp, "close", None)
                if callable(closer):
                    closer()
        except urllib.error.HTTPError as exc:
            code = exc.code
        except Exception:  # noqa: BLE001
            code = None
        ok = code is not None and code < 500
        return Probe("public", ok, {"url": url, "http_code": code},
                     None if ok else ErrorCode.SERVICE_UNAVAILABLE)

    def _connector_alive(self, where: str, pattern: str, p: dict) -> bool:
        if where == "local":
            try:
                proc = subprocess.run(["pgrep", "-f", pattern],
                                      capture_output=True, text=True, timeout=5)
                return proc.returncode == 0
            except Exception:  # noqa: BLE001
                return False
        if where.startswith("ssh"):
            prof = p.get("ssh_profile") or {}
            host = prof.get("host", "127.0.0.1")
            port = prof.get("port", 22)
            user = prof.get("user", "")
            key = prof.get("key", "")
            if key:
                key = os.path.expanduser(key)
            cmd = ["ssh", "-p", str(port), "-o", "BatchMode=yes",
                   "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8"]
            if key:
                cmd += ["-i", key]
            cmd += [f"{user}@{host}" if user else host,
                    f"pgrep -f {pattern} >/dev/null && echo ALIVE || echo DEAD"]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
                return "ALIVE" in proc.stdout
            except Exception:  # noqa: BLE001
                return False
        return False
