"""在最终去重和排序前补齐清晰度。失败仅影响元数据，不淘汰线路。"""

from __future__ import annotations

import shutil
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from .dedup import normalize_channel_key
from .models import Channel, CheckResult
from .resolution_cache import ResolutionCache, cache_key
from .resolution_probe import VideoInfo, probe_video, video_info
from .scoring import route_sort_key


@dataclass
class Pending:
    key: str
    station: str
    channel: Channel
    result: CheckResult
    attempted: float
    fallback: VideoInfo | None


def _apply(ch: Channel, res: CheckResult, info: VideoInfo) -> None:
    res.video = info
    res.detected_quality = info.quality
    ch.quality = info.quality
    ch.extra_attrs["tvg-resolution"] = info.dimensions


def _probe(item: Pending, deadline: float, timeout: float, reuse: bool) -> tuple[str, VideoInfo | None]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return "超时跳过", None
    if reuse and item.result.media_sample:
        info = probe_video(item.result.media_sample, min(1.0, timeout, remaining))
        if info:
            return "采样", info
    url = item.result.playback_url or item.channel.url
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return "超时跳过", None
    info = probe_video(url, min(timeout, remaining))
    return ("在线" if info else "未识别"), info


def _schedule(pending: list[Pending], covered: set[str], limit: int, prefer_ipv4: bool) -> list[Pending]:
    """到期复测预留约两成，其余优先让未覆盖的频道得到一次探测。"""
    pending.sort(key=lambda p: (p.attempted, route_sort_key((p.channel, p.result), prefer_ipv4=prefer_ipv4)))
    first, others, stale, retries = [], [], [], []
    for item in pending:
        if item.fallback:
            stale.append(item)
        elif item.attempted:
            retries.append(item)
        elif item.station in covered:
            others.append(item)
        else:
            first.append(item)
            covered.add(item.station)
    reserved = min(len(stale), limit // 5)
    return (stale[:reserved] + first + others + stale[reserved:] + retries)[:limit]


def enrich_resolutions(
    candidates: list[tuple[Channel, CheckResult]], config: dict, out_dir: Path,
    aliases: dict[str, str], *, no_cache: bool = False, refresh_cache: bool = False,
) -> None:
    options = config.get("resolution_detection", {})
    if not candidates or not options.get("enabled", False):
        return
    now = time.time()
    fresh = float(options.get("cache_days", 7)) * 86400
    max_age = float(options.get("max_cache_days", 30)) * 86400
    cache = ResolutionCache(None if no_cache else out_dir / "resolution_cache.json", now, max_age)
    counts = Counter()
    covered = set()
    pending = []
    for ch, res in candidates:
        station = normalize_channel_key(ch.name, aliases)
        key = cache_key(station, res.playback_url or ch.url)
        row = cache.rows.get(key, {})
        prior = video_info(row)
        if res.video:
            _apply(ch, res, res.video)
            cache.store(key, res.video, now)
            counts["严格校验"] += 1
        elif prior and not refresh_cache and now - row["checked_at"] < fresh:
            _apply(ch, res, prior)
            counts["缓存"] += 1
        elif res.manifest_size:
            ch.extra_attrs["tvg-resolution"] = res.manifest_size
            ch.quality = res.detected_quality
            counts["HLS"] += 1
        else:
            pending.append(Pending(key, station, ch, res, row.get("attempted_at", 0), prior))
            if prior:
                _apply(ch, res, prior)
        if res.detected_quality or ch.quality:
            covered.add(station)

    prefer_ipv4 = config.get("prefer_ipv4", True) is not False
    limit = max(0, int(options.get("max_probes_per_run", 500)))
    jobs = _schedule(pending, covered, limit, prefer_ipv4)
    if jobs and not shutil.which("ffprobe"):
        print("[WARN] 未找到 ffprobe，沿用已有画质信息并保留所有线路")
        jobs = []
    if jobs:
        timeout = float(options.get("timeout_seconds", 5))
        deadline = time.monotonic() + float(options.get("max_seconds", 300))
        reuse = options.get("reuse_media_samples", True)
        print(f"[INFO] 开始补测分辨率，计划 {len(jobs)} 条", flush=True)
        with ThreadPoolExecutor(max_workers=max(1, int(options.get("workers", 8)))) as pool:
            results = pool.map(lambda item: _probe(item, deadline, timeout, reuse), jobs)
            for item, (source, info) in zip(jobs, results):
                counts[source] += 1
                if source == "超时跳过":
                    continue
                cache.store(item.key, info, now)
                if info:
                    _apply(item.channel, item.result, info)
    counts["历史沿用"] = sum(p.fallback is not None and p.result.video is p.fallback for p in pending)
    for _, res in candidates:
        res.media_sample = b""
    cache.save()
    print("[INFO] 分辨率 " + "，".join(f"{name}={n}" for name, n in counts.items()))


def report_coverage(channels: list[Channel], aliases: dict[str, str]) -> None:
    stations = {normalize_channel_key(ch.name, aliases) for ch in channels}
    known = [ch for ch in channels if ch.quality]
    covered = {normalize_channel_key(ch.name, aliases) for ch in known}
    sizes = sum(bool(ch.extra_attrs.get("tvg-resolution")) for ch in channels)
    print(f"[INFO] 发布画质覆盖：频道 {len(covered)}/{len(stations)}，线路 {len(known)}/{len(channels)}，"
          f"有宽高信息 {sizes}/{len(channels)}")
