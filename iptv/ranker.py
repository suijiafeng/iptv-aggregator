"""排序与截取最优线路模块：按延迟优选每频道 Top-N 线路。"""

from __future__ import annotations

from .dedup import normalize_channel_key
from .models import Channel, CheckResult


def rank_and_select(
    candidates: list[tuple[Channel, CheckResult]],
    max_per_channel: int,
    alias_lookup: dict[str, str] | None = None,
) -> list[Channel]:
    """同频道按延迟从低到高排序，截取最优前 max_per_channel 条线路。"""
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
        items = sorted(grouped_by_channel[key], key=lambda item: item[1])
        if max_per_channel > 0:
            items = items[:max_per_channel]
        # 优选出最快的线路后反序排列，使响应最快的线路排在最后
        items.reverse()
        selected.extend(ch for ch, _ in items)

    print(
        f"[INFO] 测速并按延迟优选后保留 {len(selected)} 条有效线路 (每频道最多 {max_per_channel} 条)"
    )
    return selected
