#!/usr/bin/env python3
"""IPTV 直播源整合工具：拉取多份 M3U/TXT 源、去重、可选测速校验并输出 M3U/TXT。"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
USER_AGENT = "Mozilla/5.0 (compatible; IPTV-Aggregator/1.0)"


@dataclass
class Channel:
    name: str
    url: str
    group: str = "未分类"
    tvg_id: str = ""
    tvg_name: str = ""
    tvg_logo: str = ""
    extra_attrs: dict[str, str] = field(default_factory=dict)

    def to_extinf(self) -> str:
        attrs = []
        if self.tvg_id:
            attrs.append(f'tvg-id="{self.tvg_id}"')
        if self.tvg_name:
            attrs.append(f'tvg-name="{self.tvg_name}"')
        if self.tvg_logo:
            attrs.append(f'tvg-logo="{self.tvg_logo}"')
        attrs.append(f'group-title="{self.group}"')
        for k, v in self.extra_attrs.items():
            attrs.append(f'{k}="{v}"')
        attr_str = " ".join(attrs)
        return f"#EXTINF:-1 {attr_str},{self.name}\n{self.url}"


def fetch_text(source: str, timeout: int = 15) -> str:
    """从本地路径或 HTTP(S) URL 读取文本内容。"""
    path = Path(source)
    if path.exists() and path.is_file():
        return path.read_text(encoding="utf-8", errors="ignore")

    req = urllib.request.Request(source, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return raw.decode("utf-8", errors="ignore")


def parse_m3u(content: str, default_group: str) -> list[Channel]:
    """解析标准 M3U / M3U8 文本。"""
    channels: list[Channel] = []
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    pending_meta: dict[str, str] | None = None
    pending_name = ""

    for line in lines:
        if line.startswith("#EXTINF:"):
            comma_idx = line.rfind(",")
            meta_part = line[:comma_idx] if comma_idx != -1 else line
            pending_name = line[comma_idx + 1 :].strip() if comma_idx != -1 else "未知频道"
            pending_meta = dict(ATTR_RE.findall(meta_part))
        elif line.startswith("#"):
            continue
        elif pending_meta is not None:
            group = pending_meta.pop("group-title", "") or default_group
            tvg_id = pending_meta.pop("tvg-id", "")
            tvg_name = pending_meta.pop("tvg-name", "") or pending_name
            tvg_logo = pending_meta.pop("tvg-logo", "")
            channels.append(
                Channel(
                    name=pending_name,
                    url=line,
                    group=group,
                    tvg_id=tvg_id,
                    tvg_name=tvg_name,
                    tvg_logo=tvg_logo,
                    extra_attrs=pending_meta,
                )
            )
            pending_meta = None
            pending_name = ""
    return channels


def parse_txt(content: str, default_group: str) -> list[Channel]:
    """解析 TVBox / DIYP 常见的 TXT 格式（频道名,URL 与 分组,#genre#）。"""
    channels: list[Channel] = []
    current_group = default_group

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "," not in line:
            continue
        left, right = [part.strip() for part in line.split(",", 1)]
        if right == "#genre#":
            current_group = left or default_group
            continue
        if right.startswith(("http://", "https://", "rtmp://", "rtsp://")):
            # 支持同一行用 # 分隔多个备选源
            for sub_url in right.split("#"):
                sub_url = sub_url.strip()
                if sub_url:
                    channels.append(
                        Channel(
                            name=left,
                            url=sub_url,
                            group=current_group,
                            tvg_name=left,
                        )
                    )
    return channels


def parse_playlist(content: str, default_group: str) -> list[Channel]:
    if "#EXTM3U" in content or "#EXTINF:" in content:
        return parse_m3u(content, default_group)
    return parse_txt(content, default_group)


def check_stream(
    url: str, timeout: float, max_latency_ms: int
) -> tuple[bool, float, str]:
    """检测直播流 URL 连通性与响应耗时，返回 (是否可用, 耗时ms, 状态标签)。"""
    if not url.startswith(("http://", "https://")):
        return True, 0.0, "ok"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": USER_AGENT, "Range": "bytes=0-2047"},
    )
    start = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if not (200 <= resp.status < 400):
                return False, float("inf"), f"http_{resp.status}"
            chunk = resp.read(1024)
            elapsed_ms = (time.monotonic() - start) * 1000.0
            if not chunk:
                return False, elapsed_ms, "empty"
            head_lower = chunk.lstrip().lower()
            if head_lower.startswith((b"<!doctype", b"<html", b"<head", b"<script")):
                return False, elapsed_ms, "html_error"
            if ".m3u8" in url.lower().split("?", 1)[0] and b"#extm3u" not in head_lower:
                return False, elapsed_ms, "invalid_m3u8"
            if elapsed_ms > max_latency_ms:
                return False, elapsed_ms, "slow"
            return True, elapsed_ms, "ok"
    except urllib.error.HTTPError as err:
        return False, float("inf"), f"http_{err.code}"
    except Exception:
        return False, float("inf"), "error"


