"""HLS 主列表、媒体列表和分片探测。"""

from __future__ import annotations

import hashlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace

from .media_http import (
    MEDIA_PROBE_BYTES, _calc_speed_kbps, _get_response_total_bytes,
    _is_audio_only_response, _is_audio_only_url, _is_html_error,
    _is_non_media_response, _open_with_range_fallback, _quality_from_stream_inf,
)
from .models import USER_AGENT, CheckResult
from .source_policy import stream_url_allowed

HLS_ATTRIBUTE_RE = re.compile(r'([A-Z0-9-]+)=(?:"([^"]*)"|([^,]*))(?:,|$)', re.I)
HLS_RENDITION_TYPES = ("AUDIO", "VIDEO", "SUBTITLES", "CLOSED-CAPTIONS")
MAX_HLS_VARIANTS = 3
MAX_HLS_SEGMENT_ATTEMPTS = 2
MAX_HLS_REQUESTS = 12
MAX_HLS_DEPTH = 2
HLS_PLAYLIST_BYTES = 65536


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
            size = attrs.get("RESOLUTION", "").lower()
            if re.fullmatch(r"[1-9]\d{0,4}x[1-9]\d{0,4}", size):
                result.manifest_size = size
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
                media_sample=seg_chunk if media_type == "VIDEO" else b"",
                speed_kbps=_calc_speed_kbps(len(seg_chunk), read_seconds),
                hops=1,
            )
    except urllib.error.HTTPError as err:
        err.close()
        return CheckResult(False, float("inf"), f"seg_http_{err.code}")
    except Exception:
        return CheckResult(False, float("inf"), "seg_error")
