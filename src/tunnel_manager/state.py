"""状态存储：记住 last_success_at / status_changed_at / consecutive_failures。

Phase 1 用单个 JSON 文件即可，不引入数据库。
无法获得的历史时间一律写 null，不编造。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .models import CheckResult, Status

DEFAULT_PATH = Path(
    os.environ.get("TM_STATE_FILE",
                   Path.home() / ".local" / "state" / "tunnel-manager" / "state.json")
)


class StateStore:
    def __init__(self, path: Path | str = DEFAULT_PATH) -> None:
        self.path = Path(path)
        self._data: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        try:
            if self.path.exists():
                self._data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 —— 状态文件坏了不能影响检测
            self._data = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def get(self, tunnel_id: str) -> dict:
        return self._data.get(tunnel_id, {})

    def update(self, result: CheckResult) -> CheckResult:
        """把本次结果并入历史，并把三项时间字段回填到 result 上。"""
        prev = self._data.get(result.tunnel_id, {})
        prev_status = prev.get("status")
        prev_success = prev.get("last_success_at")

        if result.status == Status.HEALTHY:
            result.last_success_at = result.checked_at
            result.consecutive_failures = 0
        else:
            result.last_success_at = prev_success          # 保留最后一次成功
            result.consecutive_failures = int(prev.get("consecutive_failures", 0)) + 1

        if prev_status == result.status.value and prev.get("status_changed_at"):
            result.status_changed_at = prev["status_changed_at"]
        else:
            result.status_changed_at = result.checked_at

        self._data[result.tunnel_id] = {
            "status": result.status.value,
            "last_checked_at": result.checked_at,
            "last_success_at": result.last_success_at,
            "status_changed_at": result.status_changed_at,
            "consecutive_failures": result.consecutive_failures,
            "error": result.error.value if result.error else None,
        }
        return result

    def update_all(self, results: list[CheckResult]) -> list[CheckResult]:
        out = [self.update(r) for r in results]
        self.save()
        return out
