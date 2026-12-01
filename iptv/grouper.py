"""分组模块：清理装饰符号、按分组/频道名归并标准分组，并提供省市与未知分组兜底。"""

from __future__ import annotations

import re

from .dedup import normalize_channel_key, to_simplified
from .models import Channel

DATE_PLACEHOLDER_RE = re.compile(r"^\d{4}[-/年]\d{1,2}[-/月]\d{1,2}(?:[\sT]\d{1,2}:\d{2}(?::\d{2})?)?$")
RELIGIOUS_EXACT_RE = re.compile(r"^good(?:\s*\d+)?$", re.I)

PROVINCE_KEYWORDS: tuple[str, ...] = (
    "北京", "天津", "上海", "重庆", "河北", "山西", "辽宁", "吉林", "黑龙江", "哈尔滨",
    "江苏", "南京", "苏州", "无锡", "常州", "浙江", "杭州", "宁波", "温州", "绍兴", "嘉兴",
    "安徽", "合肥", "福建", "福州", "厦门", "泉州", "江西", "南昌", "山东", "济南", "青岛",
    "河南", "郑州", "湖北", "武汉", "湖南", "长沙",
    "广东", "广州", "深圳", "佛山", "东莞", "珠海", "汕头", "汕尾", "惠州", "中山", "湛江", "茂名",
    "海南", "海口", "三亚", "四川", "成都", "贵州", "贵阳", "云南", "昆明",
    "陕西", "西安", "甘肃", "兰州", "青海", "西宁", "内蒙古", "内蒙", "呼和浩特",
    "广西", "南宁", "桂林", "柳州", "西藏", "拉萨", "宁夏", "银川", "新疆", "乌鲁木齐", "兵团",
)