def load_stream_cache(cache_path: Path) -> dict[str, dict[str, object]]:
    """读取流地址测速状态缓存。"""
    if not cache_path.exists():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_stream_cache(
    cache_path: Path, cache: dict[str, dict[str, object]], max_age_seconds: float
) -> None:
    """清理过期条目并保存流地址测速状态缓存。"""
    now = time.time()
    pruned = {
        url: entry
        for url, entry in cache.items()
        if isinstance(entry, dict) and now - float(entry.get("checked_at", 0)) < max_age_seconds
    }
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(pruned, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def normalize_channel_key(name: str) -> str:
    """规范化频道名称用于去重（忽略空格、横杠与清晰度后缀）。"""
    cleaned = re.sub(r"[\s\-_]+", "", name).lower()
    cleaned = re.sub(r"(hd|fhd|uhd|4k|8k|高清|超清|蓝光)$", "", cleaned)
    return cleaned or name.lower()


def merge_channels(
    channels: list[Channel],
    exclude_keywords: list[str],
    exclude_groups: set[str],
    max_per_channel: int,
) -> list[Channel]:
    """按 URL 与规范化频道名去重、过滤关键词/分组并限制单频道最大源数量。"""
    seen_urls: set[str] = set()
    channel_counts: dict[str, int] = {}
    result: list[Channel] = []

    for ch in channels:
        group_lower = ch.group.strip().lower()
        if any(eg in group_lower for eg in exclude_groups):
            continue
        name_lower = ch.name.lower()
        if any(kw and kw.lower() in name_lower for kw in exclude_keywords):
            continue
        if ch.url in seen_urls:
            continue
        key = normalize_channel_key(ch.name)
        count = channel_counts.get(key, 0)
        if max_per_channel > 0 and count >= max_per_channel:
            continue
        seen_urls.add(ch.url)
        channel_counts[key] = count + 1
        result.append(ch)
    return result


def write_outputs(channels: list[Channel], epg_urls: list[str], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)

    # 输出 M3U
    epg_attr = f' x-tvg-url="{",".join(epg_urls)}"' if epg_urls else ""
    m3u_lines = [f"#EXTM3U{epg_attr}"]
    m3u_lines.extend(ch.to_extinf() for ch in channels)
    (out_dir / "playlist.m3u").write_text("\n".join(m3u_lines) + "\n", encoding="utf-8")

    # 输出 TXT（按分组聚合）
    grouped: dict[str, list[Channel]] = {}
    for ch in channels:
        grouped.setdefault(ch.group, []).append(ch)

    txt_lines: list[str] = []
    for group, items in grouped.items():
        txt_lines.append(f"{group},#genre#")
        for ch in items:
            txt_lines.append(f"{ch.name},{ch.url}")
        txt_lines.append("")
    (out_dir / "playlist.txt").write_text("\n".join(txt_lines), encoding="utf-8")


def is_allowed_channel(
    ch: Channel,
    allowed_groups: set[str],
    allowed_languages: set[str],
) -> bool:
    """判断频道是否属于英文、中文、粤语或日语范畴。"""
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

    # 分组本身含中文时保留；纯英文分组名需命中 allowed_groups，避免把译成中文名的俄/乌等频道放进来
    if re.search(r"[\u4e00-\u9fff]", ch.group):
        return True
    if not ch.group or group_lower in {"未分类", "other", "others", "general", "mtv"}:
        return bool(re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", ch.name))
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="整合多份 IPTV 直播源为 M3U 与 TXT")
    parser.add_argument("-c", "--config", default="sources.json", help="配置文件路径")
    parser.add_argument("-o", "--output", default="output", help="输出目录")
    parser.add_argument("--check", action="store_true", help="开启流地址连通性检测")
    parser.add_argument("--no-cache", action="store_true", help="忽略死链缓存，强制全量重测")
    args = parser.parse_args()

    config_path = Path(args.config)
    config = json.loads(config_path.read_text(encoding="utf-8"))

    allowed_groups = {g.lower() for g in config.get("allowed_groups", [])}
    allowed_languages = {l.lower() for l in config.get("allowed_languages", [])}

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
            if filter_lang and (allowed_groups or allowed_languages):
                before = len(parsed)
                parsed = [
                    ch
                    for ch in parsed
                    if is_allowed_channel(ch, allowed_groups, allowed_languages)
                ]
                print(f"[OK] {name}: 解析 {before} 条，语言/地区过滤后保留 {len(parsed)} 条")
            else:
                print(f"[OK] {name}: 解析到 {len(parsed)} 条频道")
            all_channels.extend(parsed)
        except Exception as exc:
            print(f"[WARN] {name}: 拉取失败 ({exc})")

    exclude_groups = {g.strip().lower() for g in config.get("exclude_groups", [])}
    max_per_channel = int(config.get("max_sources_per_channel", 10))
    # 若开启测速，先不限制单频道数量，等测速过滤并按耗时排序后再截取前 N 条最快线路
    merged = merge_channels(
        all_channels,
        exclude_keywords=config.get("exclude_keywords", []),
        exclude_groups=exclude_groups,
        max_per_channel=0 if args.check else max_per_channel,
    )
    print(f"[INFO] 去重过滤后剩余 {len(merged)} 条频道")

    if args.check and merged:
        timeout = float(config.get("check_timeout_seconds", 3))
        max_latency_ms = int(config.get("max_latency_ms", 2000))
        workers = int(config.get("check_workers", 30))
        dead_cache_hours = float(config.get("dead_cache_hours", 72))
        cache_path = Path(config.get("cache_file", "output/stream_cache.json"))
        cache: dict[str, dict[str, object]] = (
            {} if args.no_cache else load_stream_cache(cache_path)
        )
        now = time.time()
        dead_ttl = dead_cache_hours * 3600.0

        # 仅对明确死链做长缓存，避免临时网络抖动导致好源被误跳过
        permanent_fail_statuses = {"empty", "html_error", "invalid_m3u8"}
        to_check: list[Channel] = []
        skipped_dead = 0
        for ch in merged:
            entry = cache.get(ch.url)
            status = str(entry.get("status", "")) if entry else ""
            is_hard_dead = status in permanent_fail_statuses or status.startswith("http_4")
            if (
                entry
                and is_hard_dead
                and now - float(entry.get("checked_at", 0)) < dead_ttl
            ):
                skipped_dead += 1
                continue
            to_check.append(ch)

        print(
            f"[INFO] 开始测速过滤 (待测={len(to_check)}, 死链缓存跳过={skipped_dead}, "
            f"并发={workers}, 超时={timeout}s, 耗时上限={max_latency_ms}ms)..."
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(
                pool.map(
                    lambda ch: check_stream(ch.url, timeout, max_latency_ms), to_check
                )
            )

        checked_at = time.time()
        passed = []
        for ch, (ok, latency, status) in zip(to_check, results):
            cache[ch.url] = {"status": status, "checked_at": checked_at}
            if ok:
                passed.append((ch, latency))

        if not args.no_cache:
            save_stream_cache(cache_path, cache, max_age_seconds=dead_ttl * 2)

        # 同频道按延迟从低到高排序，仅保留前 max_per_channel 条最快线路
        grouped_by_channel: dict[str, list[tuple[Channel, float]]] = {}
        order_keys: list[str] = []
        for ch, latency in passed:
            key = normalize_channel_key(ch.name)
            if key not in grouped_by_channel:
                grouped_by_channel[key] = []
                order_keys.append(key)
            grouped_by_channel[key].append((ch, latency))

        merged = []
        for key in order_keys:
            items = sorted(grouped_by_channel[key], key=lambda item: item[1])
            if max_per_channel > 0:
                items = items[:max_per_channel]
            # 优选出最快的线路后反序排列，使响应最快的线路排在最后
            items.reverse()
            merged.extend(ch for ch, _ in items)
        print(
            f"[INFO] 测速并按延迟优选后保留 {len(merged)} 条有效线路 (每频道最多 {max_per_channel} 条)"
        )

    min_channels = int(config.get("min_channels_to_write", 50))
    out_dir = Path(args.output)
    if (out_dir / "playlist.m3u").exists() and len(merged) < min_channels:
        print(
            f"[WARN] 本次有效线路仅 {len(merged)} 条（低于保护阈值 {min_channels}），"
            "为防止上游异常清空列表，已保留原有输出文件。"
        )
        return

    write_outputs(merged, config.get("epg_urls", []), out_dir)
    print(f"[DONE] 已生成:\n  - {out_dir / 'playlist.m3u'}\n  - {out_dir / 'playlist.txt'}")


if __name__ == "__main__":
    main()
