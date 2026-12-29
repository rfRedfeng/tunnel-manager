"""Tunnel Manager 命令行入口。"""
from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from pathlib import Path

from .health import check_all, summarize
from .manage import Manager, NotFound
from .models import CheckResult, Status
from .registry import ConfigError, Registry, DEFAULT_CONFIG
from .sshconf import write as write_sshconf
from .state import StateStore
from .executor import execute as run_execute
from .monitor import DEFAULT_STATE as MONITOR_STATE, Monitor
from .api import serve as api_serve
from .trash import TrashConfig, TrashError, TrashManager, human_size

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_NOT_FOUND = 3
EXIT_USAGE = 4

ICON = {
    Status.HEALTHY: "✅",
    Status.DEGRADED: "⚠️",
    Status.UNAVAILABLE: "❌",
    Status.UNKNOWN: "❓",
    Status.DISABLED: "⏸️",
}


def _w(s: str) -> int:
    """终端显示宽度：中日韩全角按 2 计。"""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def pad(s: str, n: int) -> str:
    return s + " " * max(0, n - _w(s))


def _load(args) -> Registry:
    return Registry.load(Path(args.config).expanduser() if args.config else DEFAULT_CONFIG)


def _config_path(args) -> Path:
    return Path(args.config).expanduser() if args.config else DEFAULT_CONFIG


def _payload(args) -> dict:
    """--data 支持内联 JSON 或 @文件。Agent 用内联，人工可用文件。"""
    raw = getattr(args, "data", None)
    if not raw:
        return {}
    if raw.startswith("@"):
        return json.loads(Path(raw[1:]).expanduser().read_text(encoding="utf-8"))
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"JSON 解析失败: {exc}")


