"""维护每个完整 URL 最近十次实际探测记录，兼容旧连续成功缓存。"""

from __future__ import annotations

import hashlib
import time
from dataclasses import replace

from .models import CheckResult

WINDOW = 10
DEAD_CACHE_STATUSES = {"http_404", "http_410"}
Cache = dict[str, dict[str, object]]


def _history(entry: dict[str, object]) -> str:
    raw = entry.get("history")
    if isinstance(raw, str) and raw and set(raw) <= {"0", "1"}:
        return raw[-WINDOW:]
    if entry.get("status") == "ok":
        streak = entry.get("streak")
        return "1" * (min(streak, WINDOW) if isinstance(streak, int) and streak > 0 else 1)
    return "0" if entry.get("status") in DEAD_CACHE_STATUSES else ""


def record_outcomes(cache: Cache, outcomes: dict[str, str]) -> None:
    """同 URL 每轮只记一次。临时失败保留统计，下轮仍可重测。"""
    now = time.time()
    for url, status in outcomes.items():
        # 临时失败以摘要存储，避免在公开缓存中新增未通过检测的原始地址。
        digest = "sha256:" + hashlib.sha256(url.encode()).hexdigest()
        temporary = cache.pop(digest, {})
        previous = cache.pop(url, temporary)
        history = (_history(previous) + ("1" if status == "ok" else "0"))[-WINDOW:]
        entry: dict[str, object] = {"status": status, "checked_at": now, "history": history}
        if status == "ok":
            streak = previous.get("streak") if previous.get("status") == "ok" else 0
            entry["streak"] = (streak if isinstance(streak, int) and streak > 0 else 0) + 1
        key = url if status == "ok" or status in DEAD_CACHE_STATUSES else digest
        cache[key] = entry


def with_history(result: CheckResult, entry: dict[str, object]) -> CheckResult:
    return replace(result, history=str(entry["history"]), stability_streak=int(entry["streak"]))
