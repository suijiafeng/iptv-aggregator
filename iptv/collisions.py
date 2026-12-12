"""识别异常跳转和跨频道重复占位内容。"""

from __future__ import annotations

import re
import urllib.parse

from .dedup import normalize_channel_key
from .models import Channel, CheckResult

EPHEMERAL_QUERY_PARAMS = {
    "t",
    "k",
    "u",
    "a",
    "tm",
    "key",
    "jsbt",
    "jsbk",
    "from",
    "token",
    "sign",
    "sig",
    "auth",
    "authid",
    "ts",
    "timestamp",
    "nonce",
    "expires",
    "expire",
    "wstime",
    "wssecret",
    "seqid",
    "uuid",
    "uid",
    "client_ip",
    "msisdn",
    "securitykey",
    "encrypt",
    "_upt",
}


def _normalize_collision_url(url: str) -> str:
    """Strip ephemeral auth/timestamp query params so signed redirects to the same ad/placeholder stream still collide."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    kept_params = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in EPHEMERAL_QUERY_PARAMS
    ]
    kept_params.sort()
    query = urllib.parse.urlencode(kept_params)
    return urllib.parse.urlunsplit((
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        parsed.path,
        query,
        "",
    ))


GENERIC_URL_STEMS = {
    "index",
    "live",
    "playlist",
    "chunklist",
    "master",
    "stream",
    "play",
    "playurl",
    "video",
    "tv",
    "channel",
    "default",
    "hd",
    "sd",
    "md",
    "fhd",
    "uhd",
    "4k",
    "1080p",
    "720p",
    "480p",
}
SLUG_QUALITY_SUFFIX_RE = re.compile(r"(?:4k|1080p|720p|480p|fhd|uhd|hd|sd|md)$", re.I)


def _normalize_channel_slug(raw: str) -> str:
    """Normalize a URL channel slug (e.g. 'cctv1hd' -> 'cctv1', 'hnwshd' -> 'hnws')."""
    token = re.sub(r"[^a-z0-9]+", "", raw.lower())
    if not token or token in GENERIC_URL_STEMS:
        return ""
    stripped = SLUG_QUALITY_SUFFIX_RE.sub("", token)
    return stripped or token


def _extract_url_channel_slug(url: str, *, allow_numeric: bool = False) -> str:
    """Extract a channel identifier slug from query (?id=...) or path filename."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
        if k.lower() in {"id", "channel", "ch"} and v.strip():
            slug = _normalize_channel_slug(v.strip())
            if not slug or (not allow_numeric and slug.isdigit()):
                return ""
            return slug
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return ""
    filename = parts[-1]
    if filename.lower().endswith((".php", ".asp", ".aspx", ".jsp", ".cgi")):
        return ""
    stem = filename.rsplit(".", 1)[0]
    slug = _normalize_channel_slug(stem)
    if slug and (allow_numeric or not slug.isdigit()):
        return slug
    return ""


def _is_redirect_slug_mismatch(source_url: str, final_url: str) -> bool:
    """Return True when a cross-host redirect rewrites a named channel slug to an unrelated opaque/short stem."""
    if not final_url:
        return False
    try:
        src_host = (urllib.parse.urlsplit(source_url).netloc or "").lower()
        dst_host = (urllib.parse.urlsplit(final_url).netloc or "").lower()
    except ValueError:
        return False
    if not src_host or not dst_host or src_host == dst_host:
        return False
    src_slug = _extract_url_channel_slug(source_url, allow_numeric=False)
    dst_slug = _extract_url_channel_slug(final_url, allow_numeric=True)
    if not src_slug or not dst_slug or len(src_slug) < 3:
        return False
    # Only flag opaque/short ad-pool stems (e.g. '102', '105', 'mkt', 'yss', 'byt');
    # descriptive official slugs (e.g. 'jingjishenghuo', 'dushipindao') are not ad-pool hijacks.
    if not (dst_slug.isdigit() or len(dst_slug) <= 3):
        return False
    return src_slug not in dst_slug and dst_slug not in src_slug


