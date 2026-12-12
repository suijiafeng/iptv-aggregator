"""质量检测模块：流连通性检测、M3U8 二级分片探活、防假活占位片与死链缓存。"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

from .dedup import normalize_channel_key
from .models import USER_AGENT, Channel, CheckResult
from .source_policy import is_excluded_host, normalize_excluded_hosts, stream_url_allowed

AUDIO_EXT_RE = re.compile(r"\.(mp3|aac|ogg|flac|m4a|wav|opus|pls|wma)$", re.I)
STATIC_VOD_EXT_RE = re.compile(r"\.(mp4|mkv|avi|mov|wmv|webm)$", re.I)
HLS_RESOLUTION_RE = re.compile(r"RESOLUTION\s*=\s*(\d+)x(\d+)", re.I)
HLS_ATTRIBUTE_RE = re.compile(r'([A-Z0-9-]+)=(?:"([^"]*)"|([^,]*))(?:,|$)', re.I)
HLS_RENDITION_TYPES = ("AUDIO", "VIDEO", "SUBTITLES", "CLOSED-CAPTIONS")
JSON_OBJ_START_RE = re.compile(rb'^\{\s*"')

# Only cache a missing root resource for the full TTL. A child playlist or
# segment may be temporary, and 403/429 can be specific to the probe network.
DEAD_CACHE_STATUSES = {"http_404", "http_410"}
NON_MEDIA_CONTENT_TYPES = (
    "text/html",
    "text/plain",
    "application/json",
    "application/xml",
    "text/xml",
    "image/",
)
MAX_HLS_VARIANTS = 3
MAX_HLS_SEGMENT_ATTEMPTS = 2
MAX_HLS_REQUESTS = 12
MAX_HLS_DEPTH = 2
HLS_PLAYLIST_BYTES = 65536
MEDIA_PROBE_BYTES = 16384
MEDIA_PROBE_RANGE = f"bytes=0-{MEDIA_PROBE_BYTES - 1}"


def _open_with_range_fallback(
    url: str, timeout: float, *, use_range: bool, probe_range: str | None = None,
) -> tuple[object, float]:
    """发起 HTTP GET，默认采样 Range 触发 416 时去掉 Range 重试一次。"""
    headers = {"User-Agent": USER_AGENT}
    if use_range:
        headers["Range"] = probe_range or MEDIA_PROBE_RANGE
    req = urllib.request.Request(url, method="GET", headers=headers)
    start = time.monotonic()
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        return resp, (time.monotonic() - start) * 1000.0
    except urllib.error.HTTPError as err:
        if use_range and probe_range is None and err.code == 416:
            err.close()
            retry_req = urllib.request.Request(url, method="GET", headers={"User-Agent": USER_AGENT})
            start = time.monotonic()
            resp = urllib.request.urlopen(retry_req, timeout=timeout)
            return resp, (time.monotonic() - start) * 1000.0
        raise


def _calc_speed_kbps(byte_count: int, read_seconds: float) -> float:
    """根据采样读取字节数与耗时估算吞吐速率（KB/s），样本过小时返回 0。"""
    if byte_count < 8192 or read_seconds <= 0:
        return 0.0
    return (byte_count / 1024.0) / max(read_seconds, 0.001)


def _is_audio_only_url(url: str) -> bool:
    path = urllib.parse.urlsplit(url).path
    return bool(AUDIO_EXT_RE.search(path))


def _is_static_vod_url(url: str) -> bool:
    path = urllib.parse.urlsplit(url).path
    return bool(STATIC_VOD_EXT_RE.search(path))


def _is_audio_only_response(resp: object) -> bool:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return False
    ctype = headers.get("Content-Type", "").strip().lower()
    return ctype.startswith("audio/")


def _is_non_media_response(resp: object) -> bool:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return False
    ctype = headers.get("Content-Type", "").strip().lower()
    return ctype.startswith(NON_MEDIA_CONTENT_TYPES)


PLAIN_ERROR_PREFIXES = (
    b"error",
    b"404",
    b"403",
    b"not found",
    b"forbidden",
    b"access denied",
    b"invalid",
)


def _is_html_error(chunk: bytes) -> bool:
    head_lower = chunk.removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    if head_lower.startswith((b"<!doctype", b"<html", b"<head", b"<script")):
        return True
    if JSON_OBJ_START_RE.match(head_lower):
        return True
    if len(chunk) < 4096 and head_lower.startswith(PLAIN_ERROR_PREFIXES):
        return True
    return False


def _quality_from_height(height: int) -> str:
    if height >= 4320:
        return "8K"
    if height >= 2160:
        return "4K"
    if height >= 1080:
        return "1080P"
    if height >= 720:
        return "720P"
    return ""


def _quality_from_stream_inf(line: str) -> str:
    """从 HLS #EXT-X-STREAM-INF 的 RESOLUTION 属性提取标准清晰度标签。"""
    m = HLS_RESOLUTION_RE.search(line)
    if not m:
        return ""
    return _quality_from_height(int(m.group(2)))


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
            dropped += 1
            continue
        if quality:
            res.detected_quality = quality
        kept.append((ch, res))
    print(f"[INFO] ffprobe 深度校验完成: 保留 {len(kept)} 条，剔除无视频轨/异常流 {dropped} 条")
    return kept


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


