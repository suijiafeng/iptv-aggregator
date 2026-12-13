"""核心数据模型与清晰度提取。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .resolution_probe import VideoInfo

USER_AGENT = "Mozilla/5.0 (compatible; IPTV-Aggregator/1.0)"
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
QUALITY_SUFFIX_RE = re.compile(
    r"(?:[\s\-_]*[\(\[（【]?\s*(8k|4k|uhd|fhd|1440p|1080p|1080i|720p|576[pi]|540p|480[pi]|360p|hd|蓝光|超高清|超清|高清)\s*[\)\]）】]?)\s*$",
    re.I,
)


def extract_quality(name: str) -> str:
    """提取频道名末尾的清晰度后缀（如 4K / 1080P / HD / 高清），未命中返回空字符串。"""
    m = QUALITY_SUFFIX_RE.search(name.strip())
    if not m:
        return ""
    tag = m.group(1)
    return tag.upper() if tag.isascii() else tag


@dataclass
class Channel:
    name: str
    url: str
    group: str = "未分类"
    tvg_id: str = ""
    tvg_name: str = ""
    tvg_logo: str = ""
    quality: str = ""
    extra_attrs: dict[str, str] = field(default_factory=dict)

    def to_extinf(self) -> str:
        attrs = []
        if self.tvg_id:
            attrs.append(f'tvg-id="{self.tvg_id}"')
        if self.tvg_name:
            attrs.append(f'tvg-name="{self.tvg_name}"')
        if self.tvg_logo:
            attrs.append(f'tvg-logo="{self.tvg_logo}"')
        if self.quality:
            attrs.append(f'tvg-quality="{self.quality}"')
        attrs.append(f'group-title="{self.group}"')
        for k, v in self.extra_attrs.items():
            attrs.append(f'{k}="{v}"')
        attr_str = " ".join(attrs)
        return f"#EXTINF:-1 {attr_str},{self.name}\n{self.url}"


@dataclass
class CheckResult:
    ok: bool
    latency_ms: float
    status: str
    final_url: str = ""
    content_hash: str = ""
    detected_quality: str = ""
    speed_kbps: float = 0.0  # 千比特/秒，0 表示样本不足
    hops: int = 1
    stability_streak: int = 0
    playback_url: str = ""
    history: str = ""  # 按时间从旧到新，1 成功、0 失败
    media_sample: bytes = field(default=b"", repr=False, compare=False)
    video: VideoInfo | None = None
    manifest_size: str = ""
