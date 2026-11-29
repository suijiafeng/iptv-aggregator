"""分组模块：清理装饰符号、按分组/频道名归并标准分组，并提供省市与未知分组兜底。"""

from __future__ import annotations

import re

from .models import Channel

PROVINCE_ALIASES: list[tuple[str, tuple[str, ...]]] = [
    ("北京频道", ("北京",)),
    ("天津频道", ("天津",)),
    ("上海频道", ("上海",)),
    ("重庆频道", ("重庆",)),
    ("河北频道", ("河北",)),
    ("山西频道", ("山西",)),
    ("辽宁频道", ("辽宁",)),
    ("吉林频道", ("吉林",)),
    ("黑龙江频道", ("黑龙江", "哈尔滨")),
    ("江苏频道", ("江苏", "南京", "苏州", "无锡", "常州")),
    ("浙江频道", ("浙江", "杭州", "宁波", "温州", "绍兴", "嘉兴")),
    ("安徽频道", ("安徽", "合肥")),
    ("福建频道", ("福建", "福州", "厦门", "泉州")),
    ("江西频道", ("江西", "南昌")),
    ("山东频道", ("山东", "济南", "青岛")),
    ("河南频道", ("河南", "郑州")),
    ("湖北频道", ("湖北", "武汉")),
    ("湖南频道", ("湖南", "长沙")),
    ("广东频道", ("广东", "广州", "深圳", "佛山", "东莞", "珠海", "汕头", "汕尾", "惠州", "中山", "湛江", "茂名", "大湾区")),
    ("海南频道", ("海南", "海口", "三亚")),
    ("四川频道", ("四川", "成都")),
    ("贵州频道", ("贵州", "贵阳")),
    ("云南频道", ("云南", "昆明")),
    ("陕西频道", ("陕西", "西安")),
    ("甘肃频道", ("甘肃", "兰州")),
    ("青海频道", ("青海", "西宁")),
    ("内蒙古频道", ("内蒙古", "内蒙", "呼和浩特")),
    ("广西频道", ("广西", "南宁", "桂林", "柳州")),
    ("西藏频道", ("西藏", "拉萨")),
    ("宁夏频道", ("宁夏", "银川")),
    ("新疆频道", ("新疆", "乌鲁木齐", "兵团")),
]
PROVINCE_GROUP_SET = {grp for grp, _ in PROVINCE_ALIASES}


def clean_group_name(group: str) -> str:
    """清理分组名中的 emoji 和多余装饰符号。"""
    cleaned = re.sub(r"[;,|]+", " ", group)
    cleaned = re.sub(r"[^\w\u4e00-\u9fff/\-·\s]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or "未分类"


def _match_province_group(text: str) -> str | None:
    for target, aliases in PROVINCE_ALIASES:
        if any(alias in text for alias in aliases):
            return target
    return None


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
    """先按原分组名、再按频道名关键词归并到标准分组，并提供省市与未知分组兜底。"""
    cleaned = clean_group_name(ch.group)
    group_lower = cleaned.lower()

    # 1. 先按原分组名匹配标准分组或省市分组
    mapped_by_group: str | None = None
    for target_group, patterns in group_mapping.items():
        if _matches_any(group_lower, patterns):
            mapped_by_group = target_group
            break
    if mapped_by_group is None:
        mapped_by_group = _match_province_group(cleaned)

    # 2. 按频道名关键词强制归并核心大类（避免港澳台专属卫视被误划到卫视频道）
    if channel_group_mapping:
        name_lower = ch.name.strip().lower()
        for target_group, patterns in channel_group_mapping.items():
            if target_group == "卫视频道" and mapped_by_group == "港澳台":
                continue
            if _matches_any(name_lower, patterns):
                return target_group

    # 3. 省市兜底：落在地方/未知分组的频道，若频道名带省/主要城市名，则归入对应省市频道
    if mapped_by_group in (None, "地方频道"):
        prov = _match_province_group(ch.name)
        if prov:
            return prov

    if mapped_by_group is not None:
        return mapped_by_group

    # 4. 最终兜底：未命中的陌生上游分组名不再散落成杂乱分组
    if cleaned in PROVINCE_GROUP_SET or cleaned == "地方频道":
        return cleaned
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
) -> list[Channel]:
    """测速前先按黑名单关键词与原分组名剔除不需要的频道，避免浪费测速耗时。"""
    result: list[Channel] = []
    for ch in channels:
        group_lower = ch.group.strip().lower()
        if any(eg in group_lower for eg in exclude_groups):
            continue
        name_lower = ch.name.lower()
        if any(kw and kw.lower() in name_lower for kw in exclude_keywords):
            continue
        result.append(ch)
    return result


def apply_grouping(
    channels: list[Channel],
    group_mapping: dict[str, list[str]] | None = None,
    channel_group_mapping: dict[str, list[str]] | None = None,
    exclude_groups: set[str] | None = None,
) -> list[Channel]:
    """将最终保留的有效频道统一归并到标准分组。"""
    result: list[Channel] = []
    for ch in channels:
        if group_mapping is not None or channel_group_mapping is not None:
            ch.group = normalize_group(
                ch,
                group_mapping or {},
                channel_group_mapping=channel_group_mapping,
            )
            if exclude_groups and any(eg in ch.group.lower() for eg in exclude_groups):
                continue
        result.append(ch)
    return result
