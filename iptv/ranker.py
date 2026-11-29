"""排序与截取最优线路模块：画质+延迟综合排序、统一标准显示名、补齐台标/EPG 并截取 Top-N。"""

from __future__ import annotations

import re

from .dedup import BRACKET_META_RE, normalize_channel_key
from .models import QUALITY_SUFFIX_RE, Channel, CheckResult

QUALITY_PRIORITY: dict[str, int] = {
    "8K": 6,
    "4K": 5,
    "UHD": 5,
    "蓝光": 4,
    "1080P": 3,
    "FHD": 3,
    "超清": 3,
    "1080I": 2,
    "720P": 2,
    "HD": 2,
    "高清": 2,
}


def _quality_score(quality: str) -> int:
    if not quality:
        return 0
    return QUALITY_PRIORITY.get(quality.strip().upper(), QUALITY_PRIORITY.get(quality.strip(), 0))


def _pick_canonical_name(
    key: str,
    channels: list[Channel],
    canonical_names: dict[str, str] | None = None,
) -> str:
    """为同一 key 下的多条线路选出统一的标准显示名。"""
    if canonical_names and key in canonical_names:
        return canonical_names[key]

    # CCTV 标准命名（如 cctv1 -> CCTV1, cctv5+ -> CCTV5+, cctv4k -> CCTV4K）
    if re.fullmatch(r"cctv(?:\d+\+?(?:欧洲|美洲)?|[48]k)", key):
        return "CCTV" + key[4:].upper()

    # 优先选择不带括号与清晰度后缀、且自带台标的最短干净名称
    def _name_rank(ch: Channel) -> tuple[int, int, int, int]:
        has_brackets = 1 if BRACKET_META_RE.search(ch.name) else 0
        has_quality = 1 if QUALITY_SUFFIX_RE.search(ch.name) else 0
        missing_logo = 0 if ch.tvg_logo else 1
        return (has_brackets, has_quality, missing_logo, len(ch.name))

    best = min(channels, key=_name_rank)
    cleaned = BRACKET_META_RE.sub("", best.name).strip()
    return cleaned or best.name


def unify_channel_metadata(
    channels: list[Channel],
    key: str,
    canonical_names: dict[str, str] | None = None,
) -> None:
    """统一同频道多条线路的显示名，并用有台标/EPG ID 的线路补齐缺失项。"""
    if not channels:
        return
    canon_name = _pick_canonical_name(key, channels, canonical_names=canonical_names)
    best_logo = next((ch.tvg_logo for ch in channels if ch.tvg_logo), "")
    best_tvg_id = next((ch.tvg_id for ch in channels if ch.tvg_id), "")

    for ch in channels:
        ch.name = canon_name
        ch.tvg_name = canon_name
        if not ch.tvg_logo and best_logo:
            ch.tvg_logo = best_logo
        if not ch.tvg_id and best_tvg_id:
            ch.tvg_id = best_tvg_id


def rank_and_select(
    candidates: list[tuple[Channel, CheckResult]],
    max_per_channel: int,
    alias_lookup: dict[str, str] | None = None,
    canonical_names: dict[str, str] | None = None,
) -> list[Channel]:
    """在延迟可接受的前提下优先按清晰度（4K/1080P/HD）再按延迟排序，统一元数据并截取最优前 N 条。"""
    grouped_by_channel: dict[str, list[tuple[Channel, float]]] = {}
    order_keys: list[str] = []
    for ch, res in candidates:
        key = normalize_channel_key(ch.name, alias_lookup=alias_lookup)
        if key not in grouped_by_channel:
            grouped_by_channel[key] = []
            order_keys.append(key)
        grouped_by_channel[key].append((ch, res.latency_ms))

    selected: list[Channel] = []
    for key in order_keys:
        items = sorted(
            grouped_by_channel[key],
            key=lambda item: (-_quality_score(item[0].quality), item[1]),
        )
        all_group_channels = [ch for ch, _ in items]
        unify_channel_metadata(all_group_channels, key, canonical_names=canonical_names)
        if max_per_channel > 0:
            items = items[:max_per_channel]
        selected.extend(ch for ch, _ in items)

    print(
        f"[INFO] 按画质与延迟优选后保留 {len(selected)} 条有效线路 (每频道最多 {max_per_channel} 条)"
    )
    return selected