def _hls_attributes(line: str) -> dict[str, str]:
    return {
        name.upper(): quoted or bare
        for name, quoted, bare in HLS_ATTRIBUTE_RE.findall(line.partition(":")[2])
    }


@dataclass(frozen=True)
class _HLSResource:
    path: str
    byte_range: tuple[int, int] | None = None


@dataclass(frozen=True)
class _HLSSegment:
    media: _HLSResource
    dependencies: tuple[tuple[str, _HLSResource], ...]


def _hls_resource(path: str, range_value: str | None, previous: _HLSResource | None) -> _HLSResource:
    if range_value is None:
        return _HLSResource(path)
    length, separator, offset = range_value.partition("@")
    if len(length) > 20 or not length.isascii() or not length.isdecimal() or int(length) == 0:
        return _HLSResource("")
    if separator and len(offset) <= 20 and offset.isascii() and offset.isdecimal():
        start = int(offset)
    elif not separator and previous and previous.path == path and previous.byte_range:
        start, prior_length = previous.byte_range
        start += prior_length
    else:
        return _HLSResource("")
    return _HLSResource(path, (start, int(length)))


def _hls_media_segments(lines: list[str]) -> list[_HLSSegment]:
    segments: list[_HLSSegment] = []
    keys: dict[str, str] = {}
    init: _HLSResource | None = None
    init_key: _HLSResource | None = None
    pending_range: str | None = None

    for line in lines:
        tag, _, value = line.partition(":")
        tag = tag.upper()
        if tag == "#EXT-X-KEY":
            attrs = _hls_attributes(line)
            if attrs.get("METHOD", "").upper() == "NONE":
                keys.clear()
            else:
                keys[attrs.get("KEYFORMAT", "identity")] = attrs.get("URI", "")
        elif tag == "#EXT-X-MAP":
            attrs = _hls_attributes(line)
            init = _hls_resource(attrs.get("URI", ""), attrs.get("BYTERANGE"), init)
            init_key = _HLSResource(keys.get("identity", "")) if keys else None
        elif tag == "#EXT-X-BYTERANGE":
            pending_range = value.strip()
        elif line and not line.startswith("#"):
            previous = segments[-1].media if segments else None
            media = _hls_resource(line, pending_range, previous)
            pending_range = None
            dependencies = []
            media_key = _HLSResource(keys.get("identity", "")) if keys else None
            if media_key is not None:
                dependencies.append(("KEY", media_key))
            if init_key is not None and init_key != media_key:
                dependencies.append(("KEY", init_key))
            if init is not None:
                dependencies.append(("INIT", init))
            segments.append(_HLSSegment(media, tuple(dependencies)))

    return segments


def _can_pin_hls_url(source_url: str, target_url: str) -> bool:
    """Only publish a child on the same origin, without a query or credentials."""
    source, target = map(urllib.parse.urlsplit, (source_url, target_url))
    return (
        (source.scheme, source.netloc.lower()) == (target.scheme, target.netloc.lower())
        and not (source.query or target.query or target.fragment or target.username or target.password)
    )