def clean_group_name(group: str) -> str:
    """清理分组名中的 emoji 和多余装饰符号。"""
    cleaned = re.sub(r"[;,|]+", " ", group)
    cleaned = re.sub(r"[^\w\u4e00-\u9fff/\-·\s]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or "未分类"


def _is_province_text(text: str) -> bool:
    return any(kw in text for kw in PROVINCE_KEYWORDS)


def _matches_any(text_lower: str, patterns: list[str]) -> bool:
    for pat in patterns:
        pat_lower = pat.strip().lower()
        if not pat_lower:
            continue
        if pat_lower.isascii():
            if re.search(rf"(?<![a-z0-9]){re.escape(pat_lower)}(?![a-z0-9])", text_lower):
                return True
        elif pat_lower in text_lower:
            return True
    return False


def normalize_group(
    ch: Channel,
    group_mapping: dict[str, list[str]],
    channel_group_mapping: dict[str, list[str]] | None = None,
) -> str:
    """先按原分组名、再按频道名关键词归并到标准分组，各省市频道统一归入地方频道。"""
    cleaned = to_simplified(clean_group_name(ch.group))
    group_lower = cleaned.lower()
    simp_name = to_simplified(ch.name.strip())

    # 1. 先按原分组名匹配标准分组或省市分组（各省市统一归入「地方频道」）
    mapped_by_group: str | None = None
    for target_group, patterns in group_mapping.items():
        if _matches_any(group_lower, patterns):
            mapped_by_group = target_group
            break
    if mapped_by_group is None and _is_province_text(cleaned):
        mapped_by_group = "地方频道"

    # 2. 按频道名关键词强制归并核心大类（避免港澳台专属卫视被误划到卫视频道，但不阻拦明确的内地省市卫视）
    if channel_group_mapping:
        name_lower = simp_name.lower()
        for target_group, patterns in channel_group_mapping.items():
            if target_group == "卫视频道" and mapped_by_group == "港澳台" and not _is_province_text(simp_name):
                continue
            if _matches_any(name_lower, patterns):
                return target_group

    # 3. 省市兜底：未命中核心大类时，若频道名带内地省/主要城市名，归入「地方频道」（避免被上游默认港澳台分组污染）
    if (mapped_by_group is None or mapped_by_group == "港澳台") and _is_province_text(simp_name):
        return "地方频道"

    # 4. 纯英文/日文频道名若仅因上游 group 含 China 被划入「地方频道」，改归「国际海外」
    if mapped_by_group == "地方频道" and not re.search(r"[\u4e00-\u9fff]", simp_name):
        return "国际海外"

    if mapped_by_group is not None:
        return mapped_by_group

    # 4. 最终兜底：未命中的陌生上游分组名不再散落成杂乱分组
    if cleaned == "地方频道":
        return "地方频道"
    if re.search(r"[\u3040-\u30ff]", ch.name) or not re.search(r"[\u4e00-\u9fff]", ch.name):
        return "国际海外"
    return "特色频道"


def is_allowed_channel(
    ch: Channel,
    allowed_groups: set[str],
    allowed_languages: set[str],
) -> bool:
    """判断频道是否属于允许的语言或地区分组。"""
    lang = ch.extra_attrs.get("tvg-language", "").strip().lower()
    if lang:
        raw_tokens = [t.strip() for t in re.split(r"[,;/|\s]+", lang) if t.strip()]
        tokens = set(raw_tokens)
        for t in raw_tokens:
            if "-" in t:
                tokens.add(t.split("-", 1)[0])
        return bool(tokens & allowed_languages)

    group_lower = ch.group.strip().lower()
    for g in allowed_groups:
        if g.isascii():
            if re.search(rf"\b{re.escape(g)}\b", group_lower):
                return True
        elif g in group_lower:
            return True

    if re.search(r"[\u4e00-\u9fff]", ch.group):
        return True
    if not ch.group or group_lower in {"未分类", "other", "others", "general", "mtv"}:
        return bool(re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", ch.name))
    return False


def filter_excluded_channels(
    channels: list[Channel],
    exclude_keywords: list[str],
    exclude_groups: set[str],
    group_mapping: dict[str, list[str]] | None = None,
    channel_group_mapping: dict[str, list[str]] | None = None,
) -> list[Channel]:
    """测速前先按黑名单关键词、原分组名及归并后分组名剔除不需要的频道，避免浪费测速耗时。"""
    exclude_group_list = [to_simplified(g) for g in exclude_groups]
    exclude_kw_list = [to_simplified(kw) for kw in exclude_keywords]
    result: list[Channel] = []
    for ch in channels:
        raw_name = ch.name.strip()
        if DATE_PLACEHOLDER_RE.match(raw_name) or RELIGIOUS_EXACT_RE.match(raw_name):
            continue
        group_lower = to_simplified(ch.group.strip()).lower()
        if exclude_group_list and _matches_any(group_lower, exclude_group_list):
            continue
        name_lower = to_simplified(raw_name).lower()
        if exclude_kw_list and _matches_any(name_lower, exclude_kw_list):
            continue
        if group_mapping is not None or channel_group_mapping is not None:
            resolved_group = normalize_group(
                ch,
                group_mapping or {},
                channel_group_mapping=channel_group_mapping,
            )
            if exclude_group_list and _matches_any(resolved_group.lower(), exclude_group_list):
                continue
        result.append(ch)
    return result


def apply_grouping(
    channels: list[Channel],
    group_mapping: dict[str, list[str]] | None = None,
    channel_group_mapping: dict[str, list[str]] | None = None,
    exclude_groups: set[str] | None = None,
    alias_lookup: dict[str, str] | None = None,
) -> list[Channel]:
    """将最终保留的有效频道统一归并到标准分组，并按多数表决确保同频道多条线路落在同一分组。"""
    exclude_group_list = list(exclude_groups) if exclude_groups else []
    result: list[Channel] = []
    votes_by_identity: dict[str, dict[str, int]] = {}
    identities: list[str] = []
    for ch in channels:
        if group_mapping is not None or channel_group_mapping is not None:
            ch.group = normalize_group(
                ch,
                group_mapping or {},
                channel_group_mapping=channel_group_mapping,
            )
            if exclude_group_list and _matches_any(ch.group.lower(), exclude_group_list):
                continue
        identity = ch.tvg_id or normalize_channel_key(ch.name, alias_lookup=alias_lookup)
        if identity:
            counts = votes_by_identity.setdefault(identity, {})
            counts[ch.group] = counts.get(ch.group, 0) + 1
        identities.append(identity)
        result.append(ch)

    winning_group: dict[str, str] = {
        ident: max(counts.items(), key=lambda item: item[1])[0]
        for ident, counts in votes_by_identity.items()
    }
    for ch, identity in zip(result, identities):
        if identity and identity in winning_group:
            ch.group = winning_group[identity]
    return result
