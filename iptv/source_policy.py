"""Public playlist address policy and protection against partial updates."""

from __future__ import annotations

import ipaddress
import math
from urllib.parse import urlsplit

from .dedup import normalize_channel_key
from .models import Channel


def stream_url_allowed(url: str, *, allow_private: bool = False) -> bool:
    """Exclude malformed URLs and obvious LAN/loopback entries from public output.

    This is a portability filter, not a DNS or redirect security boundary.
    """
    if any(char.isspace() or ord(char) < 32 for char in url):
        return False
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".").lower()
        # Access this property to reject malformed or out-of-range ports.
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https", "rtmp", "rtsp"} or not host:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if allow_private:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return (
            "." in host
            and not host.endswith((".localhost", ".local", ".lan", ".internal", ".home.arpa"))
            and not all(part.isdigit() or part.startswith("0x") for part in host.split("."))
        )
    return address.is_global and not address.is_multicast


def channel_count(channels: list[Channel], aliases: dict[str, str]) -> int:
    """Count distinct channel names, not their alternative playback URLs."""
    return len({key for ch in channels if (key := normalize_channel_key(ch.name, aliases))})


def snapshot_warning(
    channels: list[Channel],
    previous: list[Channel],
    *,
    min_lines: int,
    min_ratio: float,
    aliases: dict[str, str],
) -> str | None:
    if not 0 <= min_ratio <= 1:
        raise ValueError("min_channel_retention_ratio must be between 0 and 1")
    if len(channels) < max(1, min_lines):
        return f"有效线路 {len(channels)} 条，低于最低要求 {max(1, min_lines)} 条"
    old_count = channel_count(previous, aliases)
    new_count = channel_count(channels, aliases)
    if new_count < math.ceil(old_count * min_ratio):
        return f"独立频道从 {old_count} 降到 {new_count}，低于 {min_ratio:.0%} 保留阈值"
    return None
