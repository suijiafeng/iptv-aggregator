"""去重模块：频道名/别名/括号/CCTV 规范化、URL 去重与 final_url 二次去重。"""

from __future__ import annotations

import re

from .models import QUALITY_SUFFIX_RE, Channel, CheckResult

BRACKET_META_RE = re.compile(r"[\(\[（【][^\)\]）】]*[\)\]）】]")
CCTV_NUM_RE = re.compile(r"^cctv0*(\d+\+?)(?:(欧洲|美洲)|[\u4e00-\u9fff]+)?$")


def _basic_channel_key(name: str) -> str:
    """基础频道名规范化：去括号附加说明、去清晰度后缀、去空格横杠并统一 CCTV 编号。"""
    stripped = BRACKET_META_RE.sub("", name.strip())
    stripped = QUALITY_SUFFIX_RE.sub("", stripped.strip())
    cleaned = re.sub(r"[\s\-_·]+", "", stripped).lower()
    if cleaned == "cctv":
        return re.sub(r"[\s\-_·]+", "", BRACKET_META_RE.sub("", name)).lower()
    m = CCTV_NUM_RE.match(cleaned)
    if m:
        num, region = m.group(1), m.group(2) or ""
        return f"cctv{num}{region}"
    return cleaned or name.lower()


def build_alias_lookup(channel_aliases: dict[str, list[str]] | None) -> dict[str, str]:
    """将配置中的 channel_aliases 展开为 {规范化别名: 标准key} 查表字典。"""
    lookup: dict[str, str] = {}
    if not channel_aliases:
        return lookup
    for canonical, aliases in channel_aliases.items():
        canon_key = _basic_channel_key(canonical)
        lookup[canon_key] = canon_key
        for alias in aliases:
            alias_key = _basic_channel_key(alias)
            if alias_key:
                lookup[alias_key] = canon_key
    return lookup


def build_canonical_names(channel_aliases: dict[str, list[str]] | None) -> dict[str, str]:
    """构建 {标准key: 标准显示名} 映射，用于在输出时统一同频道显示名称。"""
    mapping: dict[str, str] = {}
    if not channel_aliases:
        return mapping
    for canonical in channel_aliases:
        canon_key = _basic_channel_key(canonical)
        if canon_key:
            mapping[canon_key] = canonical.strip()
    return mapping


def normalize_channel_key(
    name: str, alias_lookup: dict[str, str] | None = None
) -> str:
    """规范化频道名称用于去重（去括号/清晰度/空格、统一 CCTV 编号与自定义别名）。"""
    key = _basic_channel_key(name)
    if alias_lookup:
        return alias_lookup.get(key, key)
    return key


def dedup_channels(
    channels: list[Channel],
    max_per_channel: int = 0,
    alias_lookup: dict[str, str] | None = None,
) -> list[Channel]:
    """按原始 URL 去重；当 max_per_channel > 0 时按规范化频道名限制单频道条数。"""
    seen_urls: set[str] = set()
    channel_counts: dict[str, int] = {}
    result: list[Channel] = []

    for ch in channels:
        if ch.url in seen_urls:
            continue
        key = normalize_channel_key(ch.name, alias_lookup=alias_lookup)
        count = channel_counts.get(key, 0)
        if max_per_channel > 0 and count >= max_per_channel:
            continue
        seen_urls.add(ch.url)
        channel_counts[key] = count + 1
        result.append(ch)
    return result


def dedup_by_final_url(
    candidates: list[tuple[Channel, CheckResult]],
) -> tuple[list[tuple[Channel, CheckResult]], int]:
    """测速后按最终跳转地址 (final_url) 二次去重，优先保留延迟更低的一条。"""
    ordered = sorted(candidates, key=lambda item: item[1].latency_ms)
    seen_final_urls: set[str] = set()
    kept: list[tuple[Channel, CheckResult]] = []
    dropped = 0

    for ch, res in ordered:
        if res.final_url:
            if res.final_url in seen_final_urls:
                dropped += 1
                continue
            seen_final_urls.add(res.final_url)
        kept.append((ch, res))
    return kept, dropped
