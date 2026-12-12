"""质量检测模块：流连通性检测、M3U8 二级分片探活、防假活占位片与死链缓存。"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
from collections import Counter
from dataclasses import replace
from pathlib import Path

from .audit import FilterReport
from .collisions import _is_redirect_slug_mismatch, filter_placeholder_collisions
from .hls import HLS_PLAYLIST_BYTES, _can_pin_hls_url, _probe_hls_segment
from .media_http import (
    MEDIA_PROBE_BYTES, _calc_speed_kbps, _get_response_total_bytes,
    _is_audio_only_response, _is_audio_only_url, _is_html_error,
    _is_non_media_response, _is_static_vod_url, _open_with_range_fallback,
    _quality_from_height, _quality_from_stream_inf,
)
from .models import Channel, CheckResult
from .source_policy import is_excluded_host, normalize_excluded_hosts

# Only cache a missing root resource for the full TTL. A child playlist or
# segment may be temporary, and 403/429 can be specific to the probe network.
DEAD_CACHE_STATUSES = {"http_404", "http_410"}


def probe_stream_with_ffprobe(url: str, timeout: float = 5.0) -> tuple[bool, str]:
    """用 ffprobe 校验流是否包含真实视频轨并提取真实清晰度标签。返回 (has_video, quality)。"""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return True, ""
    rw_timeout_us = str(int(max(timeout, 1.0) * 1_000_000))
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-rw_timeout",
        rw_timeout_us,
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,codec_type",
        "-of",
        "json",
        url,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout + 1.0,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return False, ""
        payload = json.loads(proc.stdout)
        streams = payload.get("streams") or []
        if not streams:
            return False, ""
        height = int(streams[0].get("height") or 0)
        return True, _quality_from_height(height)
    except Exception:
        return False, ""


def verify_with_ffprobe(
    candidates: list[tuple[Channel, CheckResult]],
    workers: int = 8,
    timeout: float = 5.0,
    *,
    report: FilterReport | None = None,
) -> list[tuple[Channel, CheckResult]]:
    """可选增强：对初筛通过的线路并发运行 ffprobe，剔除无视频轨假活并回填真实分辨率。"""
    if not candidates:
        return candidates
    if not shutil.which("ffprobe"):
        print("[WARN] 未检测到 ffprobe，跳过真实画面/分辨率深度探测")
        return candidates

    print(f"[INFO] 启动 ffprobe 深度校验 (待检={len(candidates)}, 并发={workers}, 超时={timeout}s)...", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        probes = list(
            pool.map(
                lambda item: probe_stream_with_ffprobe(item[1].playback_url or item[0].url, timeout),
                candidates,
            )
        )

    kept: list[tuple[Channel, CheckResult]] = []
    dropped = 0
    for (ch, res), (has_video, quality) in zip(candidates, probes):
        if not has_video:
            if report:
                report.record(ch, "测速", "ffprobe")
            dropped += 1
            continue
        if quality:
            res.detected_quality = quality
        kept.append((ch, res))
    print(f"[INFO] ffprobe 深度校验完成: 保留 {len(kept)} 条，剔除无视频轨/异常流 {dropped} 条")
    return kept


def check_stream(url: str, timeout: float, max_latency_ms: int) -> CheckResult:
    """检测直播流 URL 连通性与响应耗时（含 M3U8 二级分片探活、纯音频拦截与静态占位片拦截）。"""
    if not url.startswith(("http://", "https://")):
        return CheckResult(False, 0.0, "unsupported_protocol", final_url=url)
    if _is_audio_only_url(url):
        return CheckResult(False, 0.0, "audio_only", final_url=url)
    if _is_static_vod_url(url):
        return CheckResult(False, 0.0, "static_vod", final_url=url)
    is_m3u8_url = ".m3u8" in url.lower().split("?", 1)[0]
    try:
        resp, ttfb_ms = _open_with_range_fallback(url, timeout, use_range=not is_m3u8_url)
        with resp:
            if not (200 <= resp.status < 400):
                return CheckResult(False, float("inf"), f"http_{resp.status}")
            final_url = resp.geturl()
            if _is_audio_only_url(final_url) or _is_audio_only_response(resp):
                return CheckResult(False, 0.0, "audio_only", final_url=final_url)
            if _is_static_vod_url(final_url):
                return CheckResult(False, 0.0, "static_vod", final_url=final_url)
            read_start = time.monotonic()
            sample_limit = HLS_PLAYLIST_BYTES + 1 if is_m3u8_url else MEDIA_PROBE_BYTES
            chunk = resp.read(sample_limit)
            read_seconds = time.monotonic() - read_start
            elapsed_ms = ttfb_ms + read_seconds * 1000.0
            if not chunk:
                return CheckResult(False, elapsed_ms, "empty")
            if _is_html_error(chunk):
                return CheckResult(False, elapsed_ms, "html_error")
            head_lower = chunk.removeprefix(b"\xef\xbb\xbf").lstrip().lower()
            is_hls_body = head_lower.startswith(b"#extm3u")
            if is_m3u8_url and not is_hls_body:
                return CheckResult(False, elapsed_ms, "invalid_m3u8")
            if elapsed_ms > max_latency_ms:
                return CheckResult(False, elapsed_ms, "slow")
            if is_hls_body:
                total_bytes = _get_response_total_bytes(resp)
                if len(chunk) > HLS_PLAYLIST_BYTES or (
                    len(chunk) == sample_limit and (total_bytes is None or total_bytes > len(chunk))
                ):
                    return CheckResult(False, elapsed_ms, "hls_playlist_too_large", final_url=final_url)
                playlist_text = chunk.decode("utf-8-sig", errors="ignore")
                seg = _probe_hls_segment(
                    playlist_text, final_url, timeout, max_latency_ms,
                    can_pin=_can_pin_hls_url(url, final_url),
                )
                total_ms = elapsed_ms + seg.latency_ms
                total_hops = 1 + seg.hops
                if seg.ok and total_ms > max_latency_ms * total_hops:
                    return CheckResult(False, total_ms, "slow", final_url=seg.final_url or final_url)
                return replace(
                    seg,
                    latency_ms=total_ms,
                    final_url=seg.final_url or final_url,
                    hops=total_hops,
                )
            if _is_non_media_response(resp):
                return CheckResult(False, elapsed_ms, "non_media", final_url=final_url)
            total_bytes = _get_response_total_bytes(resp)
            if total_bytes is not None and total_bytes < 512 * 1024:
                return CheckResult(False, elapsed_ms, "tiny_static_video", final_url=final_url)
            return CheckResult(
                True,
                elapsed_ms,
                "ok",
                final_url=final_url,
                content_hash=hashlib.sha1(chunk).hexdigest(),
                speed_kbps=_calc_speed_kbps(len(chunk), read_seconds),
                hops=1,
            )
    except urllib.error.HTTPError as err:
        err.close()
        return CheckResult(False, float("inf"), f"http_{err.code}")
    except Exception:
        return CheckResult(False, float("inf"), "error")


def load_stream_cache(cache_path: Path) -> dict[str, dict[str, object]]:
    """读取流地址测速状态缓存。"""
    if not cache_path.exists():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_stream_cache(
    cache_path: Path, cache: dict[str, dict[str, object]], max_age_seconds: float
) -> None:
    """清理过期条目并保存流地址测速状态缓存。"""
    now = time.time()
    pruned = {
        url: entry
        for url, entry in cache.items()
        if isinstance(entry, dict) and now - float(entry.get("checked_at", 0)) < max_age_seconds
    }
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(pruned, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def check_streams(
    channels: list[Channel],
    config: dict[str, object],
    alias_lookup: dict[str, str],
    no_cache: bool = False,
    *,
    refresh_cache: bool = False,
    report: FilterReport | None = None,
) -> list[tuple[Channel, CheckResult]]:
    """并发检测流质量，过滤死链与公共占位片，并更新死链缓存。"""
    timeout = float(config.get("check_timeout_seconds", 3))
    max_latency_ms = int(config.get("max_latency_ms", 2000))
    workers = int(config.get("check_workers", 30))
    max_per_host = int(config.get("max_workers_per_host", 12))
    host_circuit_threshold = int(config.get("host_circuit_threshold", 10))
    dead_cache_hours = float(config.get("dead_cache_hours", 72))
    collision_threshold = int(config.get("placeholder_collision_threshold", 3))
    exclude_hosts = normalize_excluded_hosts(config.get("exclude_hosts"))  # type: ignore[arg-type]
    cache_path = Path(str(config.get("cache_file", "output/stream_cache.json")))

    cache: dict[str, dict[str, object]] = {} if no_cache else load_stream_cache(cache_path)
    now = time.time()
    dead_ttl = dead_cache_hours * 3600.0

    to_check: list[Channel] = []
    skipped_dead = 0
    for ch in channels:
        entry = cache.get(ch.url)
        status = str(entry.get("status", "")) if entry else ""
        is_hard_dead = status in DEAD_CACHE_STATUSES
        if entry and not refresh_cache and is_hard_dead and now - float(entry.get("checked_at", 0)) < dead_ttl:
            if report:
                report.record(ch, "死链缓存", status)
            skipped_dead += 1
            continue
        to_check.append(ch)

    print(
        f"[INFO] 开始测速过滤 (待测={len(to_check)}, 死链缓存跳过={skipped_dead}, "
        f"并发={workers}, 单域名上限={max_per_host}, 超时={timeout}s, 耗时上限={max_latency_ms}ms)...",
        flush=True,
    )
    host_locks_guard = threading.Lock()
    host_semaphores: dict[str, threading.BoundedSemaphore] = {}
    host_consecutive_errors: dict[str, int] = {}
    host_has_success: set[str] = set()
    done_count = 0
    total_to_check = len(to_check)

    def _probe_with_host_limit(ch: Channel) -> CheckResult:
        nonlocal done_count
        host = (urllib.parse.urlsplit(ch.url).hostname or "").lower()
        sem: threading.BoundedSemaphore | None = None
        if host:
            with host_locks_guard:
                if (
                    host_circuit_threshold > 0
                    and host not in host_has_success
                    and host_consecutive_errors.get(host, 0) >= host_circuit_threshold
                ):
                    done_count += 1
                    return CheckResult(False, float("inf"), "host_unreachable")
                if max_per_host > 0:
                    sem = host_semaphores.get(host)
                    if sem is None:
                        sem = threading.BoundedSemaphore(max_per_host)
                        host_semaphores[host] = sem

        if sem is not None:
            with sem:
                with host_locks_guard:
                    if (
                        host_circuit_threshold > 0
                        and host not in host_has_success
                        and host_consecutive_errors.get(host, 0) >= host_circuit_threshold
                    ):
                        done_count += 1
                        return CheckResult(False, float("inf"), "host_unreachable")
                res = check_stream(ch.url, timeout, max_latency_ms)
        else:
            res = check_stream(ch.url, timeout, max_latency_ms)

        with host_locks_guard:
            if host:
                if res.ok:
                    host_has_success.add(host)
                    host_consecutive_errors[host] = 0
                elif res.status == "error":
                    host_consecutive_errors[host] = host_consecutive_errors.get(host, 0) + 1
            done_count += 1
            if total_to_check >= 500 and done_count % 500 == 0:
                print(f"[INFO] 测速进度: {done_count}/{total_to_check}", flush=True)
        return res

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_probe_with_host_limit, to_check))

    checked_at = time.time()
    passed_raw: list[tuple[Channel, CheckResult]] = []
    status_counts: Counter[str] = Counter()
    for ch, res in zip(to_check, results):
        if res.ok and exclude_hosts and (
            is_excluded_host(ch.url, exclude_hosts)
            or (res.final_url and is_excluded_host(res.final_url, exclude_hosts))
            or (res.playback_url and is_excluded_host(res.playback_url, exclude_hosts))
        ):
            status_counts["excluded_host"] += 1
            if report:
                report.record(ch, "测速", "excluded_host")
            cache.pop(ch.url, None)
            continue
        if res.ok and res.final_url and _is_redirect_slug_mismatch(ch.url, res.final_url):
            status_counts["redirect_ad_hijack"] += 1
            if report:
                report.record(ch, "测速", "redirect_ad_hijack")
            cache.pop(ch.url, None)
            continue
        if report and not res.ok:
            report.record(ch, "测速", res.status)
        status_counts[res.status] += 1
        prev_entry = cache.get(ch.url)
        if res.ok:
            prev_streak = (
                int(prev_entry.get("streak", 0))
                if isinstance(prev_entry, dict) and prev_entry.get("status") == "ok"
                else 0
            )
            res.stability_streak = prev_streak + 1
            cache[ch.url] = {
                "status": "ok",
                "streak": res.stability_streak,
                "checked_at": checked_at,
            }
            passed_raw.append((ch, res))
        elif res.status in DEAD_CACHE_STATUSES:
            cache[ch.url] = {"status": res.status, "checked_at": checked_at}
        else:
            cache.pop(ch.url, None)

    failed_summary = ", ".join(
        f"{st}={cnt}" for st, cnt in status_counts.most_common(6) if st != "ok"
    )
    print(
        f"[INFO] 测速完成: 可用 {len(passed_raw)}/{len(to_check)}"
        + (f" (主要淘汰原因: {failed_summary})" if failed_summary else "")
    )

    kept, dropped = filter_placeholder_collisions(
        passed_raw, threshold=collision_threshold, alias_lookup=alias_lookup
    )
    if report:
        for ch in dropped:
            report.record(ch, "测速", "占位内容碰撞")
    if dropped:
        print(
            f"[INFO] 同片指纹碰撞检测剔除 {len(dropped)} 条疑似公共停播/占位短视频线路"
        )

    if not no_cache:
        save_stream_cache(cache_path, cache, max_age_seconds=dead_ttl * 2)

    return kept
