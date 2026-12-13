"""跳转去重与最终优选共用的线路基础评分，得分越低越优先。"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from .history import WINDOW
from .models import Channel, CheckResult

QUALITY_PRIORITY: dict[str, int] = {
    "8K": 6,
    "4K": 5,
    "UHD": 5,
    "超高清": 5,
    "蓝光": 4,
    "1440P": 4,
    "1080P": 3,
    "FHD": 3,
    "超清": 3,
    "1080I": 2,
    "720P": 2,
    "HD": 2,
    "高清": 2,
    "576P": 1, "576I": 1, "540P": 1, "480P": 1, "480I": 1, "360P": 1,
}

# 每高一级画质给予的等效延迟加分（毫秒）：避免高延迟“假高清”压倒极速流畅源
QUALITY_LATENCY_BONUS_MS = 80.0
IPV6_LITERAL_PENALTY_MS = 150.0
# 估算带宽目标仅参与排序，不作为硬性淘汰条件。
TARGET_KBPS = {0: 1600, 1: 1200, 2: 3000, 3: 6000, 4: 10000, 5: 16000, 6: 32000}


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


def speed_adjustment(speed_kbps: float, level: int) -> float:
    """未测出速度时保持中性。低于目标线性扣分，达到四倍目标时奖励封顶。"""
    if speed_kbps <= 0:
        return 0.0
    ratio = speed_kbps / TARGET_KBPS.get(level, TARGET_KBPS[0])
    if ratio < 1:
        return 300.0 * (1 - ratio)
    return -min(120.0, 40.0 * (ratio - 1))


def stability_adjustment(history: str) -> float:
    """最近十次实际探测，少于三次时中性，样本不足十次按比例缩小影响。"""
    history = history[-WINDOW:]
    if len(history) < 3:
        return 0.0
    rate = history.count("1") / len(history)
    adjustment = (0.7 - rate) * (500 if rate >= 0.7 else 1000)
    return round(min(300.0, adjustment) * len(history) / WINDOW, 3)


def route_sort_key(
    item: tuple[Channel, CheckResult], *, prefer_ipv4: bool = True
) -> tuple[float, float, float]:
    ch, res = item
    per_hop = res.latency_ms / max(res.hops, 1)
    level = _quality_score(res.detected_quality or ch.quality)
    score = (
        0.6 * res.latency_ms + 0.4 * per_hop
        - level * QUALITY_LATENCY_BONUS_MS
        + speed_adjustment(res.speed_kbps, level)
        + stability_adjustment(res.history)
    )
    if prefer_ipv4 and _is_ipv6_literal_url(res.playback_url or ch.url):
        score += IPV6_LITERAL_PENALTY_MS
    return score, res.latency_ms, per_hop
