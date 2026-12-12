"""按频道和入口组织候选，完整 URL 独立记录探测结果。"""

from __future__ import annotations

import time
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import replace

from .audit import FilterReport
from .collisions import _is_redirect_slug_mismatch, filter_placeholder_collisions
from .dedup import _merge_channel_metadata, source_group
from .models import Channel, CheckResult
from .source_policy import is_excluded_host

DEAD_CACHE_STATUSES = {"http_404", "http_410"}
Cache = dict[str, dict[str, object]]
Probe = tuple[Channel, CheckResult]


def candidate_groups(
    channels: list[Channel], aliases: dict[str, str], cache: Cache,
    dead_ttl: float, refresh: bool, report: FilterReport | None,
) -> list[deque[Channel]]:
    """跳过仍在有效期内的死链，历史成功地址优先，同级保持采集顺序。"""
    now = time.time()
    groups = {}
    for ch in channels:
        entry = cache.get(ch.url, {})
        status = str(entry.get("status", ""))
        if not refresh and status in DEAD_CACHE_STATUSES and now - float(entry.get("checked_at", 0)) < dead_ttl:
            if report:
                report.record(ch, "死链缓存", status)
            continue
        groups.setdefault(source_group(ch, aliases), []).append(ch)

    def priority(ch: Channel) -> int:
        status = cache.get(ch.url, {}).get("status")
        if status == "ok":
            return 0
        return 2 if status in DEAD_CACHE_STATUSES else 1

    return [deque(sorted(group, key=priority)) for group in groups.values()]


def validate_redirect(ch: Channel, result: CheckResult, excluded: set[str]) -> CheckResult:
    if result.ok:
        if excluded and any(is_excluded_host(url, excluded) for url in (ch.url, result.final_url, result.playback_url) if url):
            return replace(result, ok=False, status="excluded_host")
        if result.final_url and _is_redirect_slug_mismatch(ch.url, result.final_url):
            return replace(result, ok=False, status="redirect_ad_hijack")
    return result


def select_candidates(
    groups: list[deque[Channel]], probe: Callable[[list[Channel]], Iterable[CheckResult]],
    verify: Callable[[list[Probe]], list[Probe]] | None, *,
    aliases: dict[str, str], cache: Cache, excluded: set[str],
    threshold: int, report: FilterReport | None,
) -> list[Probe]:
    """每轮每组只探测一条，跨轮保留碰撞证据，校验失败的组继续尝试。"""
    pending = list(range(len(groups)))
    winners: dict[int, Probe] = {}
    evidence: list[Probe] = []
    counts: Counter[str] = Counter()
    attempted = 0

    def reject(ch: Channel, reason: str) -> None:
        counts[reason] += 1
        if report:
            report.record(ch, "测速", reason)
        if reason in DEAD_CACHE_STATUSES:
            cache[ch.url] = {"status": reason, "checked_at": time.time()}
        else:
            cache.pop(ch.url, None)

    while pending:
        batch = [groups[i].popleft() for i in pending]
        attempted += len(batch)
        passed = {}
        for i, ch, result in zip(pending, batch, probe(batch), strict=True):
            result = validate_redirect(ch, result, excluded)
            if result.ok:
                passed[i] = (ch, result)
            else:
                reject(ch, result.status)

        if passed:
            evidence.extend(passed.values())
            _, dropped = filter_placeholder_collisions(evidence, threshold=threshold, alias_lookup=aliases)
            bad = {id(ch) for ch in dropped}
            for i, (ch, _) in list(winners.items()):
                if id(ch) in bad:
                    reject(ch, "占位内容碰撞")
                    del winners[i]
            for i, (ch, _) in list(passed.items()):
                if id(ch) in bad:
                    reject(ch, "占位内容碰撞")
                    del passed[i]
            if verify and passed:
                verified = {id(ch) for ch, _ in verify(list(passed.values()))}
                for i, (ch, _) in list(passed.items()):
                    if id(ch) not in verified:
                        reject(ch, "ffprobe")
                        del passed[i]
            winners.update(passed)
        pending = [i for i, group in enumerate(groups) if group and i not in winners]

    kept = []
    checked_at = time.time()
    for i in sorted(winners):
        ch, res = winners[i]
        prev = cache.get(ch.url, {})
        streak = int(prev.get("streak", 0)) + 1 if prev.get("status") == "ok" else 1
        kept.append((ch, replace(res, stability_streak=streak)))
        for other in groups[i]:
            _merge_channel_metadata(ch, other)
            if report:
                report.record(other, "去重", "同组已有可用线路")
    for ch, res in kept:
        cache[ch.url] = {"status": "ok", "streak": res.stability_streak, "checked_at": checked_at}
    summary = ", ".join(f"{name}={n}" for name, n in counts.most_common(6))
    print(f"[INFO] 测速完成: 可用 {len(kept)} 组，尝试 {attempted} 条" + (f" ({summary})" if summary else ""))
    return kept
