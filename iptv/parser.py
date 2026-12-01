"""播放列表拉取与 M3U / TXT 解析。"""

from __future__ import annotations

import re
import urllib.request
from pathlib import Path

from .models import ATTR_RE, USER_AGENT, Channel, extract_quality


_EXTINF_SEPARATOR = re.compile(r'^(?:[^",]|"[^"]*")*,')
_HLS_TAGS = ("#EXT-X-STREAM-INF:", "#EXT-X-TARGETDURATION:", "#EXT-X-MEDIA-SEQUENCE:")


def fetch_text(source: str, timeout: int = 15) -> str:
    """从本地路径或 HTTP(S) URL 读取文本内容。"""
    path = Path(source)
    if path.exists() and path.is_file():
        return path.read_text(encoding="utf-8", errors="ignore")

    req = urllib.request.Request(source, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return raw.decode("utf-8", errors="ignore")


def parse_m3u(content: str, default_group: str) -> list[Channel]:
    """解析标准 M3U / M3U8 文本。"""
    channels: list[Channel] = []
    lines = [line.strip().lstrip("\ufeff") for line in content.splitlines() if line.strip()]
    # A stream manifest contains media segments or variants, not standalone channels.
    if any(line.upper().startswith(_HLS_TAGS) for line in lines):
        return channels
    pending_meta: dict[str, str] | None = None
    pending_name = ""

    for line in lines:
        if line.startswith("#EXTINF:"):
            separator = _EXTINF_SEPARATOR.match(line)
            comma_idx = separator.end() - 1 if separator else -1
            meta_part = line[:comma_idx] if comma_idx != -1 else line
            pending_name = line[comma_idx + 1 :].strip() if comma_idx != -1 else "未知频道"
            pending_meta = dict(ATTR_RE.findall(meta_part))
        elif line.startswith("#"):
            continue
        elif pending_meta is not None:
            clean_url = line.split("#", 1)[0].strip()
            if not clean_url:
                pending_meta = None
                pending_name = ""
                continue
            group = pending_meta.pop("group-title", "") or default_group
            tvg_id = pending_meta.pop("tvg-id", "")
            tvg_name = pending_meta.pop("tvg-name", "") or pending_name
            tvg_logo = pending_meta.pop("tvg-logo", "")
            quality = pending_meta.pop("tvg-quality", "") or extract_quality(pending_name)
            channels.append(
                Channel(
                    name=pending_name,
                    url=clean_url,
                    group=group,
                    tvg_id=tvg_id,
                    tvg_name=tvg_name,
                    tvg_logo=tvg_logo,
                    quality=quality,
                    extra_attrs=pending_meta,
                )
            )
            pending_meta = None
            pending_name = ""
    return channels


def parse_txt(content: str, default_group: str) -> list[Channel]:
    """解析 TVBox / DIYP 常见的 TXT 格式（频道名,URL 与 分组,#genre#）。"""
    channels: list[Channel] = []
    current_group = default_group

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "," not in line:
            continue
        left, right = [part.strip() for part in line.split(",", 1)]
        if right == "#genre#":
            current_group = left or default_group
            continue
        if right.startswith(("http://", "https://", "rtmp://", "rtsp://")):
            # 支持同一行用 # 分隔多个备选源
            for sub_url in right.split("#"):
                sub_url = sub_url.strip()
                if sub_url:
                    channels.append(
                        Channel(
                            name=left,
                            url=sub_url,
                            group=current_group,
                            tvg_name=left,
                            quality=extract_quality(left),
                        )
                    )
    return channels


def parse_playlist(content: str, default_group: str) -> list[Channel]:
    if "#EXTM3U" in content or "#EXTINF:" in content:
        return parse_m3u(content, default_group)
    return parse_txt(content, default_group)
