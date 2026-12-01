"""IPTV 聚合核心包：解析 → 分组 → 去重 → 检测质量 → 排序截取最优线路 → 输出。"""

from .checker import (
    check_stream,
    check_streams,
    load_stream_cache,
    save_stream_cache,
    verify_with_ffprobe,
)
from .dedup import (
    build_alias_lookup,
    build_canonical_names,
    dedup_by_final_url,
    dedup_channels,
    normalize_channel_key,
)
from .grouper import (
    apply_grouping,
    clean_group_name,
    filter_excluded_channels,
    is_allowed_channel,
    normalize_group,
)
from .models import Channel, CheckResult, extract_quality
from .parser import fetch_text, parse_m3u, parse_playlist, parse_txt
from .ranker import rank_and_select, unify_channel_metadata
from .writer import write_outputs

__all__ = [
    "Channel",
    "CheckResult",
    "apply_grouping",
    "build_alias_lookup",
    "build_canonical_names",
    "check_stream",
    "check_streams",
    "clean_group_name",
    "dedup_by_final_url",
    "dedup_channels",
    "extract_quality",
    "fetch_text",
    "filter_excluded_channels",
    "is_allowed_channel",
    "load_stream_cache",
    "normalize_channel_key",
    "normalize_group",
    "parse_m3u",
    "parse_playlist",
    "parse_txt",
    "rank_and_select",
    "save_stream_cache",
    "unify_channel_metadata",
    "verify_with_ffprobe",
    "write_outputs",
]
