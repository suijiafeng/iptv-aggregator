#!/usr/bin/env python3
"""IPTV 直播源整合工具：拉取 → 过滤 → 去重与分组 → 检测和优选 → 输出。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.error import HTTPError

from iptv import (
    Channel,
    apply_grouping,
    build_alias_lookup,
    build_canonical_names,
    check_streams,
    dedup_by_final_url,
    dedup_channels,
    fetch_text,
    filter_excluded_channels,
    is_allowed_channel,
    parse_playlist,
    rank_and_select,
    verify_with_ffprobe,
    write_outputs,
)
from iptv.dedup import qualify_local_channel
from iptv.ranker import resolve_conflicting_tvg_ids
from iptv.source_policy import (
    SUPPLEMENTAL_ATTR,
    backup_reduction_warning,
    channel_count,
    extend_retention_baseline,
    is_excluded_host,
    normalize_excluded_hosts,
    read_retention_baseline,
    refresh_retained_channels,
    snapshot_warning,
    stream_url_allowed,
    supplemental_channels,
)


def collect_channels(config: dict[str, object]) -> list[Channel]:
    """按配置拉取并解析所有启用的上游播放列表。"""
    allowed_groups = {str(g).lower() for g in config.get("allowed_groups", [])}  # type: ignore[union-attr]
    allowed_languages = {str(l).lower() for l in config.get("allowed_languages", [])}  # type: ignore[union-attr]

    all_channels: list[Channel] = []
    for src in config.get("sources", []):  # type: ignore[union-attr]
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
            if filter_lang and (allowed_groups or allowed_languages):
                before = len(parsed)
                parsed = [
                    ch
                    for ch in parsed
                    if is_allowed_channel(ch, allowed_groups, allowed_languages)
                ]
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
    parser.add_argument("--check", action="store_true", help="开启流地址连通性检测")
    parser.add_argument("--ffprobe", action="store_true", help="对初筛通过的线路使用 ffprobe 校验真实视频轨与分辨率")
    cache_options = parser.add_mutually_exclusive_group()
    cache_options.add_argument("--no-cache", action="store_true", help="全量重测，不读写缓存")
    cache_options.add_argument("--refresh-cache", action="store_true", help="全量重测并更新缓存")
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
    exclude_groups = {g.strip().lower() for g in config.get("exclude_groups", [])}
    group_mapping = config.get("group_mapping", {})
    channel_group_mapping = config.get("channel_group_mapping", {})
    alias_lookup = build_alias_lookup(config.get("channel_aliases"))
    canonical_names = build_canonical_names(config.get("channel_aliases"))
    max_per_channel = int(config.get("max_sources_per_channel", 10))

    # 1. 拉取解析
    channels = collect_channels(config)

    # 公共订阅不应发布采集服务器自身的回环或局域网地址。
    allow_private_streams = config.get("allow_private_streams") is True
    exclude_hosts = normalize_excluded_hosts(config.get("exclude_hosts"))
    before = len(channels)
    channels = [ch for ch in channels if stream_url_allowed(ch.url, allow_private=allow_private_streams)]
    if before != len(channels):
        print(f"[INFO] 已排除 {before - len(channels)} 条不可分发或格式无效的线路")
    if exclude_hosts:
        before_hosts = len(channels)
        channels = [ch for ch in channels if not is_excluded_host(ch.url, exclude_hosts)]
        if before_hosts != len(channels):
            print(f"[INFO] 已屏蔽 {before_hosts - len(channels)} 条命中 exclude_hosts 黑名单的线路")

    # 2. 黑名单过滤（测速前剔除无用分类/关键词，含归并后的黑名单分组如地方频道）
    channels = filter_excluded_channels(
        channels,
        exclude_keywords=config.get("exclude_keywords", []),
        exclude_groups=exclude_groups,
        group_mapping=group_mapping,
        channel_group_mapping=channel_group_mapping,
        alias_lookup=alias_lookup,
        canonical_names=canonical_names,
        filter_exceptions=config.get("channel_filter_exceptions", {}),
    )

    # 3. 原始 URL 去重（开启测速时先不限单频道条数，待测速排序后再截取）
    channels = dedup_channels(
        channels,
        max_per_channel=0 if args.check else max_per_channel,
        alias_lookup=alias_lookup,
    )
    print(f"[INFO] 过滤与初筛去重后剩余 {len(channels)} 条频道")

    # 先统一同台线路的分组，避免某条线路探测失败后改变所属分组。
    channels = apply_grouping(
        channels,
        group_mapping=group_mapping,
        channel_group_mapping=channel_group_mapping,
        exclude_groups=exclude_groups,
        alias_lookup=alias_lookup,
        canonical_names=canonical_names,
    )

    # 4. 检测质量 → final_url 二次去重 → 排序并截取最优线路（最快排最前）
    if args.check and channels:
        checked = check_streams(
            channels, config, alias_lookup=alias_lookup,
            no_cache=args.no_cache, refresh_cache=args.refresh_cache,
        )
        if args.ffprobe or config.get("enable_ffprobe") is True:
            checked = verify_with_ffprobe(
                checked,
                workers=int(config.get("ffprobe_workers", 8)),
                timeout=float(config.get("ffprobe_timeout_seconds", 5)),
            )
        checked, dropped_dup = dedup_by_final_url(checked, alias_lookup=alias_lookup)
        if dropped_dup:
            print(f"[INFO] 跳转目标地址 (final_url) 二次去重剔除 {dropped_dup} 条重复线路")
        channels = rank_and_select(
            checked,
            max_per_channel=max_per_channel,
            alias_lookup=alias_lookup,
            canonical_names=canonical_names,
            prefer_ipv4=config.get("prefer_ipv4", True) is not False,
        )

    # 5. 检查发布条件并输出 M3U 与 TXT
    for ch in channels:
        ch.extra_attrs.pop(SUPPLEMENTAL_ATTR, None)
    out_dir = Path(args.output)
    previous_path = out_dir / "playlist.m3u"
    previous_text = previous_path.read_text(encoding="utf-8") if previous_path.is_file() else ""
    previous = parse_playlist(previous_text, "未分类")
    previous = [
        ch for ch in previous
        if stream_url_allowed(ch.url, allow_private=allow_private_streams)
        and not is_excluded_host(ch.url, exclude_hosts)
    ]
    for ch in previous:
        qualify_local_channel(ch, alias_lookup)
    baseline = read_retention_baseline(previous_text) or [
        ch for ch in previous if ch.extra_attrs.get(SUPPLEMENTAL_ATTR) != "1"
    ]
    limits = {
        "min_lines": int(config.get("min_channels_to_write", 50)),
        "min_ratio": float(config.get("min_channel_retention_ratio", 0.60)),
        "min_group_ratio": float(config.get("min_group_retention_ratio", 0.60)),
    }
    if args.check and (backup_warning := backup_reduction_warning(channels, previous, alias_lookup)):
        print(f"[WARN] {backup_warning}，本轮测通线路照常参与发布。")
    warning = snapshot_warning(channels, baseline, aliases=alias_lookup, **limits)
    if warning:
        retained, refreshed = previous, 0
        additions: list[Channel] = []
        if args.check and baseline:
            retained, refreshed = refresh_retained_channels(channels, previous, alias_lookup)
            additions = supplemental_channels(channels, previous + retained, alias_lookup)
        merged = retained + additions
        if (not refreshed and not additions) or snapshot_warning(merged, baseline, aliases=alias_lookup, **limits):
            outcome = "已保留原有输出文件" if previous_path.is_file() else "未生成低质量订阅"
            print(f"[WARN] {warning}，{outcome}。")
            return

        resolve_conflicting_tvg_ids(additions, alias_lookup)
        channels = merged
        print(
            f"[WARN] {warning}，已保留原有频道，更新 {refreshed} 个旧频道的线路，"
            f"补充 {channel_count(additions, alias_lookup)} 个新频道"
            f"（{len(additions)} 条已检测线路）。"
        )
    else:
        resolve_conflicting_tvg_ids(channels, alias_lookup)
        reset_baseline = limits["min_ratio"] == limits["min_group_ratio"] == 0
        baseline = extend_retention_baseline([] if reset_baseline else baseline, channels, alias_lookup)

    write_outputs(
        channels,
        config.get("epg_urls", []),
        out_dir,
        group_order=config.get("group_order", []),
        alias_lookup=alias_lookup,
        channel_priority=config.get("channel_priority", []),
        retention_baseline=baseline,
    )
    print(f"[DONE] 已生成:\n  - {out_dir / 'playlist.m3u'}\n  - {out_dir / 'playlist.txt'}")


if __name__ == "__main__":
    main()
