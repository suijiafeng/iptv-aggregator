"""统一处理新线路、历史快照和保留基准的过滤策略。"""

from __future__ import annotations

from .audit import FilterReport
from .dedup import build_alias_lookup, build_canonical_names
from .grouper import filter_excluded_channels, is_allowed_channel
from .models import Channel
from .source_policy import is_excluded_host, normalize_excluded_hosts, stream_url_allowed


class FilterPolicy:
    def __init__(self, config: dict, report: FilterReport):
        self.report = report
        self.aliases = build_alias_lookup(config.get("channel_aliases"))
        self.names = build_canonical_names(config.get("channel_aliases"))
        self.allow_private = config.get("allow_private_streams") is True
        self.hosts = normalize_excluded_hosts(config.get("exclude_hosts"))
        self.mapping = config.get("group_mapping", {})
        self.channel_mapping = config.get("channel_group_mapping", {})
        self.exceptions = config.get("channel_filter_exceptions", {})
        self.allowed_groups = {g.lower() for g in config.get("allowed_groups", [])}
        self.languages = {lang.lower() for lang in config.get("allowed_languages", [])}
        switches = config.get("filters", {})
        self.language = switches.get("language", True) and bool(self.languages or self.allowed_groups)
        self.keywords = config.get("exclude_keywords", []) if switches.get("keywords", True) else []
        self.groups = set(config.get("exclude_groups", [])) if switches.get("groups", True) else set()
        self.builtins = switches.get("builtins", True)

    def language_allowed(self, ch: Channel) -> bool:
        if is_allowed_channel(ch, self.allowed_groups, self.languages):
            return True
        self.report.record(ch, "上游", "语言或地区")
        return False

    def filter(self, channels: list[Channel], stage: str, *, baseline: bool = False) -> list[Channel]:
        valid = []
        for ch in channels:
            if not baseline and not stream_url_allowed(ch.url, allow_private=self.allow_private):
                self.report.record(ch, stage, "地址不可分发")
            elif not baseline and is_excluded_host(ch.url, self.hosts):
                self.report.record(ch, stage, "屏蔽主机")
            else:
                valid.append(ch)
        return self.content(valid, stage)

    def content(self, channels: list[Channel], stage: str, *, grouped: bool = False) -> list[Channel]:
        return filter_excluded_channels(
            channels, self.keywords, self.groups,
            None if grouped else self.mapping, None if grouped else self.channel_mapping,
            alias_lookup=self.aliases, canonical_names=self.names, filter_exceptions=self.exceptions,
            builtins_enabled=self.builtins, report=self.report, stage=stage,
        )