def filter_placeholder_collisions(
    passed_raw: list[tuple[Channel, CheckResult]],
    threshold: int,
    alias_lookup: dict[str, str],
    *,
    host_collision_ratio: float = 0.25,
    host_mismatch_ratio: float = 0.50,
) -> tuple[list[tuple[Channel, CheckResult]], list[Channel]]:
    """多频道同片指纹碰撞检测 + 跳转路径异常检测 + 同主机整站连坐淘汰。"""
    url_channels: dict[str, set[str]] = {}
    hash_channels: dict[str, set[str]] = {}
    normalized_urls: list[str] = []
    ch_keys: list[str] = []
    src_hosts: list[str] = []
    dst_hosts: list[str] = []

    src_host_all: dict[str, set[str]] = {}
    dst_host_all: dict[str, set[str]] = {}
    dst_host_named_redirects: dict[str, set[str]] = {}
    dst_host_mismatches: dict[str, set[str]] = {}
    src_host_named_redirects: dict[str, set[str]] = {}
    src_host_mismatches: dict[str, set[str]] = {}

    for ch, res in passed_raw:
        ch_key = normalize_channel_key(ch.name, alias_lookup=alias_lookup)
        norm_url = _normalize_collision_url(res.final_url) if res.final_url else ""
        src_host = (urllib.parse.urlsplit(ch.url).netloc or "").lower()
        dst_host = (urllib.parse.urlsplit(res.final_url).netloc or "").lower() if res.final_url else ""

        ch_keys.append(ch_key)
        normalized_urls.append(norm_url)
        src_hosts.append(src_host)
        dst_hosts.append(dst_host)

        if src_host:
            src_host_all.setdefault(src_host, set()).add(ch_key)
        if dst_host and dst_host != src_host:
            dst_host_all.setdefault(dst_host, set()).add(ch_key)
            if _extract_url_channel_slug(ch.url, allow_numeric=False):
                dst_host_named_redirects.setdefault(dst_host, set()).add(ch_key)
                src_host_named_redirects.setdefault(src_host, set()).add(ch_key)
                if _is_redirect_slug_mismatch(ch.url, res.final_url):
                    dst_host_mismatches.setdefault(dst_host, set()).add(ch_key)
                    src_host_mismatches.setdefault(src_host, set()).add(ch_key)

        if norm_url:
            url_channels.setdefault(norm_url, set()).add(ch_key)
        if res.content_hash:
            hash_channels.setdefault(res.content_hash, set()).add(ch_key)

    bad_final_urls = {u for u, keys in url_channels.items() if len(keys) >= threshold}
    bad_hashes = {h for h, keys in hash_channels.items() if len(keys) >= threshold}

    # 1) 跳转路径异常整站识别：同一跳转目标/源主机上 >= threshold 个具名频道且 >= 50% 发生无关路径劫持
    bad_dst_hosts: set[str] = set()
    for host, mismatched in dst_host_mismatches.items():
        total_named = len(dst_host_named_redirects.get(host, set()))
        if len(mismatched) >= threshold and total_named > 0 and len(mismatched) / total_named >= host_mismatch_ratio:
            bad_dst_hosts.add(host)

    bad_src_hosts: set[str] = set()
    for host, mismatched in src_host_mismatches.items():
        total_named = len(src_host_named_redirects.get(host, set()))
        if len(mismatched) >= threshold and total_named > 0 and len(mismatched) / total_named >= host_mismatch_ratio:
            bad_src_hosts.add(host)

    # 2) 同片碰撞整站连坐：先标记直接碰撞或命中异常跳转目标的频道，再按主机比例连坐淘汰
    dst_host_bad_channels: dict[str, set[str]] = {}
    for (_, res), ch_key, norm_url, src_host, dst_host in zip(
        passed_raw, ch_keys, normalized_urls, src_hosts, dst_hosts
    ):
        direct_hit = (norm_url and norm_url in bad_final_urls) or (
            res.content_hash and res.content_hash in bad_hashes
        )
        if direct_hit and dst_host and dst_host != src_host:
            dst_host_bad_channels.setdefault(dst_host, set()).add(ch_key)

    for host, bad_keys in dst_host_bad_channels.items():
        total = len(dst_host_all.get(host, set()))
        if len(bad_keys) >= threshold and total > 0 and len(bad_keys) / total >= host_collision_ratio:
            bad_dst_hosts.add(host)

    src_host_bad_channels: dict[str, set[str]] = {}
    for (_, res), ch_key, norm_url, src_host, dst_host in zip(
        passed_raw, ch_keys, normalized_urls, src_hosts, dst_hosts
    ):
        tainted = (
            (norm_url and norm_url in bad_final_urls)
            or (res.content_hash and res.content_hash in bad_hashes)
            or (dst_host and dst_host in bad_dst_hosts)
        )
        if tainted and src_host:
            src_host_bad_channels.setdefault(src_host, set()).add(ch_key)

    for host, bad_keys in src_host_bad_channels.items():
        total = len(src_host_all.get(host, set()))
        if len(bad_keys) >= threshold and total > 0 and len(bad_keys) / total >= host_collision_ratio:
            bad_src_hosts.add(host)

    kept: list[tuple[Channel, CheckResult]] = []
    dropped: list[Channel] = []
    for (ch, res), norm_url, src_host, dst_host in zip(passed_raw, normalized_urls, src_hosts, dst_hosts):
        if (
            (norm_url and norm_url in bad_final_urls)
            or (res.content_hash and res.content_hash in bad_hashes)
            or (dst_host and dst_host in bad_dst_hosts)
            or (src_host and src_host in bad_src_hosts)
        ):
            dropped.append(ch)
            continue
        kept.append((ch, res))
    return kept, dropped
