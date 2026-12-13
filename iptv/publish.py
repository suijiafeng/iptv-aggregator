"""发布前检查覆盖率，并在上游缩水时复用合规历史线路。"""

from __future__ import annotations

from pathlib import Path

from .dedup import qualify_local_channel
from .filters import FilterPolicy
from .models import Channel
from .parser import parse_playlist
from .ranker import resolve_conflicting_tvg_ids
from .resolution import report_coverage
from .writer import write_outputs
from .source_policy import (
    SUPPLEMENTAL_ATTR,
    backup_reduction_warning,
    channel_count,
    extend_retention_baseline,
    read_retention_baseline,
    refresh_retained_channels,
    snapshot_warning,
    supplemental_channels,
)


def publish(channels: list[Channel], config: dict, out_dir: Path, policy: FilterPolicy, checked: bool) -> None:
    alias_lookup = policy.aliases
    for ch in channels:
        ch.extra_attrs.pop(SUPPLEMENTAL_ATTR, None)
    previous_path = out_dir / "playlist.m3u"
    previous_text = previous_path.read_text(encoding="utf-8") if previous_path.is_file() else ""
    previous = parse_playlist(previous_text, "未分类")
    previous_count = len(previous)
    previous = policy.filter(previous, "历史")
    removed = previous_count - len(previous)
    for ch in previous:
        qualify_local_channel(ch, alias_lookup)
    reference = read_retention_baseline(previous_text)
    baseline = policy.filter(reference, "基准", baseline=True) if reference else [
        ch for ch in previous if ch.extra_attrs.get(SUPPLEMENTAL_ATTR) != "1"
    ]
    limits = {
        "min_lines": int(config.get("min_channels_to_write", 50)),
        "min_ratio": float(config.get("min_channel_retention_ratio", 0.60)),
        "min_group_ratio": float(config.get("min_group_retention_ratio", 0.60)),
    }
    if checked and (backup_warning := backup_reduction_warning(channels, previous, alias_lookup)):
        print(f"[WARN] {backup_warning}，本轮测通线路照常参与发布。")
    warning = snapshot_warning(channels, baseline, aliases=alias_lookup, **limits)
    if warning:
        retained, refreshed = previous, 0
        additions: list[Channel] = []
        if checked and previous:
            retained, refreshed = refresh_retained_channels(channels, previous, alias_lookup)
            additions = supplemental_channels(channels, previous + retained, alias_lookup)
        merged = retained + additions
        if (not removed and not refreshed and not additions) or snapshot_warning(merged, baseline, aliases=alias_lookup, **limits):
            outcome = "已保留原有输出文件" if previous_path.is_file() else "未生成低质量订阅"
            print(f"[WARN] {warning}，{outcome}。")
            if removed:
                print(f"[WARN] 旧文件仍含 {removed} 条当前策略排除的线路，本次未覆盖。")
            return

        resolve_conflicting_tvg_ids(additions, alias_lookup)
        old_ids = {id(ch) for ch in previous}
        for ch in retained:
            if id(ch) in old_ids:
                policy.report.record(ch, "回退", "沿用旧线路")
        channels = merged
        print(
            f"[WARN] {warning}，已保留合规历史频道，更新 {refreshed} 个旧频道的线路，"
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
        group_country_defaults=config.get("group_country_defaults"),
    )
    report_coverage(channels, alias_lookup)
    print(f"[DONE] 已生成:\n  - {out_dir / 'playlist.m3u'}\n  - {out_dir / 'playlist.txt'}")
