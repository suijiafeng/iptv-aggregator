"""质量检测模块：流连通性检测、M3U8 二级分片探活、防假活占位片与死链缓存。"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .dedup import normalize_channel_key
from .models import USER_AGENT, Channel, CheckResult

AUDIO_EXT_RE = re.compile(r"\.(mp3|aac|ogg|flac|m4a|wav|opus|pls|wma)$", re.I)

PERMANENT_FAIL_STATUSES = {
    "empty",
    "html_error",
    "invalid_m3u8",
    "m3u8_no_segment",
    "m3u8_vod_endlist",
    "tiny_static_video",
    "audio_only",
    "seg_empty",
    "seg_html_error",
    "seg_tiny_file",
}


def _is_audio_only_url(url: str) -> bool:
    path = urllib.parse.urlsplit(url).path
    return bool(AUDIO_EXT_RE.search(path))


def _is_audio_only_response(resp: object) -> bool:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return False
    ctype = headers.get("Content-Type", "").strip().lower()
    return ctype.startswith("audio/")


def _is_html_error(chunk: bytes) -> bool:
    head_lower = chunk.lstrip().lower()
    return head_lower.startswith((b"<!doctype", b"<html", b"<head", b"<script"))


def _get_response_total_bytes(resp: object) -> int | None:
    """从 Content-Range 或 Content-Length 提取响应资源总字节数（实时推流通常无此头）。"""
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    content_range = headers.get("Content-Range", "")
    if "/" in content_range:
        total_str = content_range.rsplit("/", 1)[-1].strip()
        if total_str.isdigit():
            return int(total_str)
    if getattr(resp, "status", 0) == 200:
        content_length = headers.get("Content-Length", "").strip()
        if content_length.isdigit():
            return int(content_length)
    return None


def _extract_first_hls_uri(playlist_text: str, base_url: str) -> tuple[str | None, bool]:
    """从 M3U8 索引中提取第一条非注释 URI，并判断是否为多码率主索引（Master Playlist）。"""
    is_master = "#EXT-X-STREAM-INF" in playlist_text
    for raw_line in playlist_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        return urllib.parse.urljoin(base_url, line), is_master
    return None, is_master


def _probe_hls_segment(
    playlist_text: str,
    base_url: str,
    timeout: float,
    max_latency_ms: int,
    depth: int = 0,
) -> CheckResult:
    """对 M3U8 进行二级探活：拦截静态点播占位片，并探测首个真实媒体分片是否可读及记录内容指纹。"""
    upper_text = playlist_text.upper()
    if "#EXT-X-ENDLIST" in upper_text or "#EXT-X-PLAYLIST-TYPE:VOD" in upper_text:
        return CheckResult(False, float("inf"), "m3u8_vod_endlist", final_url=base_url)

    next_uri, is_master = _extract_first_hls_uri(playlist_text, base_url)
    if not next_uri:
        return CheckResult(False, float("inf"), "m3u8_no_segment", final_url=base_url)
    if not next_uri.startswith(("http://", "https://")):
        return CheckResult(True, 0.0, "ok", final_url=base_url)

    looks_like_playlist = is_master or ".m3u8" in next_uri.lower().split("?", 1)[0]
    if looks_like_playlist and depth < 2:
        req = urllib.request.Request(next_uri, method="GET", headers={"User-Agent": USER_AGENT})
        start = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if not (200 <= resp.status < 400):
                    return CheckResult(False, float("inf"), f"seg_http_{resp.status}")
                sub_raw = resp.read(16384)
                sub_ms = (time.monotonic() - start) * 1000.0
                if not sub_raw:
                    return CheckResult(False, sub_ms, "seg_empty")
                if _is_html_error(sub_raw):
                    return CheckResult(False, sub_ms, "seg_html_error")
                if sub_ms > max_latency_ms:
                    return CheckResult(False, sub_ms, "seg_slow")
                sub_text = sub_raw.decode("utf-8", errors="ignore")
                if "#extm3u" in sub_text.lower():
                    child = _probe_hls_segment(
                        sub_text, resp.geturl(), timeout, max_latency_ms, depth + 1
                    )
                    return CheckResult(
                        child.ok,
                        sub_ms + child.latency_ms,
                        child.status,
                        final_url=child.final_url or resp.geturl(),
                        content_hash=child.content_hash,
                    )
                return CheckResult(
                    True,
                    sub_ms,
                    "ok",
                    final_url=resp.geturl(),
                    content_hash=hashlib.sha1(sub_raw[:2048]).hexdigest(),
                )
        except urllib.error.HTTPError as err:
            return CheckResult(False, float("inf"), f"seg_http_{err.code}")
        except Exception:
            return CheckResult(False, float("inf"), "seg_error")

    if _is_audio_only_url(next_uri):
        return CheckResult(False, 0.0, "audio_only", final_url=base_url)

    seg_req = urllib.request.Request(
        next_uri,
        method="GET",
        headers={"User-Agent": USER_AGENT, "Range": "bytes=0-2047"},
    )
    start = time.monotonic()
    try:
        with urllib.request.urlopen(seg_req, timeout=timeout) as resp:
            if not (200 <= resp.status < 400):
                return CheckResult(False, float("inf"), f"seg_http_{resp.status}")
            if _is_audio_only_response(resp):
                return CheckResult(False, float("inf"), "audio_only", final_url=base_url)
            total_bytes = _get_response_total_bytes(resp)
            if total_bytes is not None and total_bytes < 16 * 1024:
                return CheckResult(False, float("inf"), "seg_tiny_file")
            seg_chunk = resp.read(2048)
            seg_ms = (time.monotonic() - start) * 1000.0
            if not seg_chunk:
                return CheckResult(False, seg_ms, "seg_empty")
            if _is_html_error(seg_chunk):
                return CheckResult(False, seg_ms, "seg_html_error")
            if seg_ms > max_latency_ms:
                return CheckResult(False, seg_ms, "seg_slow")
            return CheckResult(
                True,
                seg_ms,
                "ok",
                final_url=base_url,
                content_hash=hashlib.sha1(seg_chunk).hexdigest(),
            )
    except urllib.error.HTTPError as err:
        return CheckResult(False, float("inf"), f"seg_http_{err.code}")
    except Exception:
        return CheckResult(False, float("inf"), "seg_error")


def check_stream(url: str, timeout: float, max_latency_ms: int) -> CheckResult:
    """检测直播流 URL 连通性与响应耗时（含 M3U8 二级分片探活、纯音频拦截与静态占位片拦截）。"""
    if not url.startswith(("http://", "https://")):
        return CheckResult(True, 0.0, "ok", final_url=url)
    if _is_audio_only_url(url):
        return CheckResult(False, 0.0, "audio_only", final_url=url)
    is_m3u8_url = ".m3u8" in url.lower().split("?", 1)[0]
    headers = {"User-Agent": USER_AGENT}
    if not is_m3u8_url:
        headers["Range"] = "bytes=0-2047"
    req = urllib.request.Request(url, method="GET", headers=headers)
    start = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if not (200 <= resp.status < 400):
                return CheckResult(False, float("inf"), f"http_{resp.status}")
            final_url = resp.geturl()
            if _is_audio_only_url(final_url) or _is_audio_only_response(resp):
                return CheckResult(False, 0.0, "audio_only", final_url=final_url)
            chunk = resp.read(16384 if is_m3u8_url else 2048)
            elapsed_ms = (time.monotonic() - start) * 1000.0
            if not chunk:
                return CheckResult(False, elapsed_ms, "empty")
            if _is_html_error(chunk):
                return CheckResult(False, elapsed_ms, "html_error")
            head_lower = chunk.lstrip().lower()
            is_hls_body = head_lower.startswith(b"#extm3u")
            if is_m3u8_url and not is_hls_body:
                return CheckResult(False, elapsed_ms, "invalid_m3u8")
            if elapsed_ms > max_latency_ms:
                return CheckResult(False, elapsed_ms, "slow")
            if is_hls_body:
                playlist_text = chunk.decode("utf-8", errors="ignore")
                seg = _probe_hls_segment(playlist_text, final_url, timeout, max_latency_ms)
                return CheckResult(
                    seg.ok,
                    elapsed_ms + seg.latency_ms,
                    seg.status,
                    final_url=seg.final_url or final_url,
                    content_hash=seg.content_hash,
                )
            total_bytes = _get_response_total_bytes(resp)
            if total_bytes is not None and total_bytes < 512 * 1024:
                return CheckResult(False, elapsed_ms, "tiny_static_video", final_url=final_url)
            return CheckResult(
                True,
                elapsed_ms,
                "ok",
                final_url=final_url,
                content_hash=hashlib.sha1(chunk).hexdigest(),
            )
    except urllib.error.HTTPError as err:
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


def filter_placeholder_collisions(
    passed_raw: list[tuple[Channel, CheckResult]],
    threshold: int,
    alias_lookup: dict[str, str],
) -> tuple[list[tuple[Channel, CheckResult]], list[Channel]]:
    """多频道同片指纹碰撞检测：剔除同一跳转地址或同段视频被 >= threshold 个不同频道命中的占位片。"""
    url_channels: dict[str, set[str]] = {}
    hash_channels: dict[str, set[str]] = {}
    for ch, res in passed_raw:
        ch_key = normalize_channel_key(ch.name, alias_lookup=alias_lookup)
        if res.final_url:
            url_channels.setdefault(res.final_url, set()).add(ch_key)
        if res.content_hash:
            hash_channels.setdefault(res.content_hash, set()).add(ch_key)

    bad_final_urls = {u for u, keys in url_channels.items() if len(keys) >= threshold}
    bad_hashes = {h for h, keys in hash_channels.items() if len(keys) >= threshold}

    kept: list[tuple[Channel, CheckResult]] = []
    dropped: list[Channel] = []
    for ch, res in passed_raw:
        if (res.final_url and res.final_url in bad_final_urls) or (
            res.content_hash and res.content_hash in bad_hashes
        ):
            dropped.append(ch)
            continue
        kept.append((ch, res))
    return kept, dropped


def check_streams(
    channels: list[Channel],
    config: dict[str, object],
    alias_lookup: dict[str, str],
    no_cache: bool = False,
) -> list[tuple[Channel, CheckResult]]:
    """并发检测流质量，过滤死链与公共占位片，并更新死链缓存。"""
    timeout = float(config.get("check_timeout_seconds", 3))
    max_latency_ms = int(config.get("max_latency_ms", 2000))
    workers = int(config.get("check_workers", 30))
    dead_cache_hours = float(config.get("dead_cache_hours", 72))
    collision_threshold = int(config.get("placeholder_collision_threshold", 3))
    cache_path = Path(str(config.get("cache_file", "output/stream_cache.json")))

    cache: dict[str, dict[str, object]] = {} if no_cache else load_stream_cache(cache_path)
    now = time.time()
    dead_ttl = dead_cache_hours * 3600.0

    to_check: list[Channel] = []
    skipped_dead = 0
    for ch in channels:
        entry = cache.get(ch.url)
        status = str(entry.get("status", "")) if entry else ""
        is_hard_dead = status in PERMANENT_FAIL_STATUSES or status.startswith(
            ("http_4", "seg_http_4")
        )
        if entry and is_hard_dead and now - float(entry.get("checked_at", 0)) < dead_ttl:
            skipped_dead += 1
            continue
        to_check.append(ch)

    print(
        f"[INFO] 开始测速过滤 (待测={len(to_check)}, 死链缓存跳过={skipped_dead}, "
        f"并发={workers}, 超时={timeout}s, 耗时上限={max_latency_ms}ms)..."
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(
            pool.map(lambda ch: check_stream(ch.url, timeout, max_latency_ms), to_check)
        )

    checked_at = time.time()
    passed_raw: list[tuple[Channel, CheckResult]] = []
    for ch, res in zip(to_check, results):
        cache[ch.url] = {"status": res.status, "checked_at": checked_at}
        if res.ok:
            passed_raw.append((ch, res))

    kept, dropped = filter_placeholder_collisions(
        passed_raw, threshold=collision_threshold, alias_lookup=alias_lookup
    )
    for ch in dropped:
        cache[ch.url] = {"status": "placeholder_collision", "checked_at": checked_at}
    if dropped:
        print(
            f"[INFO] 同片指纹碰撞检测剔除 {len(dropped)} 条疑似公共停播/占位短视频线路"
        )

    if not no_cache:
        save_stream_cache(cache_path, cache, max_age_seconds=dead_ttl * 2)

    return kept
