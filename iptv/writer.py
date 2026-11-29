"""M3U 与 TXT 播放列表输出。"""

from __future__ import annotations

from pathlib import Path

from .models import Channel


def write_outputs(
    channels: list[Channel],
    epg_urls: list[str],
    out_dir: Path,
    group_order: list[str] | None = None,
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
