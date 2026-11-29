"""分组模块：清理装饰符号、按分组/频道名归并标准分组，并提供省市与未知分组兜底。"""

from __future__ import annotations

import re

from .models import Channel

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
    cleaned = clean_group_name(ch.group)
    group_lower = cleaned.lower()

    # 1. 先按原分组名匹配标准分组或省市分组（各省市统一归入「地方频道」）
    mapped_by_group: str | None = None
    for target_group, patterns in group_mapping.items():
        if _matches_any(group_lower, patterns):
            mapped_by_group = target_group
            break
    if mapped_by_group is None and _is_province_text(cleaned):
        mapped_by_group = "地方频道"

    # 2. 按频道名关键词强制归并核心大类（避免港澳台专属卫视被误划到卫视频道）
    if channel_group_mapping:
        name_lower = ch.name.strip().lower()
        for target_group, patterns in channel_group_mapping.items():
            if target_group == "卫视频道" and mapped_by_group == "港澳台":
                continue
            if _matches_any(name_lower, patterns):
                return target_group

    # 3. 省市兜底：未命中核心大类时，若频道名带省/主要城市名，归入「地方频道」
    if mapped_by_group is None and _is_province_text(ch.name):
        return "地方频道"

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
        tokens = {t.strip() for t in re.split(r"[,;/|\s]+", lang) if t.strip()}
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
    result: list[Channel] = []
    for ch in channels:
        group_lower = ch.group.strip().lower()
        if any(eg in group_lower for eg in exclude_groups):
            continue
        name_lower = ch.name.lower()
        if any(kw and kw.lower() in name_lower for kw in exclude_keywords):
            continue
        if group_mapping is not None or channel_group_mapping is not None:
            resolved_group = normalize_group(
                ch,
                group_mapping or {},
                channel_group_mapping=channel_group_mapping,
            )
            if any(eg in resolved_group.lower() for eg in exclude_groups):
                continue
        result.append(ch)
    return result


def apply_grouping(
    channels: list[Channel],
    group_mapping: dict[str, list[str]] | None = None,
    channel_group_mapping: dict[str, list[str]] | None = None,
    exclude_groups: set[str] | None = None,
) -> list[Channel]:
    """将最终保留的有效频道统一归并到标准分组，并确保相同 tvg-id 的多条线路落在同一分组。"""
    result: list[Channel] = []
    group_by_tvg_id: dict[str, str] = {}
    for ch in channels:
        if group_mapping is not None or channel_group_mapping is not None:
            ch.group = normalize_group(
                ch,
                group_mapping or {},
                channel_group_mapping=channel_group_mapping,
            )
            if exclude_groups and any(eg in ch.group.lower() for eg in exclude_groups):
                continue
        if ch.tvg_id:
            if ch.tvg_id in group_by_tvg_id:
                ch.group = group_by_tvg_id[ch.tvg_id]
            else:
                group_by_tvg_id[ch.tvg_id] = ch.group
        result.append(ch)
    return result
