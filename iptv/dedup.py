"""去重模块：频道名/别名/括号/CCTV 规范化、URL 去重与 final_url 二次去重。"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit, urlunsplit

from .audit import FilterReport
from .models import QUALITY_SUFFIX_RE, Channel, CheckResult

BRACKET_META_RE = re.compile(r"[\(\[（【][^\)\]）】]*[\)\]）】]")
CCTV_NUM_RE = re.compile(r"^cctv0*(\d+\+?)(?:(欧洲|美洲)|[\u4e00-\u9fff]+)?$")
CCTV_CN_RE = re.compile(r"^(?:央视|中央(?:电视台)?)0*(\d+\+?)(?:台|套|频道)?(?:(欧洲|美洲)|[\u4e00-\u9fff]+)?$")
CCTV_CHANNEL_KEY_RE = re.compile(r"cctv(?:\d+\+?(?:欧洲|美洲)?|[48]k)")
IPTV_ORG_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+\.[a-z]{2}(?:@.*)?$")
GENERIC_LOCAL_NAME_RE = re.compile(r"(?:新闻综合|综合新闻|新闻|综合|公共|影视|文艺|经济生活|少儿|都市)(?:电视台|频道|台)?")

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
LOCAL_PLACE_RE = re.compile("|".join(sorted((*PROVINCE_KEYWORDS, "香港", "澳门", "台湾"), key=len, reverse=True)))

# 常见 IPTV 频道名繁体转简体映射表（零外部依赖）
_TRAD_TO_SIMP = str.maketrans(
    "臺衛視電頻鳳劇綜聞資訊東緯來華廣國際亞門灣體樂藝戲動兒愛實紀錄經濟財學語點網無線風雲龍陽漢蘇閩粵贛魯遼陝寧蘭廈萬達開關飛馬鳥魚歡夢麗寶雙傳專業會議場廳園區鎮鄉縣農軍邊遠運連選通進頭頁題類聲聽說讀寫畫書報紙號碼標準藍紅綠黃銀銅鐵鋼長張劉陳楊趙吳鄭孫羅梁謝韓馮蕭鄧許呂盧蔣賈葉閻鐘譚鄒陸顧喬賀賴龔",
    "台卫视电频凤剧综闻资讯东纬来华广国际亚门湾体乐艺戏动儿爱实纪录经济财学语点网无线风云龙阳汉苏闽粤赣鲁辽陕宁兰厦万达开关飞马鸟鱼欢梦丽宝双传专业会议场厅园区镇乡县农军边远运连选通进头页题类声听说读写画书报纸号码标准蓝红绿黄银铜铁钢长张刘陈杨赵吴郑孙罗梁谢韩冯萧邓许吕卢蒋贾叶阎钟谭邹陆顾乔贺赖龚",
)


def to_simplified(text: str) -> str:
    """将常见繁体汉字转为简体，用于跨源去重、黑名单与分组匹配。"""
    return text.translate(_TRAD_TO_SIMP)


def _canonicalize_url(url: str) -> str:
    """Normalize the origin while keeping query ordering and encoding intact."""
    raw = url.strip()
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return raw
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host:
        return raw
    try:
        port = parsed.port
    except ValueError:
        return raw
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = host if (port is None or default_port) else f"{host}:{port}"
    return urlunsplit((scheme, netloc, parsed.path, parsed.query, ""))


def _merge_channel_metadata(target: Channel, source: Channel) -> None:
    """将重复线路上更丰富的元数据补齐到保留线路上，避免先来先得丢台标/EPG/画质。"""
    if not target.tvg_id and source.tvg_id:
        target.tvg_id = source.tvg_id
    if not target.tvg_logo and source.tvg_logo:
        target.tvg_logo = source.tvg_logo
    if not target.quality and source.quality:
        target.quality = source.quality
    for k, v in source.extra_attrs.items():
        if k not in target.extra_attrs and v:
            target.extra_attrs[k] = v


def _basic_channel_key(name: str) -> str:
    """基础频道名规范化：NFKC 与繁简归一、去括号、循环去多重清晰度后缀、去空格横杠并统一 CCTV 编号。"""
    normalized = to_simplified(unicodedata.normalize("NFKC", name.strip()))
    no_brackets = BRACKET_META_RE.sub("", normalized).strip()
    stripped = no_brackets
    while True:
        candidate = QUALITY_SUFFIX_RE.sub("", stripped).strip()
        if candidate == stripped:
            break
        if re.sub(r"[\s\-_·]+", "", candidate).lower() == "cctv":
            # 保留 CCTV4K / CCTV8K 的画质标识作为频道名一部分
            break
        stripped = candidate
    cleaned = re.sub(r"[\s\-_·]+", "", stripped).lower()
    if cleaned == "cctv":
        return re.sub(r"[\s\-_·]+", "", no_brackets).lower()
    m = CCTV_NUM_RE.match(cleaned) or CCTV_CN_RE.match(cleaned)
    if m:
        num, region = m.group(1), m.group(2) or ""
        return f"cctv{num}{region}"
    if cleaned.endswith("卫视频道") and len(cleaned) > 4:
        cleaned = cleaned[:-2]
    return cleaned or normalized.lower()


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


def qualify_local_channel(ch: Channel, alias_lookup: dict[str, str] | None = None) -> None:
    """Keep generic names from conflating stations with different regional evidence."""
    name = _basic_channel_key(ch.name)
    if not GENERIC_LOCAL_NAME_RE.fullmatch(name) or (alias_lookup and name in alias_lookup):
        return

    guide_id = ch.tvg_id.strip()
    for value in (ch.name, ch.tvg_name, guide_id, ch.group):
        locations = LOCAL_PLACE_RE.findall(to_simplified(value))
        if locations:
            ch.name = locations[-1] + name
            break
    else:
        if not IPTV_ORG_ID_RE.fullmatch(guide_id):
            return
        ch.name = f"{name} · {guide_id.split('@', 1)[0]}"

    if not ch.tvg_name or _basic_channel_key(ch.tvg_name) == name:
        ch.tvg_name = ch.name


def _source_key(url: str) -> tuple[str, str, int | None, str]:
    """首次去重只比较协议、主机、端口和原始路径，不改写播放地址。"""
    try:
        parsed = urlsplit(url.strip())
        if parsed.scheme and parsed.hostname:
            scheme = parsed.scheme.lower()
            port = parsed.port
            if port is None:
                port = {"http": 80, "https": 443}.get(scheme)
            return scheme, parsed.hostname.lower(), port, parsed.path
    except ValueError:
        pass
    return "", "", None, url


def source_group(ch: Channel, aliases: dict[str, str] | None) -> tuple[str, tuple[str, str, int | None, str]]:
    return normalize_channel_key(ch.name, aliases), _source_key(ch.url)


def dedup_channels(
    channels: list[Channel],
    max_per_channel: int = 0,
    alias_lookup: dict[str, str] | None = None,
    *,
    report: FilterReport | None = None,
    keep_variants: bool = False,
) -> list[Channel]:
    """按频道和入口地址去重。测速前保留查询参数不同的候选线路。"""
    seen_urls = {}
    channel_counts: dict[str, int] = {}
    result: list[Channel] = []

    for ch in channels:
        qualify_local_channel(ch, alias_lookup)
        key, origin = source_group(ch, alias_lookup)
        variant = _canonicalize_url(ch.url) if keep_variants else ""
        norm_url = (key, origin, variant)
        existing = seen_urls.get(norm_url)
        if existing is not None:
            _merge_channel_metadata(existing, ch)
            if report:
                report.record(ch, "去重", "原始地址重复")
            continue
        count = channel_counts.get(key, 0)
        if max_per_channel > 0 and count >= max_per_channel:
            if report:
                report.record(ch, "优选", "超过线路上限")
            continue
        seen_urls[norm_url] = ch
        channel_counts[key] = count + 1
        result.append(ch)
    return result


def dedup_by_final_url(
    candidates: list[tuple[Channel, CheckResult]],
    alias_lookup: dict[str, str] | None = None,
    *,
    report: FilterReport | None = None,
) -> tuple[list[tuple[Channel, CheckResult]], int]:
    """测速后按 (频道, 规范化 final_url) 二次去重，优先保留延迟更低的一条并合并元数据与探测信息。"""
    ordered = sorted(candidates, key=lambda item: item[1].latency_ms)
    seen_final_urls: dict[tuple[str, str], tuple[Channel, CheckResult]] = {}
    kept: list[tuple[Channel, CheckResult]] = []
    dropped = 0

    for ch, res in ordered:
        qualify_local_channel(ch, alias_lookup)
        if res.final_url:
            ch_key = normalize_channel_key(ch.name, alias_lookup=alias_lookup)
            dedup_key = (ch_key, _canonicalize_url(res.final_url))
            existing = seen_final_urls.get(dedup_key)
            if existing is not None:
                existing_ch, existing_res = existing
                _merge_channel_metadata(existing_ch, ch)
                if not existing_res.detected_quality and res.detected_quality:
                    existing_res.detected_quality = res.detected_quality
                if res.speed_kbps > existing_res.speed_kbps:
                    existing_res.speed_kbps = res.speed_kbps
                if res.stability_streak > existing_res.stability_streak:
                    existing_res.stability_streak = res.stability_streak
                if report:
                    report.record(ch, "去重", "跳转地址重复")
                dropped += 1
                continue
            seen_final_urls[dedup_key] = (ch, res)
        kept.append((ch, res))
    return kept, dropped
