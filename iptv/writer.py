"""M3U 与 TXT 播放列表输出。"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from .dedup import normalize_channel_key
from .models import Channel


_CCTV_NUMBER = re.compile(r"^cctv([0-9]+)(\+)?(欧洲|美洲)?$")
_NUMBER_PARTS = re.compile(r"([0-9]+)")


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
    channels: list[Channel], alias_lookup: dict[str, str] | None
) -> list[Channel]:
    stations: dict[str, list[Channel]] = {}
    for channel in channels:
        # Use the same station identity as dedup/ranking. NFKC also makes
        # full-width digits sort the same way; it doesn't rewrite output.
        key = normalize_channel_key(channel.name, alias_lookup=alias_lookup)
        stations.setdefault(key, []).append(channel)
    return [
        route
        for key in sorted(
            stations,
            key=lambda value: _channel_order(unicodedata.normalize("NFKC", value).casefold()),
        )
        for route in stations[key]
    ]


def write_outputs(
    channels: list[Channel],
    epg_urls: list[str],
    out_dir: Path,
    group_order: list[str] | None = None,
    alias_lookup: dict[str, str] | None = None,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)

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
        grouped[g] = _ordered_routes(grouped[g], alias_lookup)
        ordered_channels.extend(grouped[g])

    # 输出 M3U
    epg_attr = f' x-tvg-url="{",".join(epg_urls)}"' if epg_urls else ""
    m3u_lines = [f"#EXTM3U{epg_attr}"]
    m3u_lines.extend(ch.to_extinf() for ch in ordered_channels)
    (out_dir / "playlist.m3u").write_text("\n".join(m3u_lines) + "\n", encoding="utf-8")

    # 输出 TXT（按分组聚合）
    txt_lines: list[str] = []
    for group in sorted_groups:
        txt_lines.append(f"{group},#genre#")
        for ch in grouped[group]:
            txt_lines.append(f"{ch.name},{ch.url}")
        txt_lines.append("")
    (out_dir / "playlist.txt").write_text("\n".join(txt_lines), encoding="utf-8")
