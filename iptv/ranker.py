"""排序与截取最优线路模块：画质+延迟综合排序、统一标准显示名、补齐台标/EPG 并截取 Top-N。"""

from __future__ import annotations

import ipaddress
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

QUALITY_PRIORITY: dict[str, int] = {
    "8K": 6,
    "4K": 5,
    "UHD": 5,
    "超高清": 5,
    "蓝光": 4,
    "1080P": 3,
    "FHD": 3,
    "超清": 3,
    "1080I": 2,
    "720P": 2,
    "HD": 2,
    "高清": 2,
}

# 每高一级画质给予的等效延迟加分（毫秒）：避免高延迟“假高清”压倒极速流畅源
QUALITY_LATENCY_BONUS_MS = 80.0
LOW_SPEED_KBPS = 200.0
LOW_SPEED_PENALTY_MS = 300.0
MAX_SPEED_BONUS_MS = 120.0
IPV6_LITERAL_PENALTY_MS = 150.0
STABILITY_BONUS_PER_STREAK_MS = 10.0
MAX_STABILITY_BONUS_MS = 100.0


def _is_ipv6_literal_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").strip()
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).version == 6
    except ValueError:
        return False


def _quality_score(quality: str) -> int:
    if not quality:
        return 0
    return QUALITY_PRIORITY.get(quality.strip().upper(), QUALITY_PRIORITY.get(quality.strip(), 0))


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


def _route_sort_key(
    item: tuple[Channel, CheckResult], *, prefer_ipv4: bool = True
) -> tuple[float, float, float]:
    """综合单跳延迟、实测吞吐速率、画质与 IPv4 兼容性打分。"""
    ch, res = item
    per_hop_ms = res.latency_ms / max(res.hops, 1)
    quality_bonus = _quality_score(ch.quality) * QUALITY_LATENCY_BONUS_MS
    speed_adjust = 0.0
    if res.speed_kbps > 0:
        if res.speed_kbps < LOW_SPEED_KBPS:
            speed_adjust = LOW_SPEED_PENALTY_MS
        else:
            speed_adjust = -min(res.speed_kbps / 100.0, MAX_SPEED_BONUS_MS)
    ipv6_penalty = IPV6_LITERAL_PENALTY_MS if (prefer_ipv4 and _is_ipv6_literal_url(ch.url)) else 0.0
    stability_bonus = min(max(res.stability_streak, 0) * STABILITY_BONUS_PER_STREAK_MS, MAX_STABILITY_BONUS_MS)
    effective_ms = per_hop_ms - quality_bonus - stability_bonus + speed_adjust + ipv6_penalty
    return (effective_ms, per_hop_ms, res.latency_ms)


def _select_diverse_routes(items: list[tuple[Channel, CheckResult]], limit: int) -> list[Channel]:
    """按综合排序结果优先覆盖不同 Host 以提升容灾，再用同 Host 备选补足至 limit 条。"""
    if limit <= 0 or len(items) <= limit:
        return [ch for ch, _ in items]
    primary: list[Channel] = []
    overflow: list[Channel] = []
    seen_hosts: set[str] = set()
    for ch, _ in items:
        host = (urlsplit(ch.url).hostname or "").lower()
        if host and host not in seen_hosts:
            seen_hosts.add(host)
            primary.append(ch)
        else:
            overflow.append(ch)
    return (primary + overflow)[:limit]


def rank_and_select(
    candidates: list[tuple[Channel, CheckResult]],
    max_per_channel: int,
    alias_lookup: dict[str, str] | None = None,
    canonical_names: dict[str, str] | None = None,
    prefer_ipv4: bool = True,
    *,
    report: FilterReport | None = None,
) -> list[Channel]:
    """综合画质、单跳延迟与实测吞吐排序，回填真实探测清晰度，统一元数据并按 Host 多样性截取最优前 N 条。"""
    grouped_by_channel: dict[str, list[tuple[Channel, CheckResult]]] = {}
    order_keys: list[str] = []
    used_playback_urls: set[tuple[str, str]] = set()
    for ch, res in candidates:
        if not res.ok:
            continue
        qualify_local_channel(ch, alias_lookup)
        if res.playback_url:
            ch.url = res.playback_url
        key = normalize_channel_key(ch.name, alias_lookup=alias_lookup)
        playback_url = (key, _canonicalize_url(ch.url))
        if playback_url in used_playback_urls:
            if report:
                report.record(ch, "去重", "播放地址重复")
            continue
        used_playback_urls.add(playback_url)
        if res.detected_quality:
            ch.quality = res.detected_quality
        if key not in grouped_by_channel:
            grouped_by_channel[key] = []
            order_keys.append(key)
        grouped_by_channel[key].append((ch, res))

    selected: list[Channel] = []
    for key in order_keys:
        items = sorted(
            grouped_by_channel[key],
            key=lambda item: _route_sort_key(item, prefer_ipv4=prefer_ipv4),
        )
        all_group_channels = [ch for ch, _ in items]
        unify_channel_metadata(all_group_channels, key, canonical_names=canonical_names)
        routes = _select_diverse_routes(items, max_per_channel)
        if report and len(routes) < len(items):
            kept_urls = {ch.url for ch in routes}
            for ch, _ in items:
                if ch.url not in kept_urls:
                    report.record(ch, "优选", "超过线路上限")
        selected.extend(routes)

    print(
        f"[INFO] 按画质与延迟优选后保留 {len(selected)} 条有效线路 (每频道最多 {max_per_channel} 条)"
    )
    return selected
