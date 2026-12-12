"""Public playlist address policy and protection against partial updates."""

from __future__ import annotations

import ipaddress
import json
import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import replace
from urllib.parse import urlsplit

from .dedup import _canonicalize_url, normalize_channel_key
from .models import Channel


SUPPLEMENTAL_ATTR = "x-iptv-supplemental"
RETENTION_BASELINE_PREFIX = "#IPTV-RETENTION-BASELINE:"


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


def normalize_excluded_hosts(hosts: Iterable[str] | None) -> set[str]:
    """Normalize configured blocked hosts (bare hostname/IP or host:port)."""
    if not hosts:
        return set()
    normalized: set[str] = set()
    for raw in hosts:
        item = str(raw).strip().lower().rstrip(".")
        if not item:
            continue
        if "://" in item:
            parsed = urlsplit(item)
            item = (parsed.netloc or parsed.hostname or "").lower().rstrip(".")
        if item:
            normalized.add(item)
    return normalized


def is_excluded_host(url: str, exclude_hosts: set[str] | Iterable[str] | None) -> bool:
    """Return True if URL's host or host:port matches the excluded-hosts list."""
    if not exclude_hosts:
        return False
    blocked = exclude_hosts if isinstance(exclude_hosts, set) else normalize_excluded_hosts(exclude_hosts)
    if not blocked:
        return False
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".").lower()
        netloc = (parsed.netloc or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in blocked or netloc in blocked:
        return True
    return any(host.endswith(f".{entry}") for entry in blocked if ":" not in entry)


def channel_count(channels: list[Channel], aliases: dict[str, str]) -> int:
    """Count distinct channel names, not their alternative playback URLs."""
    return len({key for ch in channels if (key := normalize_channel_key(ch.name, aliases))})


def read_retention_baseline(playlist: str) -> list[Channel]:
    """Read the coverage reference embedded in a published playlist."""
    chunks: list[str] = []
    for line in playlist.splitlines():
        if line.startswith("#EXTINF:"):
            break
        if line.startswith(RETENTION_BASELINE_PREFIX):
            chunks.append(line.removeprefix(RETENTION_BASELINE_PREFIX))
    if not chunks:
        return []
    try:
        rows = json.loads("".join(chunks))
    except ValueError:
        return []
    if not isinstance(rows, list) or not all(
        isinstance(row, list) and len(row) == 2
        and all(isinstance(value, str) for value in row)
        for row in rows
    ):
        return []
    return [Channel(name, "", group) for name, group in rows if name]


def extend_retention_baseline(
    baseline: list[Channel], channels: list[Channel], aliases: dict[str, str]
) -> list[Channel]:
    """Keep approved stations and add stations from the new complete publication."""
    stations: dict[str, Channel] = {}
    for ch in (*baseline, *channels):
        key = normalize_channel_key(ch.name, aliases)
        if key:
            stations.setdefault(key, ch)
    return list(stations.values())


def backup_reduction_warning(
    channels: list[Channel], previous: list[Channel], aliases: dict[str, str]
) -> str | None:
    """Report stations that still play this run but have fewer alternate routes."""
    def routes_by_station(entries: list[Channel]) -> dict[str, set[str]]:
        routes: dict[str, set[str]] = defaultdict(set)
        for ch in entries:
            routes[normalize_channel_key(ch.name, aliases)].add(_canonicalize_url(ch.url))
        return routes

    old = routes_by_station(previous)
    current = routes_by_station(channels)
    reductions = [
        (len(old[key]) - 1, len(routes) - 1)
        for key, routes in current.items()
        if len(old.get(key, ())) > len(routes)
    ]
    if reductions:
        before = sum(old_count for old_count, _ in reductions)
        after = sum(new_count for _, new_count in reductions)
        return f"{len(reductions)} 个频道的备线从 {before} 条减至 {after} 条"
    return None


def refresh_retained_channels(
    channels: list[Channel], previous: list[Channel], aliases: dict[str, str]
) -> tuple[list[Channel], int]:
    """Use checked routes when available while keeping each station in the previous snapshot."""
    previous_by_key: dict[str, list[Channel]] = defaultdict(list)
    url_owners: dict[str, set[str]] = defaultdict(set)
    for ch in previous:
        key = normalize_channel_key(ch.name, aliases)
        previous_by_key[key].append(ch)
        url_owners[_canonicalize_url(ch.url)].add(key)

    checked_by_key: dict[str, list[Channel]] = defaultdict(list)
    checked_urls: set[str] = set()
    for ch in channels:
        key = normalize_channel_key(ch.name, aliases)
        if not key or key not in previous_by_key:
            continue
        url = _canonicalize_url(ch.url)
        owners = url_owners.get(url)
        if url in checked_urls or (owners and key not in owners):
            continue
        checked_urls.add(url)
        checked_by_key[key].append(ch)

    retained: list[Channel] = []
    refreshed = 0
    for key, old_routes in previous_by_key.items():
        checked = checked_by_key.get(key)
        if not checked:
            retained.extend(old_routes)
            continue

        station = next((ch for ch in old_routes if ch.extra_attrs.get(SUPPLEMENTAL_ATTR) != "1"), old_routes[0])
        routes: list[Channel] = []
        for ch in checked:
            attrs = ch.extra_attrs.copy()
            attrs.pop(SUPPLEMENTAL_ATTR, None)
            if station.extra_attrs.get(SUPPLEMENTAL_ATTR) == "1":
                attrs[SUPPLEMENTAL_ATTR] = "1"
            routes.append(replace(
                ch,
                name=station.name,
                group=station.group,
                tvg_id=station.tvg_id,
                tvg_name=station.tvg_name,
                tvg_logo=station.tvg_logo or ch.tvg_logo,
                extra_attrs=attrs,
            ))
        retained.extend(routes)
        if routes != old_routes:
            refreshed += 1

    return retained, refreshed


def supplemental_channels(
    channels: list[Channel], previous: list[Channel], aliases: dict[str, str]
) -> list[Channel]:
    """Select checked routes for new stations without changing retained stations."""
    previous_keys = {normalize_channel_key(ch.name, aliases) for ch in previous}
    used_urls = {_canonicalize_url(ch.url) for ch in previous}
    previous_ids = {ch.tvg_id.strip() for ch in previous if ch.tvg_id.strip()}
    additions = []

    for ch in channels:
        key = normalize_channel_key(ch.name, aliases)
        url = _canonicalize_url(ch.url)
        if not key or key in previous_keys or url in used_urls:
            continue

        used_urls.add(url)
        additions.append(replace(
            ch,
            tvg_id="" if ch.tvg_id.strip() in previous_ids else ch.tvg_id,
            extra_attrs={**ch.extra_attrs, SUPPLEMENTAL_ATTR: "1"},
        ))

    return additions


def _channel_keys_by_group(
    channels: list[Channel], aliases: dict[str, str]
) -> dict[str, set[str]]:
    grouped: dict[str, set[str]] = defaultdict(set)
    for channel in channels:
        key = normalize_channel_key(channel.name, aliases)
        if key:
            grouped[channel.group].add(key)
    return grouped


def snapshot_warning(
    channels: list[Channel],
    previous: list[Channel],
    *,
    min_lines: int,
    min_ratio: float,
    aliases: dict[str, str],
    min_group_ratio: float = 0.60,
) -> str | None:
    if not 0 <= min_ratio <= 1:
        raise ValueError("min_channel_retention_ratio must be between 0 and 1")
    if not 0 <= min_group_ratio <= 1:
        raise ValueError("min_group_retention_ratio must be between 0 and 1")
    if len(channels) < max(1, min_lines):
        return f"有效线路 {len(channels)} 条，低于最低要求 {max(1, min_lines)} 条"
    old_count = channel_count(previous, aliases)
    new_count = channel_count(channels, aliases)
    if new_count < math.ceil(old_count * min_ratio):
        return f"独立频道从 {old_count} 降到 {new_count}，低于 {min_ratio:.0%} 保留阈值"
    if previous and min_group_ratio > 0:
        old_groups = _channel_keys_by_group(previous, aliases)
        new_groups = _channel_keys_by_group(channels, aliases)
        losses = []
        for group, old_keys in old_groups.items():
            retained = len(old_keys & new_groups.get(group, set()))
            if retained < math.ceil(len(old_keys) * min_group_ratio):
                losses.append(f"{group} {retained}/{len(old_keys)}")
        if losses:
            return f"分组频道保留率低于 {min_group_ratio:.0%}：{'、'.join(losses)}"
    return None