def _emit(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# ── 设备管理 ────────────────────────────────────────────
def cmd_devices_add(args) -> int:
    payload = _payload(args)
    if not payload.get("device_id"):
        print("缺少 device_id", file=sys.stderr)
        return EXIT_USAGE
    payload.setdefault("platform", "linux")
    payload.setdefault("allowed_operations", ["health_check"])
    out = Manager(_config_path(args),
                  allow_permission_change=getattr(args, "allow_permission_change", False)).add_device(payload)
    _emit({"ok": True, "device": out})
    return EXIT_OK


def cmd_devices_update(args) -> int:
    out = Manager(_config_path(args),
                  allow_permission_change=getattr(args, "allow_permission_change", False)).update_device(
        args.device_id, _payload(args))
    _emit({"ok": True, "device": out})
    return EXIT_OK


def cmd_devices_remove(args) -> int:
    Manager(_config_path(args)).remove_device(args.device_id)
    _emit({"ok": True, "removed": args.device_id})
    return EXIT_OK


# ── 通道管理 ────────────────────────────────────────────
def cmd_tunnels_add(args) -> int:
    payload = _payload(args)
    if not payload.get("tunnel_id"):
        print("缺少 tunnel_id", file=sys.stderr)
        return EXIT_USAGE
    payload.setdefault("enabled", True)
    out = Manager(_config_path(args)).add_tunnel(payload)
    _emit({"ok": True, "tunnel": out})
    return EXIT_OK


def cmd_tunnels_update(args) -> int:
    out = Manager(_config_path(args)).update_tunnel(args.tunnel_id, _payload(args))
    _emit({"ok": True, "tunnel": out})
    return EXIT_OK


def cmd_tunnels_remove(args) -> int:
    Manager(_config_path(args)).remove_tunnel(args.tunnel_id)
    _emit({"ok": True, "removed": args.tunnel_id})
    return EXIT_OK


# ── 配置校验 / SSH 配置 ─────────────────────────────────
def cmd_config_validate(args) -> int:
    _emit(Manager(_config_path(args)).validate())
    return EXIT_OK


def cmd_sshconf_render(args) -> int:
    reg = _load(args)
    if args.write:
        _emit({"ok": True, **write_sshconf(reg, args.path)})
    else:
        from .sshconf import render
        print(render(reg))
    return EXIT_OK


def cmd_execute(args) -> int:
    reg = _load(args)
    result = run_execute(reg, args.device_id, args.command, args.timeout)
    _emit(result)
    return EXIT_OK if result["success"] else EXIT_USAGE


def cmd_monitor_start(args) -> int:
    reg = _load(args)
    mon = Monitor(reg, args.state or MONITOR_STATE, args.workers, args.interval)
    if args.once:
        _emit(mon.run_once())
        return EXIT_OK
    print(f"监测启动：间隔 {args.interval}s，并发 {args.workers}，状态文件 {mon.path}", flush=True)
    mon.run_forever(args.interval)
    return EXIT_OK



def _trash(args) -> TrashManager:
    """从设备配置的顶层 trash 段读取回收站选项。"""
    import yaml
    reg = _load(args)
    path = Path(args.config or DEFAULT_CONFIG).expanduser()
    raw = {}
    if path.exists():
        raw = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("trash", {})
    return TrashManager(reg, TrashConfig.from_dict(raw))


def _fs_emit(payload: dict, args) -> int:
    if getattr(args, "json", False):
        _emit(payload)
    else:
        if payload.get("ok"):
            msg = payload.get("message")
            print(msg if msg else json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"拒绝：{payload.get('message')}", file=sys.stderr)
    return EXIT_OK if payload.get("ok") else EXIT_USAGE


def cmd_fs_remove(args) -> int:
    try:
        out = _trash(args).remove(args.device_id, args.path, recursive=args.recursive,
                                  operation_id=args.operation_id)
        out["message"] = (f"已回收 [{out['device_id']}] {out['original_path']} → {out['trash_path']}"
                          f"（{out['size_human']}，{args.retention_days} 天内可恢复）")
        return _fs_emit(out, args)
    except TrashError as exc:
        return _fs_emit(exc.to_dict(), args)


def cmd_trash_list(args) -> int:
    try:
        entries = _trash(args).list(device_id=args.device, include_restored=args.all)
        if args.json:
            _emit({"ok": True, "count": len(entries), "entries": entries})
        else:
            if not entries:
                print("回收站是空的")
            for e in entries:
                state = "已恢复" if e["status"] == "restored" else ("已过期" if e["expired"] else f"剩{e['days_left']}天")
                print(f"{e['id']}  {e['device_id']:<13} {e['kind']:5} {e['size_human']:>8}  {state:<8} {e['original_path']}")
        return EXIT_OK
    except TrashError as exc:
        return _fs_emit(exc.to_dict(), args)


def cmd_trash_restore(args) -> int:
    try:
        out = _trash(args).restore(args.entry_id)
        out["message"] = f"已恢复 [{out['device_id']}] → {out['restored_to']}"
        return _fs_emit(out, args)
    except TrashError as exc:
        return _fs_emit(exc.to_dict(), args)


def cmd_trash_stats(args) -> int:
    try:
        st = _trash(args).stats()
        if args.json:
            _emit(st)
        else:
            print(f"合计：{st['total_entries']} 项 / {st['total_human']}")
            for d in st["devices"]:
                print(f"  {d['device_id']:<13} {d['entries']:>3} 项  {d['bytes_human']:>8}  7天内到期 {d['expiring_7d']}")
            print(f"保留 {st['config']['retention_days']} 天，上限 {st['config']['max_size_gb']}GB，"
                  f"自动清理 {'开启' if st['config']['auto_purge_expired'] else '关闭（且未实现）'}")
        return EXIT_OK
    except TrashError as exc:
        return _fs_emit(exc.to_dict(), args)


def cmd_trash_reconcile(args) -> int:
    try:
        out = _trash(args).reconcile(args.device)
        if args.json:
            _emit(out)
        else:
            print(f"对账完成 [{out['device_id']}] 检查 {out['checked']} 条：{out.get('summary', {})}")
            for e in out["entries"]:
                if e["state"] != "in_trash":
                    print(f"  ⚠ {e['id']} → {e['state']}")
        return EXIT_OK
    except TrashError as exc:
        return _fs_emit(exc.to_dict(), args)


def cmd_trash_cleanup(args) -> int:
    try:
        out = _trash(args).cleanup_preview()
        if args.json:
            _emit(out)
        else:
            print(f"[dry-run] 已到期 {out['expired_count']} 项，共 {human_size(out['expired_bytes'])}")
            for e in out["expired"]:
                print(f"  {e['id']}  {e['device_id']:<13} {e['size_human']:>8}  到期于 {e['expires_at']}  {e['original_path']}")
            print(f"7 天内到期 {len(out['expiring_within_7d'])} 项")
            print("本版不执行永久删除，此命令仅预览")
        return EXIT_OK
    except TrashError as exc:
        return _fs_emit(exc.to_dict(), args)


def cmd_mcp_serve(args) -> int:
    try:
        from .mcp_server import serve
    except ModuleNotFoundError as exc:
        if exc.name != "mcp":
            raise
        print("缺少 MCP 依赖，请在当前环境执行 python -m pip install '.[mcp]'", file=sys.stderr)
        return EXIT_CONFIG

    serve(_load(args), args.monitor_state.expanduser())
    return EXIT_OK


def cmd_api_serve(args) -> int:
    reg = _load(args)
    api_serve(reg, args.host, args.port, args.monitor_state or MONITOR_STATE,
              args.stale_seconds)
    return EXIT_OK


def cmd_devices_list(args) -> int:
    reg = _load(args)
    if args.json:
        print(json.dumps([d.__dict__ for d in reg.devices.values()], ensure_ascii=False, indent=2))
        return 0
    print(f"{pad('DEVICE_ID',16)}{pad('名称',20)}{pad('平台',10)}{pad('环境',9)}通道")
    print("-" * 78)
    for d in reg.devices.values():
        tunnels = ",".join(t.tunnel_id for t in reg.tunnels_for_device(d.device_id)) or "-"
        print(f"{pad(d.device_id,16)}{pad(d.name,20)}{pad(d.platform,10)}"
              f"{pad(d.environment,9)}{tunnels}")
    print(f"\n共 {len(reg.devices)} 台设备")
    return 0


def cmd_tunnels_list(args) -> int:
    reg = _load(args)
    if args.json:
        print(json.dumps([t.__dict__ for t in reg.tunnels.values()], ensure_ascii=False, indent=2))
        return 0
    print(f"{pad('TUNNEL_ID',16)}{pad('类型',14)}{pad('方向',28)}"
          f"{pad('恢复方',10)}{pad('可控',6)}启用")
    print("-" * 78)
    for t in reg.tunnels.values():
        direction = f"{t.source} → {t.target}"
        print(f"{pad(t.tunnel_id,16)}{pad(t.type,14)}{pad(direction,28)}"
              f"{pad(t.recovery_owner,10)}{pad('是' if t.controllable else '否',6)}"
              f"{'是' if t.enabled else '否'}")
    print(f"\n共 {len(reg.tunnels)} 条通道")
    return 0


def cmd_tunnels_check(args) -> int:
    reg = _load(args)
    results = check_all(reg, args.tunnel_ids or None)
    if not getattr(args, "no_state", False):
        results = StateStore().update_all(results)
    if args.json:
        print(json.dumps([r.to_dict() for r in results], ensure_ascii=False, indent=2))
        return 0

    for r in results:
        icon = ICON.get(r.status, "?")
        err = f" [{r.error.value}]" if r.error else ""
        print(f"{icon} {pad(r.tunnel_id,16)}{pad(r.status.value,11)}{r.duration_ms:>5}ms  "
              f"{r.message}{err}")
        if args.verbose:
            for p in r.probes:
                mark = "✓" if p.ok else ("✗" if p.ok is False else "?")
                perr = f" [{p.error.value}]" if p.error else ""
                print(f"      {mark} {p.name:<10}{p.note}{perr} {p.detail}")
        extra = []
        if r.last_success_at:
            extra.append(f"上次成功 {r.last_success_at}")
        if r.consecutive_failures:
            extra.append(f"连续失败 {r.consecutive_failures}")
        if extra:
            print(f"      · " + " · ".join(extra))
    summary = summarize(results)
    print("\n汇总: " + "  ".join(f"{k}={v}" for k, v in sorted(summary.items())))
    return 0


def cmd_topology_show(args) -> int:
    reg = _load(args)
    topo = reg.topology()
    if args.json:
        print(json.dumps(topo, ensure_ascii=False, indent=2))
        return 0
    print("节点")
    for n in topo["nodes"]:
        env = f"/{n['environment']}" if n["environment"] else ""
        print(f"  [{n['platform']}{env}] {n['id']}  {n['name']}")
    print("\n通道")
    for e in topo["edges"]:
        arrow = f"{e['source']} → {e['target']}"
        owner = "云端可控" if e["controllable"] else f"由 {e['recovery_owner']} 恢复"
        print(f"  {pad(e['id'],16)}{pad(e['type'],14)}{pad(arrow,30)}{owner}")
    if topo.get("services"):
        print("\n服务")
        for sv in topo["services"]:
            ep = f"  {sv['endpoint']}" if sv.get("endpoint") else ""
            print(f"  {pad(sv['id'],18)}{pad(sv['device_id'],14)}{pad(sv['kind'] or '-',8)}{sv['tunnel_id']}{ep}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tm", description="Tunnel Manager — 通道登记与状态检测")
    p.add_argument("--config", help="配置文件路径", default=None)
    p.add_argument("--json", action="store_true", help="输出 JSON")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("devices", help="设备")
    dsub = d.add_subparsers(dest="action", required=True)
    dl = dsub.add_parser("list", help="列出设备")
    dl.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    dl.set_defaults(func=cmd_devices_list)
    da = dsub.add_parser("add", help="新增设备（--data JSON）")
    da.add_argument("--data", required=True, help='JSON，如 {"device_id":"x","name":"X","platform":"linux"}')
    da.add_argument("--allow-permission-change", action="store_true",
                    help="人显式授权：允许在 allowed_operations 中新增 execute:readonly 等操作")
    da.set_defaults(func=cmd_devices_add)
    du = dsub.add_parser("update", help="修改设备")
    du.add_argument("device_id")
    du.add_argument("--data", required=True, help="要覆盖的字段（JSON）")
    du.add_argument("--allow-permission-change", action="store_true",
                    help="人显式授权：允许扩大 allowed_operations")
    du.set_defaults(func=cmd_devices_update)
    dr = dsub.add_parser("remove", help="删除设备")
    dr.add_argument("device_id")
    dr.set_defaults(func=cmd_devices_remove)

    t = sub.add_parser("tunnels", help="通道")
    tsub = t.add_subparsers(dest="action", required=True)
    tl = tsub.add_parser("list", help="列出通道")
    tl.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    tl.set_defaults(func=cmd_tunnels_list)
    ta = tsub.add_parser("add", help="新增通道（--data JSON）")
    ta.add_argument("--data", required=True, help="通道定义 JSON")
    ta.set_defaults(func=cmd_tunnels_add)
    tu = tsub.add_parser("update", help="修改通道")
    tu.add_argument("tunnel_id")
    tu.add_argument("--data", required=True, help="要覆盖的字段（JSON）")
    tu.set_defaults(func=cmd_tunnels_update)
    tr = tsub.add_parser("remove", help="删除通道")
    tr.add_argument("tunnel_id")
    tr.set_defaults(func=cmd_tunnels_remove)
    tc = tsub.add_parser("check", help="检测通道")
    tc.add_argument("tunnel_ids", nargs="*", help="不填则检测全部")
    tc.add_argument("-v", "--verbose", action="store_true", help="打印每一步证据")
    tc.add_argument("--no-state", action="store_true", help="不读写状态文件（纯一次性检测）")
    tc.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    tc.set_defaults(func=cmd_tunnels_check)

    cfg = sub.add_parser("config", help="配置")
    csub = cfg.add_subparsers(dest="action", required=True)
    cv = csub.add_parser("validate", help="校验配置并返回统计")
    cv.set_defaults(func=cmd_config_validate)

    sc = sub.add_parser("ssh-config", help="生成 SSH 运行配置")
    ssub = sc.add_subparsers(dest="action", required=True)
    sr = ssub.add_parser("render", help="渲染（默认只打印）")
    sr.add_argument("--write", action="store_true", help="写入独立文件（不改 ~/.ssh/config）")
    sr.add_argument("--path", default=None, help="写入路径，默认 ~/.ssh/tunnel-manager.conf")
    sr.set_defaults(func=cmd_sshconf_render)

    ex = sub.add_parser("execute", help="在已登记设备上执行只读命令")
    ex.add_argument("device_id")
    ex.add_argument("--command", required=True, help="只读诊断命令，如 hostname")
    ex.add_argument("--timeout", type=float, default=15.0, help="超时秒数")
    ex.set_defaults(func=cmd_execute)


    fs = sub.add_parser("fs", help="SafeFS 文件操作（删除走回收站）")
    fsub = fs.add_subparsers(dest="fs_action", required=True)
    fr = fsub.add_parser("remove", help="安全回收文件或目录")
    fr.add_argument("device_id")
    fr.add_argument("path")
    fr.add_argument("--recursive", action="store_true", help="目录必须显式加这个")
    fr.add_argument("--operation-id", default=None, help="幂等标识：重复提交不会重复回收")
    fr.add_argument("--json", action="store_true")
    fr.add_argument("--retention-days", type=int, default=30)
    fr.set_defaults(func=cmd_fs_remove)

    trash = sub.add_parser("trash", help="回收站")
    tsub = trash.add_subparsers(dest="trash_action", required=True)
    for name, fn, hlp in (("list", cmd_trash_list, "查看回收记录"),
                          ("stats", cmd_trash_stats, "回收站容量")):
        sp = tsub.add_parser(name, help=hlp)
        sp.add_argument("--json", action="store_true")
        sp.add_argument("--retention-days", type=int, default=30)
        sp.set_defaults(func=fn)
    tl = tsub.choices["list"]
    tl.add_argument("--device", default=None, help="只看某台设备")
    tl.add_argument("--all", action="store_true", help="包含已恢复记录")
    tr = tsub.add_parser("restore", help="恢复文件")
    tr.add_argument("entry_id")
    tr.add_argument("--json", action="store_true")
    tr.add_argument("--retention-days", type=int, default=30)
    tr.set_defaults(func=cmd_trash_restore)
    trec = tsub.add_parser("reconcile", help="设备重连后核对真实文件状态")
    trec.add_argument("--device", required=True)
    trec.add_argument("--json", action="store_true")
    trec.add_argument("--retention-days", type=int, default=30)
    trec.set_defaults(func=cmd_trash_reconcile)

    tc = tsub.add_parser("cleanup", help="到期清理预览（只读）")
    tc.add_argument("--dry-run", action="store_true", default=True)
    tc.add_argument("--json", action="store_true")
    tc.add_argument("--retention-days", type=int, default=30)
    tc.set_defaults(func=cmd_trash_cleanup)

    mcp = sub.add_parser("mcp", help="只读 MCP 工具")
    mcp_sub = mcp.add_subparsers(dest="action", required=True)
    mserve = mcp_sub.add_parser("serve", help="由 MCP 客户端通过 stdio 启动")
    mserve.add_argument("--monitor-state", type=Path, default=MONITOR_STATE,
                        help="监测缓存路径，与 monitor start --state 一致")
    mserve.set_defaults(func=cmd_mcp_serve)

    api = sub.add_parser("api", help="只读 HTTP API")
    asub = api.add_subparsers(dest="action", required=True)
    asv = asub.add_parser("serve", help="启动 API（默认只监听回环）")
    asv.add_argument("--host", choices=["127.0.0.1"], default="127.0.0.1")
    asv.add_argument("--port", type=int, default=8787)
    asv.add_argument("--monitor-state", default=None)
    asv.add_argument("--stale-seconds", type=int, default=90)
    asv.set_defaults(func=cmd_api_serve)

    mon = sub.add_parser("monitor", help="持续监测")
    msub = mon.add_subparsers(dest="action", required=True)
    ms = msub.add_parser("start", help="启动监测（默认常驻）")
    ms.add_argument("--interval", type=float, default=10.0, help="采集周期秒")
    ms.add_argument("--workers", type=int, default=3, help="并发数")
    ms.add_argument("--once", action="store_true", help="只跑一轮并输出 JSON")
    ms.add_argument("--state", default=None, help="状态文件路径")
    ms.set_defaults(func=cmd_monitor_start)

    topo = sub.add_parser("topology", help="拓扑")
    osub = topo.add_subparsers(dest="action", required=True)
    ts = osub.add_parser("show", help="显示拓扑")
    ts.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    ts.set_defaults(func=cmd_topology_show)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except NotFound as exc:
        print(f"未找到: {exc}", file=sys.stderr)
        return EXIT_NOT_FOUND
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
