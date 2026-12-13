"""媒体请求、响应类型与质量识别。"""

from __future__ import annotations

import re
import time
import urllib.error
import urllib.parse
import urllib.request

from .models import USER_AGENT

AUDIO_EXT_RE = re.compile(r"\.(mp3|aac|ogg|flac|m4a|wav|opus|pls|wma)$", re.I)
STATIC_VOD_EXT_RE = re.compile(r"\.(mp4|mkv|avi|mov|wmv|webm)$", re.I)
HLS_RESOLUTION_RE = re.compile(r"RESOLUTION\s*=\s*(\d+)x(\d+)", re.I)
JSON_OBJ_START_RE = re.compile(rb'^\{\s*"')

NON_MEDIA_CONTENT_TYPES = (
    "text/html",
    "text/plain",
    "application/json",
    "application/xml",
    "text/xml",
    "image/",
)
MEDIA_PROBE_BYTES = 32768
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
    """根据采样读取字节数与耗时估算吞吐速率（kbps，1000 bit/s），样本过小时返回 0。"""
    if byte_count < 8192 or read_seconds <= 0:
        return 0.0
    return byte_count * 8 / 1000 / max(read_seconds, 0.001)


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
