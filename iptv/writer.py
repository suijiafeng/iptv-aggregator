"""M3U 与 TXT 播放列表输出。"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import replace
from pathlib import Path

from .dedup import normalize_channel_key
from .models import Channel
from .source_policy import RETENTION_BASELINE_PREFIX


_CCTV_NUMBER = re.compile(r"^cctv([0-9]+)(\+)?(欧洲|美洲)?$")
_NUMBER_PARTS = re.compile(r"([0-9]+)")
_RETENTION_COMMENT_WIDTH = 1000


def _number_order(digits: str) -> tuple[int, str]:
    value = digits.lstrip("0")
    return len(value), value


def _channel_order(key: str) -> tuple:
    """Naturally order names without changing names, identities or route ranking."""
    cctv = _CCTV_NUMBER.fullmatch(key)
    if cctv:
        number, plus, region = cctv.groups()
        return (0, _number_order(number), bool(plus), {None: 0, "欧洲": 1, "美洲": 2}[region])
    if key in ("cctv4k", "cctv8k"):
        return (1, int(key[4]))
    parts = _NUMBER_PARTS.split(key)
    return (2, tuple(
        (1, _number_order(part)) if index % 2 else (0, part)
        for index, part in enumerate(parts)
    ))


def _ordered_routes(
    channels: list[Channel],
    alias_lookup: dict[str, str] | None,
    priority_index: dict[str, int] | None = None,
) -> list[Channel]:
    stations: dict[str, list[Channel]] = {}
    for channel in channels:
        # Use the same station identity as dedup/ranking. NFKC also makes
        # full-width digits sort the same way; it doesn't rewrite output.
        key = normalize_channel_key(channel.name, alias_lookup=alias_lookup)
        stations.setdefault(key, []).append(channel)

    fallback_rank = len(priority_index) if priority_index else 0

    def _station_sort_key(value: str) -> tuple:
        normalized = unicodedata.normalize("NFKC", value).casefold()
        prio = priority_index.get(normalized, fallback_rank) if priority_index else 0
        return (prio, _channel_order(normalized))

    return [
        route
        for key in sorted(stations, key=_station_sort_key)
        for route in stations[key]
    ]


def _m3u_entry(ch: Channel, defaults: dict[str, str]) -> str:
    """只在输出时补全已配置分组；不覆盖上游地区或规范 ID 中的地区。"""
    attrs = ch.extra_attrs
    if not defaults or any(attrs.get(k, "").strip() for k in ("tvg-country", "country")):
        return ch.to_extinf()
    country = defaults.get(ch.group)
    if not country:
        return ch.to_extinf()
    guide = re.fullmatch(r"[A-Za-z0-9_.-]+\.([A-Za-z]{2})(?:@[^@]+)?", ch.tvg_id)
    if guide:
        country = guide[1].upper()
    return replace(ch, extra_attrs={**attrs, "tvg-country": country}).to_extinf()


def write_outputs(
    channels: list[Channel],
    epg_urls: list[str],
    out_dir: Path,
    group_order: list[str] | None = None,
    alias_lookup: dict[str, str] | None = None,
    channel_priority: list[str] | None = None,
    retention_baseline: list[Channel] | None = None,
    group_country_defaults: dict[str, str] | None = None,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)

    priority_index: dict[str, int] | None = None
    if channel_priority:
        priority_index = {}
        for idx, name in enumerate(channel_priority):
            key = unicodedata.normalize(
                "NFKC", normalize_channel_key(name, alias_lookup=alias_lookup)
            ).casefold()
            priority_index.setdefault(key, idx)

    grouped: dict[str, list[Channel]] = {}
    for ch in channels:
        grouped.setdefault(ch.group, []).append(ch)

    if group_order:
        order_index = {g: i for i, g in enumerate(group_order)}
        sorted_groups = sorted(
            grouped.keys(),
            key=lambda g: (order_index.get(g, len(order_index)), g),
        )
    else:
        sorted_groups = list(grouped.keys())

    ordered_channels: list[Channel] = []
    for g in sorted_groups:
        grouped[g] = _ordered_routes(grouped[g], alias_lookup, priority_index=priority_index)
        ordered_channels.extend(grouped[g])

    # 输出 M3U
    epg_attr = f' x-tvg-url="{",".join(epg_urls)}"' if epg_urls else ""
    m3u_lines = [f"#EXTM3U{epg_attr}"]
    if retention_baseline:
        rows = sorted((ch.name, ch.group) for ch in retention_baseline)
        encoded = json.dumps(rows, separators=(",", ":"))
        m3u_lines.extend(
            RETENTION_BASELINE_PREFIX + encoded[start:start + _RETENTION_COMMENT_WIDTH]
            for start in range(0, len(encoded), _RETENTION_COMMENT_WIDTH)
        )
    defaults = group_country_defaults or {}
    m3u_lines.extend(_m3u_entry(ch, defaults) for ch in ordered_channels)
    (out_dir / "playlist.m3u").write_text("\n".join(m3u_lines) + "\n", encoding="utf-8")

    # 输出 TXT（按分组聚合）
    txt_lines: list[str] = []
    for group in sorted_groups:
        txt_lines.append(f"{group},#genre#")
        for ch in grouped[group]:
            txt_lines.append(f"{ch.name},{ch.url}")
        txt_lines.append("")
    (out_dir / "playlist.txt").write_text("\n".join(txt_lines), encoding="utf-8")
