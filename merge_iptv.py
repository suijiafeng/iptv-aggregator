#!/usr/bin/env python3
"""IPTV 直播源整合工具：拉取 → 过滤 → 去重与分组 → 检测和优选 → 输出。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.error import HTTPError

from iptv import (
    Channel, apply_grouping, check_streams, dedup_by_final_url, dedup_channels,
    fetch_text, parse_playlist, rank_and_select,
)
from iptv.audit import FilterReport
from iptv.filters import FilterPolicy
from iptv.publish import publish
from iptv.resolution import enrich_resolutions


def collect_channels(config: dict, policy: FilterPolicy) -> list[Channel]:
    """按配置拉取并解析所有启用的上游播放列表。"""
    all_channels: list[Channel] = []
    for src in config.get("sources", []):
        if not src.get("enabled", True):
            continue
        name = src.get("name", src["url"])
        default_group = src.get("default_group", "未分类")
        filter_lang = src.get("filter_language", False)
        try:
            content = fetch_text(src["url"])
            parsed = parse_playlist(content, default_group)
            if not parsed:
                print(f"[WARN] {name}: 上游响应中没有解析到频道")
                continue
            if filter_lang and policy.language:
                before = len(parsed)
                parsed = [ch for ch in parsed if policy.language_allowed(ch)]
                status = "OK" if parsed else "WARN"
                print(f"[{status}] {name}: 解析 {before} 条，语言/地区过滤后保留 {len(parsed)} 条")
            else:
                print(f"[OK] {name}: 解析到 {len(parsed)} 条频道")
            all_channels.extend(parsed)
        except HTTPError as exc:
            exc.close()
            print(f"[WARN] {name}: 拉取失败 (HTTP {exc.code})")
        except Exception as exc:
            print(f"[WARN] {name}: 拉取失败 ({exc})")
    return all_channels


def main() -> None:
    parser = argparse.ArgumentParser(description="整合多份 IPTV 直播源为 M3U 与 TXT")
    parser.add_argument("-c", "--config", default="sources.json", help="配置文件路径")
    parser.add_argument("-o", "--output", default="output", help="输出目录")
    parser.add_argument("--check", action=argparse.BooleanOptionalAction, default=None, help="开启或关闭线路检测")
    parser.add_argument("--filter-report", action="store_true", help="输出过滤明细 filter_report.jsonl")
    parser.add_argument("--ffprobe", action="store_true", help="对初筛通过的线路使用 ffprobe 校验真实视频轨与分辨率")
    cache_options = parser.add_mutually_exclusive_group()
    cache_options.add_argument("--no-cache", action="store_true", help="不读写缓存，按采集顺序尝试候选")
    cache_options.add_argument("--refresh-cache", action="store_true", help="允许重测缓存死链并更新缓存")
    parser.add_argument(
        "--max-latency",
        type=int,
        default=None,
        help="覆盖配置中的 max_latency_ms（毫秒），适用于海外 Actions 机房适当放宽阈值",
    )
    args = parser.parse_args()

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    if args.max_latency is not None:
        config["max_latency_ms"] = args.max_latency
    check = config.get("enable_stream_check", False) if args.check is None else args.check
    report = FilterReport(args.filter_report)
    policy = FilterPolicy(config, report)
    alias_lookup = policy.aliases
    canonical_names = policy.names
    max_per_channel = int(config.get("max_sources_per_channel", 10))
    channels = policy.filter(collect_channels(config, policy), "上游")

    # 原始 URL 去重（开启测速时先不限单频道条数，待测速排序后再截取）
    channels = dedup_channels(
        channels,
        max_per_channel=0 if check else max_per_channel,
        keep_variants=check,
        alias_lookup=alias_lookup, report=report,
    )
    print(f"[INFO] 过滤与初筛去重后剩余 {len(channels)} 条频道")

    # 先统一同台线路的分组，避免某条线路探测失败后改变所属分组。
    channels = apply_grouping(
        channels,
        group_mapping=policy.mapping,
        channel_group_mapping=policy.channel_mapping,
        alias_lookup=alias_lookup,
        canonical_names=canonical_names,
    )

    # 地方频道补全地名后可能命中新规则，复核最终名称和分组。
    channels = policy.content(channels, "分组后", grouped=True)

    # 检测质量、跳转去重和线路优选。
    out_dir = Path(args.output)
    if check and channels:
        checked = check_streams(
            channels, config, alias_lookup=alias_lookup,
            report=report, no_cache=args.no_cache, refresh_cache=args.refresh_cache,
            ffprobe=args.ffprobe or config.get("enable_ffprobe") is True,
        )
        enrich_resolutions(
            checked, config, out_dir, alias_lookup,
            no_cache=args.no_cache, refresh_cache=args.refresh_cache,
        )
        prefer_ipv4 = config.get("prefer_ipv4", True) is not False
        checked, dropped_dup = dedup_by_final_url(
            checked, report=report, alias_lookup=alias_lookup, prefer_ipv4=prefer_ipv4,
        )
        if dropped_dup:
            print(f"[INFO] 跳转目标地址 (final_url) 二次去重剔除 {dropped_dup} 条重复线路")
        channels = rank_and_select(
            checked, report=report,
            max_per_channel=max_per_channel,
            preferred_hosts=int(config.get("preferred_hosts_per_channel", 3)),
            alias_lookup=alias_lookup,
            canonical_names=canonical_names,
            prefer_ipv4=prefer_ipv4,
        )

    publish(channels, config, out_dir, policy, check)
    report.finish(out_dir)


if __name__ == "__main__":
    main()
