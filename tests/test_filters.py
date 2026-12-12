import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from iptv.audit import FilterReport
from iptv.checker import check_streams
from iptv.filters import FilterPolicy
from iptv.models import Channel, CheckResult
from iptv.parser import parse_playlist
from iptv.publish import publish
from iptv.source_policy import read_retention_baseline


class FilterTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)
        self.report = FilterReport(True)
        self.config = {"min_channels_to_write": 1}
        self.url = "https://example.com/live?token=secret"

    def policy(self):
        return FilterPolicy(self.config, self.report)

    def test_term_exception_survives_mapping_but_other_rules_still_apply(self):
        self.config.update(exclude_groups=["体育频道"], exclude_keywords=["体育", "购物"],
                           channel_group_mapping={"体育频道": ["体育"]},
                           channel_filter_exceptions={"体育台": ["体育", "体育频道"]})
        ch = Channel("体育台", self.url)
        self.assertEqual(self.policy().filter([ch], "上游"), [ch])
        ch.group = "体育频道"
        self.assertEqual(self.policy().content([ch], "分组后", grouped=True), [ch])
        self.config["exclude_hosts"] = ["example.com"]
        self.assertFalse(self.policy().filter([ch], "上游"))

    def test_switches_are_independent(self):
        self.config.update(exclude_keywords=["广告"], exclude_groups=["购物"], allowed_languages=["zh"])
        rows = [Channel("广告", self.url), Channel("甲", self.url, "购物"), Channel("GOOD1", self.url)]
        for i, key in enumerate(["keywords", "groups", "builtins"]):
            with self.subTest(key=key):
                self.config["filters"] = {key: False, "language": False}
                policy = self.policy()
                self.assertFalse(policy.language)
                self.assertEqual(policy.filter(rows, "上游"), [rows[i]])

    def test_history_and_baseline_respect_new_blacklist(self):
        rows = [Channel(name, f"https://example.com/{i}") for i, name in enumerate(["甲", "乙", "广告"])]
        publish(rows, self.config, self.out, self.policy(), False)
        self.config["exclude_keywords"] = ["广告"]
        publish([], self.config, self.out, self.policy(), True)
        text = (self.out / "playlist.m3u").read_text(encoding="utf-8")
        for entries in (parse_playlist(text, "其他"), read_retention_baseline(text)):
            self.assertEqual({ch.name for ch in entries}, {"甲", "乙"})
        self.assertNotIn("广告", (self.out / "playlist.txt").read_text(encoding="utf-8"))
        self.assertEqual(self.report.counts["回退", "沿用旧线路"], 2)

    def test_report_contains_rule_and_probe_failure_without_url(self):
        self.config["exclude_keywords"] = ["购物"]
        self.policy().filter([Channel("购物台", self.url)], "上游")
        with patch("iptv.checker.check_stream", return_value=CheckResult(False, 0, "http_404")):
            check_streams([Channel("甲", self.url)], {}, {}, no_cache=True, report=self.report)
        self.report.finish(self.out)
        text = (self.out / "filter_report.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("secret", text)
        rows = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(rows[0]["term"], "购物")
        self.assertEqual(rows[1]["reason"], "http_404")