def _probe_hls_master(
    lines: list[str],
    base_url: str,
    timeout: float,
    max_latency_ms: int,
    depth: int,
    remaining: list[int],
    *,
    can_pin: bool,
) -> CheckResult:
    variants: list[tuple[str, dict[str, str], str]] = []
    renditions: dict[tuple[str, str], list[str]] = {}
    pending: str | None = None
    requires_master = False
    for line in lines:
        tag = line.partition(":")[0].upper()
        if tag == "#EXT-X-STREAM-INF":
            pending = line
        elif tag == "#EXT-X-MEDIA":
            attrs = _hls_attributes(line)
            renditions.setdefault((attrs.get("TYPE", ""), attrs.get("GROUP-ID", "")), []).append(
                attrs.get("URI", "")
            )
        elif tag == "#EXT-X-SESSION-KEY":
            requires_master = True
        elif line and not line.startswith("#") and pending is not None:
            variants.append((
                line, _hls_attributes(pending), _quality_from_stream_inf(pending),
            ))
            pending = None

    if not variants:
        return CheckResult(False, float("inf"), "m3u8_no_segment", final_url=base_url)

    best: CheckResult | None = None
    failure: CheckResult | None = None
    checked_renditions: dict[tuple[str, str], bool] = {}
    for path, attrs, quality in variants[:MAX_HLS_VARIANTS]:
        if remaining[0] == 0:
            failure = CheckResult(False, float("inf"), "hls_request_limit")
            break
        result = _probe_hls_uri(path, True, base_url, timeout, max_latency_ms, depth, remaining)
        if not result.ok:
            failure = result
            continue

        if not result.detected_quality:
            result.detected_quality = quality
        referenced = [
            (kind, attrs[kind]) for kind in HLS_RENDITION_TYPES
            if attrs.get(kind) and attrs[kind].upper() != "NONE"
        ]
        if can_pin and not requires_master and not referenced and len(variants) > 1:
            uri = urllib.parse.urljoin(base_url, path)
            if _can_pin_hls_url(base_url, uri) and _can_pin_hls_url(uri, result.final_url):
                return replace(result, playback_url=result.final_url)

        for key in referenced:
            if key in checked_renditions:
                continue
            checked_renditions[key] = key in renditions and all(
                (not track and key[0] != "SUBTITLES") or (
                    track and _probe_hls_uri(
                        track, True, base_url, timeout, max_latency_ms, depth, remaining, media_type=key[0],
                    ).ok
                )
                for track in renditions[key]
            )
        if not all(checked_renditions[key] for key in referenced):
            failure = CheckResult(False, float("inf"), "hls_unavailable_rendition")
            continue
        if best is None:
            best = result

    if best is not None and failure is None and len(variants) <= MAX_HLS_VARIANTS and pending is None:
        return replace(best, final_url=base_url)
    if best is not None:
        return CheckResult(False, float("inf"), "hls_incomplete_master", final_url=base_url)
    return failure or CheckResult(False, float("inf"), "hls_incomplete_master", final_url=base_url)


def _probe_hls_segment(
    playlist_text: str,
    base_url: str,
    timeout: float,
    max_latency_ms: int,
    depth: int = 0,
    remaining: list[int] | None = None,
    *,
    can_pin: bool = False,
    media_type: str = "VIDEO",
) -> CheckResult:
    """Probe a media segment or a playable HLS master within the request budget."""
    upper_text = playlist_text.upper()
    if "#EXT-X-ENDLIST" in upper_text or "#EXT-X-PLAYLIST-TYPE:VOD" in upper_text:
        return CheckResult(False, float("inf"), "m3u8_vod_endlist", final_url=base_url)

    if remaining is None:
        remaining = [MAX_HLS_REQUESTS]

    lines = [line.strip().lstrip("\ufeff") for line in playlist_text.splitlines()]
    if "#EXT-X-STREAM-INF:" in upper_text:
        return _probe_hls_master(
            lines, base_url, timeout, max_latency_ms, depth, remaining, can_pin=can_pin,
        )
    segments = _hls_media_segments(lines)
    if not segments:
        return CheckResult(False, float("inf"), "m3u8_no_segment", final_url=base_url)

    checked_resources: dict[tuple[str, _HLSResource], CheckResult] = {}
    failure = CheckResult(False, float("inf"), "hls_request_limit", final_url=base_url)
    for segment in reversed(segments[-MAX_HLS_SEGMENT_ATTEMPTS:]):
        latency_ms = 0.0
        hops = 0
        for kind, resource in segment.dependencies:
            key = (kind, resource)
            if key not in checked_resources:
                checked_resources[key] = _probe_hls_uri(
                    resource.path, False, base_url, timeout, max_latency_ms, depth, remaining,
                    media_type=kind, byte_range=resource.byte_range,
                )
            result = checked_resources[key]
            if not result.ok:
                failure = replace(result, status=f"hls_{kind.lower()}_{result.status}")
                break
            latency_ms += result.latency_ms
            hops += result.hops
        else:
            result = _probe_hls_uri(
                segment.media.path, False, base_url, timeout, max_latency_ms, depth, remaining,
                media_type=media_type, byte_range=segment.media.byte_range,
            )
            if result.ok:
                return replace(result, latency_ms=result.latency_ms + latency_ms, hops=result.hops + hops)
            failure = result

    return failure


