import tempfile
import unittest
from pathlib import Path

from iptv.models import Channel, CheckResult
from iptv.parser import parse_playlist
from iptv.ranker import rank_and_select
from iptv.writer import write_outputs


class ChannelOrderTests(unittest.TestCase):
    def assert_output_order(self, output, expected):
        for filename in ("playlist.m3u", "playlist.txt"):
            with self.subTest(format=filename):
                data = (output / filename).read_text(encoding="utf-8")
                actual = [(row.group, row.name, row.url) for row in parse_playlist(data, "other")]
                self.assertEqual(actual, [(row.group, row.name, row.url) for row in expected])

    def test_country_defaults_only_fill_unmarked_routes_in_configured_groups(self):
        channels = [
            Channel("CCTV5+", "https://example.com/1", "央视频道"),
            Channel("甲", "https://example.com/2", "卫视频道", tvg_id="Station.hk@HD"),
            Channel("乙", "https://example.com/3", "地方频道", extra_attrs={"tvg-country": "TW"}),
            Channel("丙", "https://example.com/4", "国际海外"),
        ]
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            write_outputs(channels, [], out, group_country_defaults={
                "央视频道": "CN", "卫视频道": "CN", "地方频道": "CN",
            })
            rows = parse_playlist((out / "playlist.m3u").read_text(encoding="utf-8"), "other")
            self.assertEqual({c.name: c.extra_attrs.get("tvg-country") for c in rows},
                             {"CCTV5+": "CN", "甲": "HK", "乙": "TW", "丙": None})
            self.assertEqual(channels[0].extra_attrs, {})

    def test_natural_order_in_all_groups_and_stable_route_ranking(self):
        cds = [
            Channel("CCTV10", "https://example.com/10", "央视频道"),
            Channel("CCTV2", "https://example.com/2-sd", "央视频道", quality="720P"),
            Channel("CCTV5+", "https://example.com/5plus", "央视频道"),
            Channel("CCTV4K", "https://example.com/4k", "央视频道"),
            Channel("CCTV5", "https://example.com/5", "央视频道"),
            Channel("CCTV1", "https://example.com/1", "央视频道"),
            Channel("CCTV2", "https://example.com/2-hd", "央视频道", quality="1080P"),
        ]
        sports = [
            Channel("体育10", "https://example.com/sport10", "体育频道"),
            Channel("体育２", "https://example.com/sport2", "体育频道"),
            Channel("体育1", "https://example.com/sport1", "体育频道"),
        ]
        ranked = rank_and_select(
            [(row, CheckResult(True, index + 1, "ok")) for index, row in enumerate(cds)],
            max_per_channel=0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            write_outputs(sports + ranked, [], output, group_order=["央视频道", "体育频道"])
            self.assert_output_order(
                output,
                [cds[5], cds[6], cds[1], cds[4], cds[2], cds[0], cds[3], sports[2], sports[1], sports[0]],
            )

    def test_unchecked_streams_of_one_station_stay_adjacent_without_renaming(self):
        rows = [
            Channel("Sports 2 HD", "https://example.com/a", "Sports"),
            Channel("Sports 10", "https://example.com/b", "Sports"),
            Channel("Sports Two", "https://example.com/c", "Sports"),
            Channel("Sports 1", "https://example.com/d", "Sports"),
            Channel("SPORTS-2", "https://example.com/e", "Sports"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            write_outputs(rows, [], output, alias_lookup={"sportstwo": "sports2"})
            self.assert_output_order(output, [rows[3], rows[0], rows[2], rows[4], rows[1]])
