"""排序与截取最优线路模块：画质+延迟综合排序、统一标准显示名、补齐台标/EPG 并截取 Top-N。"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from .dedup import (
    BRACKET_META_RE,
    CCTV_CHANNEL_KEY_RE,
    IPTV_ORG_ID_RE,
    _canonicalize_url,
    normalize_channel_key,
    qualify_local_channel,
)
from .audit import FilterReport
from .models import QUALITY_SUFFIX_RE, Channel, CheckResult
from .scoring import route_sort_key

SAME_HOST_PENALTY_MS = 100.0


def _pick_best_tvg_id(key: str, channels: list[Channel]) -> str:
    """优先选 iptv-org 规范格式 tvg-id（剥离 @画质 后缀），其次选已有 tvg-id，兜底用规范化 key。"""
    ids = [ch.tvg_id.strip() for ch in channels if ch.tvg_id.strip()]
    for tid in ids:
        if IPTV_ORG_ID_RE.match(tid):
            return tid.split("@", 1)[0]
    if ids:
        return ids[0].split("@", 1)[0]
    return key


def resolve_conflicting_tvg_ids(channels: list[Channel], aliases: dict[str, str]) -> None:
    """A shared guide ID can stay with the station whose name matches it."""
    by_id: dict[str, dict[str, list[Channel]]] = {}
    for ch in channels:
        guide_id = ch.tvg_id.strip()
        if guide_id:
            key = normalize_channel_key(ch.name, aliases)
            by_id.setdefault(guide_id, {}).setdefault(key, []).append(ch)

    conflicts = 0
    for guide_id, stations in by_id.items():
        if len(stations) < 2:
            continue
        conflicts += 1
        owner = normalize_channel_key(guide_id, aliases)
        if owner not in stations and IPTV_ORG_ID_RE.fullmatch(guide_id):
            owner = normalize_channel_key(guide_id.split("@", 1)[0].rsplit(".", 1)[0], aliases)
        for key, routes in stations.items():
            if key != owner:
                for route in routes:
                    route.tvg_id = ""

    if conflicts:
        print(f"[WARN] 处理 {conflicts} 个跨频道重复的节目单 ID，已清除无法确认归属的绑定")


def _pick_canonical_name(
    key: str,
    channels: list[Channel],
    canonical_names: dict[str, str] | None = None,
) -> str:
    """为同一 key 下的多条线路选出统一的标准显示名（清晰度留在 tvg-quality，不混进显示名）。"""
    if canonical_names and key in canonical_names:
        return canonical_names[key]

    # CCTV / CETV 标准命名（如 cctv1 -> CCTV1, cctv5+ -> CCTV5+, cctv4k -> CCTV4K, cetv3 -> CETV3）
    if CCTV_CHANNEL_KEY_RE.fullmatch(key):
        return "CCTV" + key[4:].upper()
    if re.fullmatch(r"cetv\d+", key):
        return "CETV" + key[4:]

    # 优先选择不带括号与清晰度后缀、且自带台标的最短干净名称
    def _name_rank(ch: Channel) -> tuple[int, int, int, int]:
        has_brackets = 1 if BRACKET_META_RE.search(ch.name) else 0
        has_quality = 1 if QUALITY_SUFFIX_RE.search(ch.name) else 0
        missing_logo = 0 if ch.tvg_logo else 1
        return (has_brackets, has_quality, missing_logo, len(ch.name))

    best = min(channels, key=_name_rank)
    cleaned = BRACKET_META_RE.sub("", best.name).strip()
    while True:
        cleaned_no_q = QUALITY_SUFFIX_RE.sub("", cleaned).strip()
        if cleaned_no_q == cleaned or not cleaned_no_q or cleaned_no_q.lower() == "cctv":
            break
        cleaned = cleaned_no_q
    return cleaned or best.name


def unify_channel_metadata(
    channels: list[Channel],
    key: str,
    canonical_names: dict[str, str] | None = None,
) -> None:
    """统一同频道多条线路的 tvg-id、显示名、台标与地区/语言属性，保留每条线路各自的 tvg-quality。"""
    if not channels:
        return
    canon_name = _pick_canonical_name(key, channels, canonical_names=canonical_names)
    best_tvg_id = _pick_best_tvg_id(key, channels)
    best_logo = next((ch.tvg_logo for ch in channels if ch.tvg_logo), "")
    countries = {
        code.strip().upper()
        for ch in channels
        if (code := ch.extra_attrs.get("tvg-country") or ch.extra_attrs.get("country", "")).strip()
    }
    best_country = next(iter(countries)) if len(countries) == 1 else ""
    best_lang = next(
        (ch.extra_attrs.get("tvg-language", "") for ch in channels if ch.extra_attrs.get("tvg-language")),
        "",
    )

    for ch in channels:
        ch.tvg_id = best_tvg_id
        ch.name = canon_name
        ch.tvg_name = canon_name
        if not ch.tvg_logo and best_logo:
            ch.tvg_logo = best_logo
        if best_country and not (ch.extra_attrs.get("tvg-country") or ch.extra_attrs.get("country")):
            ch.extra_attrs["tvg-country"] = best_country
        if best_lang:
            ch.extra_attrs["tvg-language"] = best_lang


def _select_diverse_routes(
    ranked: list[tuple[float, Channel]], limit: int, preferred_hosts: int,
) -> list[Channel]:
    """先选不同主机的最优线路，再按同主机递增惩罚补足剩余位置。"""
    target = min(preferred_hosts, limit) if limit > 0 else preferred_hosts
    primary: list[Channel] = []
    host_counts: dict[str, int] = {}
    adjusted: list[tuple[float, Channel]] = []
    for score, ch in ranked:
        host = (urlsplit(ch.url).hostname or "").lower().rstrip(".")
        if host:
            count = host_counts.get(host, 0)
            score += count * SAME_HOST_PENALTY_MS
            host_counts[host] = count + 1
            if count == 0 and len(primary) < target:
                primary.append(ch)
                continue
        adjusted.append((score, ch))

    # 调整后同分时保持原有综合排名。
    adjusted.sort(key=lambda item: item[0])
    routes = primary + [ch for _, ch in adjusted]
    return routes[:limit] if limit > 0 else routes


def rank_and_select(
    candidates: list[tuple[Channel, CheckResult]],
    max_per_channel: int,
    alias_lookup: dict[str, str] | None = None,
    canonical_names: dict[str, str] | None = None,
    prefer_ipv4: bool = True,
    *,
    preferred_hosts: int = 3,
    report: FilterReport | None = None,
) -> list[Channel]:
    """综合画质、单跳延迟与实测吞吐排序，回填真实探测清晰度，统一元数据并按 Host 多样性截取最优前 N 条。"""
    grouped_by_channel: dict[str, list[tuple[Channel, CheckResult]]] = {}
    for ch, res in candidates:
        if not res.ok:
            continue
        qualify_local_channel(ch, alias_lookup)
        if res.playback_url:
            ch.url = res.playback_url
        if res.detected_quality:
            ch.quality = res.detected_quality
        key = normalize_channel_key(ch.name, alias_lookup=alias_lookup)
        grouped_by_channel.setdefault(key, []).append((ch, res))

    selected: list[Channel] = []
    for key, items in grouped_by_channel.items():
        scored = [(route_sort_key(item, prefer_ipv4=prefer_ipv4), item[0]) for item in items]
        scored.sort(key=lambda item: item[0])
        ranked: list[tuple[float, Channel]] = []
        used_playback_urls: set[str] = set()
        for score, ch in scored:
            url = _canonicalize_url(ch.url)
            if url in used_playback_urls:
                if report:
                    report.record(ch, "去重", "播放地址重复")
                continue
            used_playback_urls.add(url)
            ranked.append((score[0], ch))
        all_group_channels = [ch for _, ch in ranked]
        unify_channel_metadata(all_group_channels, key, canonical_names=canonical_names)
        routes = _select_diverse_routes(ranked, max_per_channel, preferred_hosts)
        if report and len(routes) < len(ranked):
            kept_urls = {ch.url for ch in routes}
            for ch in all_group_channels:
                if ch.url not in kept_urls:
                    report.record(ch, "优选", "超过线路上限")
        selected.extend(routes)

    print(
        f"[INFO] 按画质与延迟优选后保留 {len(selected)} 条有效线路 (每频道最多 {max_per_channel} 条)"
    )
    return selected