def _probe_hls_uri(
    path: str,
    expect_playlist: bool,
    base_url: str,
    timeout: float,
    max_latency_ms: int,
    depth: int,
    remaining: list[int],
    *,
    media_type: str = "VIDEO",
    byte_range: tuple[int, int] | None = None,
) -> CheckResult:
    if remaining[0] == 0:
        return CheckResult(False, float("inf"), "hls_request_limit", final_url=base_url)
    if not path:
        return CheckResult(False, 0.0, "invalid_hls_uri", final_url=base_url)
    try:
        next_uri = urllib.parse.urljoin(base_url, path)
    except ValueError:
        return CheckResult(False, 0.0, "invalid_hls_uri", final_url=base_url)
    if not next_uri.startswith(("http://", "https://")):
        return CheckResult(False, 0.0, "unsupported_hls_uri", final_url=base_url)
    if not stream_url_allowed(next_uri, allow_private=True):
        return CheckResult(False, 0.0, "invalid_hls_uri", final_url=base_url)

    looks_like_playlist = media_type not in {"KEY", "INIT"} and (
        expect_playlist or ".m3u8" in next_uri.lower().split("?", 1)[0]
    )
    if looks_like_playlist:
        if depth >= MAX_HLS_DEPTH:
            return CheckResult(False, float("inf"), "hls_depth_limit", final_url=base_url)
        remaining[0] -= 1
        start = time.monotonic()
        try:
            req = urllib.request.Request(next_uri, method="GET", headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(HLS_PLAYLIST_BYTES + 1)
                variant_ms = (time.monotonic() - start) * 1000.0
                if not raw:
                    return CheckResult(False, variant_ms, "seg_empty")
                if len(raw) > HLS_PLAYLIST_BYTES:
                    return CheckResult(False, variant_ms, "hls_playlist_too_large")
                if variant_ms > max_latency_ms:
                    return CheckResult(False, variant_ms, "seg_slow")
                body = raw.decode("utf-8-sig", errors="ignore").lstrip()
                if not body.upper().startswith("#EXTM3U"):
                    return CheckResult(False, variant_ms, "invalid_hls_variant")
                variant_url = resp.geturl()
            child = _probe_hls_segment(
                body, variant_url, timeout, max_latency_ms, depth + 1, remaining, media_type=media_type,
            )
            total_ms = variant_ms + child.latency_ms
            total_hops = 1 + child.hops
            if child.ok and total_ms > max_latency_ms * total_hops:
                return CheckResult(False, total_ms, "seg_slow", final_url=child.final_url or variant_url)
            return replace(
                child,
                latency_ms=total_ms,
                final_url=child.final_url or variant_url,
                hops=total_hops,
            )
        except urllib.error.HTTPError as err:
            err.close()
            return CheckResult(False, float("inf"), f"seg_http_{err.code}")
        except Exception:
            return CheckResult(False, float("inf"), "seg_error")

    if media_type == "VIDEO" and _is_audio_only_url(next_uri):
        return CheckResult(False, 0.0, "audio_only", final_url=base_url)

    remaining[0] -= 1
    try:
        sample_bytes = 17 if media_type == "KEY" else MEDIA_PROBE_BYTES
        probe_range = None
        if byte_range is not None:
            start, length = byte_range
            sample_bytes = min(sample_bytes, length)
            probe_range = f"bytes={start}-{start + sample_bytes - 1}"

        resp, ttfb_ms = _open_with_range_fallback(next_uri, timeout, use_range=True, probe_range=probe_range)
        with resp:
            if not (200 <= resp.status < 400):
                return CheckResult(False, float("inf"), f"seg_http_{resp.status}")
            if byte_range is not None:
                range_start = byte_range[0]
                content_range = resp.headers.get("Content-Range", "")
                valid_range = (
                    content_range.startswith(f"bytes {range_start}-") if resp.status == 206 else range_start == 0
                )
                if not valid_range:
                    return CheckResult(False, float("inf"), "seg_range_mismatch", final_url=base_url)
            if media_type == "VIDEO" and _is_audio_only_response(resp):
                return CheckResult(False, float("inf"), "audio_only", final_url=base_url)
            non_media = _is_non_media_response(resp)
            if non_media and media_type not in {"KEY", "SUBTITLES"}:
                return CheckResult(False, float("inf"), "seg_non_media", final_url=base_url)
            total_bytes = _get_response_total_bytes(resp)
            if media_type == "KEY" and total_bytes is not None and total_bytes != 16:
                return CheckResult(False, float("inf"), "invalid_key_length", final_url=base_url)
            if media_type == "VIDEO" and byte_range is None and total_bytes is not None and total_bytes < 16 * 1024:
                return CheckResult(False, float("inf"), "seg_tiny_file")
            read_start = time.monotonic()
            seg_chunk = resp.read(sample_bytes)
            read_seconds = time.monotonic() - read_start
            seg_ms = ttfb_ms + read_seconds * 1000.0
            if not seg_chunk:
                return CheckResult(False, seg_ms, "seg_empty")
            if byte_range is not None and len(seg_chunk) < sample_bytes:
                return CheckResult(False, seg_ms, "seg_range_mismatch", final_url=base_url)
            if media_type == "KEY" and len(seg_chunk) != 16:
                return CheckResult(False, seg_ms, "invalid_key_length", final_url=base_url)
            if _is_html_error(seg_chunk):
                return CheckResult(False, seg_ms, "seg_html_error")
            if media_type == "SUBTITLES" and non_media and not seg_chunk.removeprefix(b"\xef\xbb\xbf").startswith(b"WEBVTT"):
                return CheckResult(False, seg_ms, "seg_non_media")
            if seg_ms > max_latency_ms:
                return CheckResult(False, seg_ms, "seg_slow")
            return CheckResult(
                True,
                seg_ms,
                "ok",
                final_url=base_url,
                content_hash=hashlib.sha1(seg_chunk).hexdigest(),
                speed_kbps=_calc_speed_kbps(len(seg_chunk), read_seconds),
                hops=1,
            )
    except urllib.error.HTTPError as err:
        err.close()
        return CheckResult(False, float("inf"), f"seg_http_{err.code}")
    except Exception:
        return CheckResult(False, float("inf"), "seg_error")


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


EPHEMERAL_QUERY_PARAMS = {
    "t",
    "k",
    "u",
    "a",
    "tm",
    "key",
    "jsbt",
    "jsbk",
    "from",
    "token",
    "sign",
    "sig",
    "auth",
    "authid",
    "ts",
    "timestamp",
    "nonce",
    "expires",
    "expire",
    "wstime",
    "wssecret",
    "seqid",
    "uuid",
    "uid",
    "client_ip",
    "msisdn",
    "securitykey",
    "encrypt",
    "_upt",
}


def _normalize_collision_url(url: str) -> str:
    """Strip ephemeral auth/timestamp query params so signed redirects to the same ad/placeholder stream still collide."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    kept_params = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in EPHEMERAL_QUERY_PARAMS
    ]
    kept_params.sort()
    query = urllib.parse.urlencode(kept_params)
    return urllib.parse.urlunsplit((
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        parsed.path,
        query,
        "",
    ))


GENERIC_URL_STEMS = {
    "index",
    "live",
    "playlist",
    "chunklist",
    "master",
    "stream",
    "play",
    "playurl",
    "video",
    "tv",
    "channel",
    "default",
    "hd",
    "sd",
    "md",
    "fhd",
    "uhd",
    "4k",
    "1080p",
    "720p",
    "480p",
}
SLUG_QUALITY_SUFFIX_RE = re.compile(r"(?:4k|1080p|720p|480p|fhd|uhd|hd|sd|md)$", re.I)


def _normalize_channel_slug(raw: str) -> str:
    """Normalize a URL channel slug (e.g. 'cctv1hd' -> 'cctv1', 'hnwshd' -> 'hnws')."""
    token = re.sub(r"[^a-z0-9]+", "", raw.lower())
    if not token or token in GENERIC_URL_STEMS:
        return ""
    stripped = SLUG_QUALITY_SUFFIX_RE.sub("", token)
    return stripped or token


def _extract_url_channel_slug(url: str, *, allow_numeric: bool = False) -> str:
    """Extract a channel identifier slug from query (?id=...) or path filename."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
        if k.lower() in {"id", "channel", "ch"} and v.strip():
            slug = _normalize_channel_slug(v.strip())
            if not slug or (not allow_numeric and slug.isdigit()):
                return ""
            return slug
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return ""
    filename = parts[-1]
    if filename.lower().endswith((".php", ".asp", ".aspx", ".jsp", ".cgi")):
        return ""
    stem = filename.rsplit(".", 1)[0]
    slug = _normalize_channel_slug(stem)
    if slug and (allow_numeric or not slug.isdigit()):
        return slug
    return ""


def _is_redirect_slug_mismatch(source_url: str, final_url: str) -> bool:
    """Return True when a cross-host redirect rewrites a named channel slug to an unrelated opaque/short stem."""
    if not final_url:
        return False
    try:
        src_host = (urllib.parse.urlsplit(source_url).netloc or "").lower()
        dst_host = (urllib.parse.urlsplit(final_url).netloc or "").lower()
    except ValueError:
        return False
    if not src_host or not dst_host or src_host == dst_host:
        return False
    src_slug = _extract_url_channel_slug(source_url, allow_numeric=False)
    dst_slug = _extract_url_channel_slug(final_url, allow_numeric=True)
    if not src_slug or not dst_slug or len(src_slug) < 3:
        return False
    # Only flag opaque/short ad-pool stems (e.g. '102', '105', 'mkt', 'yss', 'byt');
    # descriptive official slugs (e.g. 'jingjishenghuo', 'dushipindao') are not ad-pool hijacks.
    if not (dst_slug.isdigit() or len(dst_slug) <= 3):
        return False
    return src_slug not in dst_slug and dst_slug not in src_slug


def filter_placeholder_collisions(
    passed_raw: list[tuple[Channel, CheckResult]],
    threshold: int,
    alias_lookup: dict[str, str],
    *,
    host_collision_ratio: float = 0.25,
    host_mismatch_ratio: float = 0.50,
) -> tuple[list[tuple[Channel, CheckResult]], list[Channel]]:
    """多频道同片指纹碰撞检测 + 跳转路径异常检测 + 同主机整站连坐淘汰。"""
    url_channels: dict[str, set[str]] = {}
    hash_channels: dict[str, set[str]] = {}
    normalized_urls: list[str] = []
    ch_keys: list[str] = []
    src_hosts: list[str] = []
    dst_hosts: list[str] = []

    src_host_all: dict[str, set[str]] = {}
    dst_host_all: dict[str, set[str]] = {}
    dst_host_named_redirects: dict[str, set[str]] = {}
    dst_host_mismatches: dict[str, set[str]] = {}
    src_host_named_redirects: dict[str, set[str]] = {}
    src_host_mismatches: dict[str, set[str]] = {}

    for ch, res in passed_raw:
        ch_key = normalize_channel_key(ch.name, alias_lookup=alias_lookup)
        norm_url = _normalize_collision_url(res.final_url) if res.final_url else ""
        src_host = (urllib.parse.urlsplit(ch.url).netloc or "").lower()
        dst_host = (urllib.parse.urlsplit(res.final_url).netloc or "").lower() if res.final_url else ""

        ch_keys.append(ch_key)
        normalized_urls.append(norm_url)
        src_hosts.append(src_host)
        dst_hosts.append(dst_host)

        if src_host:
            src_host_all.setdefault(src_host, set()).add(ch_key)
        if dst_host and dst_host != src_host:
            dst_host_all.setdefault(dst_host, set()).add(ch_key)
            if _extract_url_channel_slug(ch.url, allow_numeric=False):
                dst_host_named_redirects.setdefault(dst_host, set()).add(ch_key)
                src_host_named_redirects.setdefault(src_host, set()).add(ch_key)
                if _is_redirect_slug_mismatch(ch.url, res.final_url):
                    dst_host_mismatches.setdefault(dst_host, set()).add(ch_key)
                    src_host_mismatches.setdefault(src_host, set()).add(ch_key)

        if norm_url:
            url_channels.setdefault(norm_url, set()).add(ch_key)
        if res.content_hash:
            hash_channels.setdefault(res.content_hash, set()).add(ch_key)

    bad_final_urls = {u for u, keys in url_channels.items() if len(keys) >= threshold}
    bad_hashes = {h for h, keys in hash_channels.items() if len(keys) >= threshold}

    # 1) 跳转路径异常整站识别：同一跳转目标/源主机上 >= threshold 个具名频道且 >= 50% 发生无关路径劫持
    bad_dst_hosts: set[str] = set()
    for host, mismatched in dst_host_mismatches.items():
        total_named = len(dst_host_named_redirects.get(host, set()))
        if len(mismatched) >= threshold and total_named > 0 and len(mismatched) / total_named >= host_mismatch_ratio:
            bad_dst_hosts.add(host)

    bad_src_hosts: set[str] = set()
    for host, mismatched in src_host_mismatches.items():
        total_named = len(src_host_named_redirects.get(host, set()))
        if len(mismatched) >= threshold and total_named > 0 and len(mismatched) / total_named >= host_mismatch_ratio:
            bad_src_hosts.add(host)

    # 2) 同片碰撞整站连坐：先标记直接碰撞或命中异常跳转目标的频道，再按主机比例连坐淘汰
    dst_host_bad_channels: dict[str, set[str]] = {}
    for (_, res), ch_key, norm_url, src_host, dst_host in zip(
        passed_raw, ch_keys, normalized_urls, src_hosts, dst_hosts
    ):
        direct_hit = (norm_url and norm_url in bad_final_urls) or (
            res.content_hash and res.content_hash in bad_hashes
        )
        if direct_hit and dst_host and dst_host != src_host:
            dst_host_bad_channels.setdefault(dst_host, set()).add(ch_key)

    for host, bad_keys in dst_host_bad_channels.items():
        total = len(dst_host_all.get(host, set()))
        if len(bad_keys) >= threshold and total > 0 and len(bad_keys) / total >= host_collision_ratio:
            bad_dst_hosts.add(host)

    src_host_bad_channels: dict[str, set[str]] = {}
    for (_, res), ch_key, norm_url, src_host, dst_host in zip(
        passed_raw, ch_keys, normalized_urls, src_hosts, dst_hosts
    ):
        tainted = (
            (norm_url and norm_url in bad_final_urls)
            or (res.content_hash and res.content_hash in bad_hashes)
            or (dst_host and dst_host in bad_dst_hosts)
        )
        if tainted and src_host:
            src_host_bad_channels.setdefault(src_host, set()).add(ch_key)

    for host, bad_keys in src_host_bad_channels.items():
        total = len(src_host_all.get(host, set()))
        if len(bad_keys) >= threshold and total > 0 and len(bad_keys) / total >= host_collision_ratio:
            bad_src_hosts.add(host)

    kept: list[tuple[Channel, CheckResult]] = []
    dropped: list[Channel] = []
    for (ch, res), norm_url, src_host, dst_host in zip(passed_raw, normalized_urls, src_hosts, dst_hosts):
        if (
            (norm_url and norm_url in bad_final_urls)
            or (res.content_hash and res.content_hash in bad_hashes)
            or (dst_host and dst_host in bad_dst_hosts)
            or (src_host and src_host in bad_src_hosts)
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
    *,
    refresh_cache: bool = False,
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
            cache.pop(ch.url, None)
            continue
        if res.ok and res.final_url and _is_redirect_slug_mismatch(ch.url, res.final_url):
            status_counts["redirect_ad_hijack"] += 1
            cache.pop(ch.url, None)
            continue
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
    if dropped:
        print(
            f"[INFO] 同片指纹碰撞检测剔除 {len(dropped)} 条疑似公共停播/占位短视频线路"
        )

    if not no_cache:
        save_stream_cache(cache_path, cache, max_age_seconds=dead_ttl * 2)

    return kept
