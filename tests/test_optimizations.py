import json
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

from iptv.checker import (
    _is_html_error,
    _open_with_range_fallback,
    _quality_from_stream_inf,
    check_streams,
    verify_with_ffprobe,
)
from iptv.dedup import build_alias_lookup, dedup_by_final_url, dedup_channels, normalize_channel_key
from iptv.grouper import (
    apply_grouping,
    filter_excluded_channels,
    is_allowed_channel,
    normalize_group,
)
from iptv.models import Channel, CheckResult
from iptv.parser import parse_playlist
from iptv.ranker import rank_and_select, resolve_conflicting_tvg_ids
from iptv.writer import write_outputs

ROOT = Path(__file__).resolve().parents[1]


class DedupOptimizationTests(unittest.TestCase):
    def test_nfkc_and_stacked_quality_suffixes(self):
        self.assertEqual(normalize_channel_key("CCTV１"), "cctv1")
        self.assertEqual(normalize_channel_key("央视1台"), "cctv1")
        self.assertEqual(normalize_channel_key("中央5+"), "cctv5+")
        self.assertEqual(normalize_channel_key("中央电视台13套"), "cctv13")
        self.assertEqual(normalize_channel_key("体育２"), normalize_channel_key("体育2"))
        self.assertEqual(normalize_channel_key("湖南卫视 超高清"), normalize_channel_key("湖南卫视"))
        self.assertEqual(normalize_channel_key("湖南卫视频道"), normalize_channel_key("湖南卫视"))
        self.assertEqual(normalize_channel_key("緯來電影台"), normalize_channel_key("纬来电影台"))
        self.assertEqual(normalize_channel_key("鳳凰中文"), normalize_channel_key("凤凰中文"))
        self.assertEqual(normalize_channel_key("湖南卫视 高清 1080P"), normalize_channel_key("湖南卫视"))
        self.assertEqual(normalize_channel_key("CCTV-4K 超高清"), "cctv4k")

    def test_url_canonicalization_merges_metadata(self):
        ch1 = Channel("CCTV1", "HTTP://Example.COM:80/live.m3u8?a=1&b=2#frag")
        ch2 = Channel(
            "CCTV1",
            "http://example.com/live.m3u8?a=1&b=2",
            tvg_id="CCTV1.cn",
            tvg_logo="https://logo.example/cctv1.png",
            quality="1080P",
        )
        deduped = dedup_channels([ch1, ch2])
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0].tvg_id, "CCTV1.cn")
        self.assertEqual(deduped[0].tvg_logo, "https://logo.example/cctv1.png")
        self.assertEqual(deduped[0].quality, "1080P")

    def test_source_dedup_ignores_query_but_keeps_first_signed_url(self):
        channels = [Channel("CCTV1", f"https://example.com/live.m3u8?{query}") for query in (
            "id=1&id=2&token=a%2Fb",
            "id=2&id=1&token=a%2Fb",
            "id=1&id=2&token=a%2fb",
        )]
        first_url = channels[0].url
        channels.append(Channel("CCTV1", "https://example.com:443/live.m3u8"))
        self.assertEqual([ch.url for ch in dedup_channels(channels)], [first_url])

    def test_source_dedup_uses_scheme_hostname_port_and_path(self):
        rows = [
            Channel("甲", "http://[2001:db8::1]:8000/live?id=1"),
            Channel("乙", "http://[2001:db8::1]:8000/live?id=2#x", tvg_id="B"),
            Channel("甲", "http://[2001:db8::1]:9000/live?id=1"),
            Channel("甲", "https://[2001:db8::1]/live"),
            Channel("甲", "http://[2001:db8::2]/live"),
            Channel("甲", "http://[2001:db8::1]/Live"),
        ]
        self.assertEqual(dedup_channels(rows), rows)
        self.assertEqual(rows[0].tvg_id, "")

    def test_local_stations_with_the_same_name_keep_independent_routes(self):
        channels = [
            Channel("新闻综合", "https://example.com/anhui", "安徽频道", tvg_id="AnhuiNews.cn"),
            Channel("新闻综合", "https://example.com/zhejiang", "浙江频道", tvg_id="ZhejiangNews.cn"),
        ]
        selected = rank_and_select(
            [(ch, CheckResult(True, 50, "ok")) for ch in dedup_channels(channels, max_per_channel=1)],
            max_per_channel=1,
        )
        self.assertEqual([(ch.name, ch.tvg_id) for ch in selected], [
            ("安徽新闻综合", "AnhuiNews.cn"),
            ("浙江新闻综合", "ZhejiangNews.cn"),
        ])

    def test_ranking_requires_a_playable_route_before_comparing_quality(self):
        broken = Channel("CCTV1", "https://example.com/high", quality="4K")
        playable = Channel("CCTV1", "https://example.com/live", quality="720P")
        selected = rank_and_select([
            (broken, CheckResult(False, 20, "seg_http_404")),
            (playable, CheckResult(True, 100, "ok")),
        ], max_per_channel=1)
        self.assertEqual(selected, [playable])

    def test_dedup_by_final_url_is_scoped_per_channel(self):
        a1 = Channel("CCTV1", "https://a.example/1")
        a2 = Channel("CCTV1", "https://b.example/1", tvg_logo="https://logo.example/1.png")
        b1 = Channel("CCTV2", "https://c.example/2")
        kept, dropped = dedup_by_final_url(
            [
                (a1, CheckResult(True, 50, "ok", final_url="https://cdn.example/same.m3u8")),
                (a2, CheckResult(True, 100, "ok", final_url="https://cdn.example/same.m3u8")),
                (b1, CheckResult(True, 80, "ok", final_url="https://cdn.example/same.m3u8")),
            ]
        )
        self.assertEqual(dropped, 1)
        self.assertEqual([ch.name for ch, _ in kept], ["CCTV1", "CCTV2"])
        self.assertEqual(kept[0][0].tvg_logo, "https://logo.example/1.png")


class CheckerOptimizationTests(unittest.TestCase):
    def test_hls_resolution_extraction_and_json_error_detection(self):
        self.assertEqual(
            _quality_from_stream_inf("#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080"),
            "1080P",
        )
        self.assertEqual(
            _quality_from_stream_inf("#EXT-X-STREAM-INF:BANDWIDTH=15000000,RESOLUTION=3840x2160"),
            "4K",
        )
        self.assertTrue(_is_html_error(b'{"code": 403, "msg": "forbidden"}'))
        self.assertTrue(_is_html_error(b"404 Not Found"))
        self.assertTrue(_is_html_error(b"Access Denied"))
        self.assertFalse(_is_html_error(bytes(2048)))

    def test_cache_persists_hard_dead_and_stability_streak(self):
        channels = [
            Channel("Alive", "https://example.com/alive"),
            Channel("Dead", "https://example.com/dead"),
            Channel("Slow", "https://example.com/slow"),
        ]
        fake_results = {
            "https://example.com/alive": CheckResult(True, 50, "ok"),
            "https://example.com/dead": CheckResult(False, float("inf"), "http_404"),
            "https://example.com/slow": CheckResult(False, 2500, "slow"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "cache.json"
            with patch("iptv.checker.check_stream", side_effect=lambda url, *_: CheckResult(
                fake_results[url].ok, fake_results[url].latency_ms, fake_results[url].status
            )):
                first = check_streams(channels, {"cache_file": str(cache_path)}, alias_lookup={})
                self.assertEqual(first[0][1].stability_streak, 1)
                saved = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertEqual({k for k in saved if not k.startswith("sha256:")},
                                 {"https://example.com/alive", "https://example.com/dead"})
                self.assertEqual([v["history"] for v in saved.values() if v["status"] == "slow"], ["0"])
                self.assertEqual(saved["https://example.com/alive"]["streak"], 1)

                second = check_streams(channels, {"cache_file": str(cache_path)}, alias_lookup={})
                self.assertEqual(second[0][1].stability_streak, 2)

    def test_verify_with_ffprobe_filters_no_video_and_backfills_resolution(self):
        c1 = (Channel("Good", "https://example.com/1"), CheckResult(True, 50, "ok"))
        c2 = (Channel("AudioOnly", "https://example.com/2"), CheckResult(True, 40, "ok"))
        with (
            patch("shutil.which", return_value="/usr/bin/ffprobe"),
            patch(
                "iptv.checker.probe_stream_with_ffprobe",
                side_effect=[(True, "1080P"), (False, "")],
            ),
        ):
            verified = verify_with_ffprobe([c1, c2], workers=2)
        self.assertEqual(len(verified), 1)
        self.assertEqual(verified[0][0].name, "Good")
        self.assertEqual(verified[0][1].detected_quality, "1080P")

    def test_range_416_retries_without_range_header(self):
        seen_headers = []
        fake_resp = MagicMock()

        def fake_urlopen(req, timeout=3):
            seen_headers.append(dict(req.header_items()))
            if "Range" in req.headers:
                raise urllib.error.HTTPError(req.full_url, 416, "Range Not Satisfiable", {}, None)
            return fake_resp

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            resp, _ = _open_with_range_fallback("https://example.com/live", 3.0, use_range=True)
        self.assertIs(resp, fake_resp)
        self.assertEqual(len(seen_headers), 2)
        self.assertIn("Range", seen_headers[0])
        self.assertNotIn("Range", seen_headers[1])

    def test_per_host_concurrency_limit_is_enforced(self):
        channels = [Channel(f"Ch{i}", f"https://samehost.example/{i}.m3u8") for i in range(8)]
        lock = threading.Lock()
        active = 0
        peak = 0

        def slow_probe(url, *_):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with lock:
                active -= 1
            return CheckResult(True, 20, "ok", final_url=url)

        with tempfile.TemporaryDirectory() as tmp:
            with patch("iptv.checker.check_stream", side_effect=slow_probe):
                check_streams(
                    channels,
                    {
                        "cache_file": str(Path(tmp) / "cache.json"),
                        "check_workers": 8,
                        "max_workers_per_host": 2,
                    },
                    alias_lookup={},
                    no_cache=True,
                )
        self.assertLessEqual(peak, 2)


class GrouperOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
        self.group_mapping = self.config["group_mapping"]
        self.channel_group_mapping = self.config["channel_group_mapping"]

    def test_phoenix_movie_and_mainland_channels_from_hk_default_group(self):
        self.assertEqual(
            normalize_group(
                Channel("凤凰电影", "https://example.com/1", "电影"),
                self.group_mapping,
                self.channel_group_mapping,
            ),
            "港澳台",
        )
        self.assertEqual(
            normalize_group(
                Channel("浙江卫视", "https://example.com/2", "港澳台"),
                self.group_mapping,
                self.channel_group_mapping,
            ),
            "卫视频道",
        )
        self.assertEqual(
            normalize_group(
                Channel("广东珠江", "https://example.com/3", "港澳台"),
                self.group_mapping,
                self.channel_group_mapping,
            ),
            "地方频道",
        )

    def test_word_boundary_exclude_and_bcp47_language(self):
        channels = [
            Channel("China FM", "https://example.com/1", "国内"),
            Channel("TFM News", "https://example.com/2", "国内"),
            Channel("2026-08-27 14:06:22", "https://example.com/3", "央视频道"),
            Channel("Good", "https://example.com/4", "港澳台"),
            Channel("Good 2", "https://example.com/5", "港澳台"),
            Channel("唯心電視", "https://example.com/6", "港澳台"),
        ]
        filtered = filter_excluded_channels(
            channels, exclude_keywords=["fm", "唯心"], exclude_groups=set()
        )
        self.assertEqual([ch.name for ch in filtered], ["TFM News"])

        self.assertEqual(
            normalize_group(
                Channel("TV BRICS Chinese", "https://example.com/7", "China"),
                self.group_mapping,
                self.channel_group_mapping,
            ),
            "国际海外",
        )
        self.assertEqual(
            normalize_group(
                Channel("大时代", "https://example.com/8", "埋堆堆"),
                self.group_mapping,
                self.channel_group_mapping,
            ),
            "电影剧场",
        )

        ch_bcp47 = Channel("News", "https://example.com/3", "Other", extra_attrs={"tvg-language": "zh-CN"})
        self.assertTrue(is_allowed_channel(ch_bcp47, allowed_groups=set(), allowed_languages={"zh"}))

    def test_apply_grouping_uses_majority_vote_for_tvg_id(self):
        routes = [
            Channel("测试台", "https://example.com/1", "港澳台", tvg_id="test.cn"),
            Channel("测试台", "https://example.com/2", "特色频道", tvg_id="test.cn"),
            Channel("测试台", "https://example.com/3", "特色频道", tvg_id="test.cn"),
        ]
        grouped = apply_grouping(routes, group_mapping=self.group_mapping)
        self.assertEqual([ch.group for ch in grouped], ["特色频道", "特色频道", "特色频道"])

    def test_apply_grouping_aligns_unchecked_routes_without_tvg_id(self):
        routes = [
            Channel("测试台 HD", "https://example.com/1", "港澳台"),
            Channel("测试台", "https://example.com/2", "特色频道"),
            Channel("测试台 1080P", "https://example.com/3", "特色频道"),
        ]
        grouped = apply_grouping(routes, group_mapping=self.group_mapping)
        self.assertEqual([ch.group for ch in grouped], ["特色频道", "特色频道", "特色频道"])

    def test_grouping_uses_station_identity_independently_of_guide_ids(self):
        channels = [
            Channel("本地综合", "https://example.com/1", "港澳台", tvg_id="shared"),
            Channel("本地综合 HD", "https://example.com/2", "港澳台", tvg_id="other"),
            Channel("本地综合 4K", "https://example.com/3", "特色频道", tvg_id="shared"),
            Channel("区域新闻", "https://example.com/4", "特色频道", tvg_id="shared"),
        ]
        grouped = apply_grouping(channels, group_mapping=self.group_mapping)
        self.assertEqual([ch.group for ch in grouped], ["港澳台", "港澳台", "港澳台", "特色频道"])

    def test_cctv_identity_sets_group_and_scopes_blacklist_exceptions(self):
        channels = [
            Channel("CCTV1", "https://example.com/1", "China"),
            Channel("CCTV5 体育", "https://example.com/2", "体育频道"),
            Channel("CCTV5", "https://example.com/3", "China"),
            Channel("CCTV5+ Sports", "https://example.com/4", "Sports"),
            Channel("CCTV5 测试", "https://example.com/5", "体育频道"),
            Channel("体育联赛", "https://example.com/6", "体育频道"),
        ]
        aliases = build_alias_lookup(self.config["channel_aliases"])
        kept = filter_excluded_channels(
            channels, self.config["exclude_keywords"], set(self.config["exclude_groups"]),
            self.group_mapping, self.channel_group_mapping,
            alias_lookup=aliases, filter_exceptions=self.config["channel_filter_exceptions"],
        )
        grouped = apply_grouping(kept, self.group_mapping, self.channel_group_mapping, alias_lookup=aliases)
        self.assertEqual([ch.name for ch in grouped], ["CCTV1", "CCTV5 体育", "CCTV5", "CCTV5+ Sports"])
        self.assertEqual({ch.group for ch in grouped}, {"央视频道"})


class RankerOptimizationTests(unittest.TestCase):
    def test_conflicting_guide_ids_are_only_kept_for_a_matching_station(self):
        channels = [
            Channel("东南卫视", "https://example.com/1", tvg_id="东南卫视"),
            Channel("福州生活", "https://example.com/2", tvg_id="东南卫视"),
            Channel("地方综合", "https://example.com/3", tvg_id="ambiguous.cn"),
            Channel("电影频道", "https://example.com/4", tvg_id="ambiguous.cn"),
        ]
        resolve_conflicting_tvg_ids(channels, {})
        self.assertEqual([ch.tvg_id for ch in channels], ["东南卫视", "", "", ""])

    def test_balanced_latency_and_quality_plus_detected_quality_backfill(self):
        slow_hd = Channel("CCTV1", "https://a.example/1", quality="高清")
        fast_plain = Channel("CCTV1", "https://b.example/1", quality="")
        fast_detected = Channel("CCTV1", "https://c.example/1", quality="")
        selected = rank_and_select(
            [
                (slow_hd, CheckResult(True, 1400, "ok")),
                (fast_plain, CheckResult(True, 80, "ok")),
                (fast_detected, CheckResult(True, 150, "ok", detected_quality="1080P")),
            ],
            max_per_channel=3,
        )
        # fast_detected: 150 - 3*80 = -90; fast_plain: 80; slow_hd: 1400 - 2*80 = 1240
        self.assertEqual([ch.url for ch in selected], [fast_detected.url, fast_plain.url, slow_hd.url])
        self.assertEqual(selected[0].quality, "1080P")

    def test_host_diversity_in_top_n(self):
        routes = [
            (Channel("CCTV1", "https://host1.example/a"), CheckResult(True, 50, "ok")),
            (Channel("CCTV1", "https://host1.example/b"), CheckResult(True, 60, "ok")),
            (Channel("CCTV1", "https://host1.example/c"), CheckResult(True, 70, "ok")),
            (Channel("CCTV1", "https://host2.example/a"), CheckResult(True, 120, "ok")),
            (Channel("CCTV1", "https://host3.example/a"), CheckResult(True, 130, "ok")),
        ]
        selected = rank_and_select(routes, max_per_channel=3)
        self.assertEqual(
            [ch.url for ch in selected],
            ["https://host1.example/a", "https://host2.example/a", "https://host3.example/a"],
        )

    def test_same_host_penalty_accumulates_without_forcing_slow_backups(self):
        routes = [
            (Channel("CCTV1", "https://a.example/1"), CheckResult(True, 50, "ok")),
            (Channel("CCTV1", "https://a.example:8443/2"), CheckResult(True, 60, "ok")),
            (Channel("CCTV1", "https://a.example/3"), CheckResult(True, 70, "ok")),
            (Channel("CCTV1", "https://b.example/1"), CheckResult(True, 200, "ok")),
            (Channel("CCTV1", "https://c.example/1"), CheckResult(True, 900, "ok")),
        ]
        # 同主机调整后分别为 50、160、270，另两台为 200、900。
        for limit, order in [(3, [0, 1, 3]), (5, [0, 1, 3, 2, 4]), (0, [0, 1, 3, 2, 4])]:
            with self.subTest(limit=limit):
                selected = rank_and_select(routes, max_per_channel=limit, preferred_hosts=0)
                self.assertEqual(selected, [routes[i][0] for i in order])

    def test_preferred_hosts_preserve_best_then_fill_remaining_slots(self):
        routes = [
            (Channel("甲", f"https://{host}/{i}"), CheckResult(True, delay, "ok"))
            for i, (host, delay) in enumerate([
                ("a.example", 50), ("a.example:8080", 60), ("a.example", 70),
                ("b.example", 450), ("c.example", 600), ("d.example", 800),
            ])
        ]
        for limit, target, expected in [
            (5, 3, [0, 3, 4, 1, 2]), (2, 3, [0, 3]), (1, 3, [0]),
            (3, 2, [0, 3, 1]), (0, 3, [0, 3, 4, 1, 2, 5]),
        ]:
            with self.subTest(limit=limit, target=target):
                kept = rank_and_select(routes, limit, preferred_hosts=target)
                self.assertEqual(kept, [routes[i][0] for i in expected])
        self.assertEqual(rank_and_select(routes[:3], 5), [ch for ch, _ in routes[:3]])

    def test_per_hop_latency_and_throughput_ranking(self):
        slow_throughput = Channel("CCTV1", "https://a.example/1")
        fast_hls = Channel("CCTV1", "https://b.example/1")
        direct = Channel("CCTV1", "https://c.example/1")
        selected = rank_and_select(
            [
                (slow_throughput, CheckResult(True, 100, "ok", speed_kbps=80.0, hops=1)),
                (fast_hls, CheckResult(True, 260, "ok", speed_kbps=3000.0, hops=2)),
                (direct, CheckResult(True, 180, "ok", speed_kbps=1000.0, hops=1)),
            ],
            max_per_channel=3,
        )
        # fast_hls: 208 - 35 = 173; direct: 180 + 112.5 = 292.5; slow_throughput: 100 + 285 = 385
        self.assertEqual([ch.url for ch in selected], [fast_hls.url, direct.url, slow_throughput.url])

    def test_channel_priority_ordering_in_writer(self):
        rows = [
            Channel("安徽卫视", "https://example.com/ah", "卫视频道"),
            Channel("浙江卫视", "https://example.com/zj", "卫视频道"),
            Channel("湖南卫视", "https://example.com/hn", "卫视频道"),
            Channel("北京卫视", "https://example.com/bj", "卫视频道"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            write_outputs(rows, [], out, channel_priority=["湖南卫视", "浙江卫视"])
            parsed = parse_playlist((out / "playlist.m3u").read_text(encoding="utf-8"), "other")
            self.assertEqual([ch.name for ch in parsed], ["湖南卫视", "浙江卫视", "北京卫视", "安徽卫视"])

    def test_ipv4_preferred_over_raw_ipv6_literal(self):
        v6 = Channel("CCTV1", "http://[2409:8087:1a01:df::4077]/live.m3u8")
        v4 = Channel("CCTV1", "http://112.50.243.8/live.m3u8")
        selected = rank_and_select(
            [
                (v6, CheckResult(True, 60, "ok")),
                (v4, CheckResult(True, 120, "ok")),
            ],
            max_per_channel=2,
            prefer_ipv4=True,
        )
        self.assertEqual([ch.url for ch in selected], [v4.url, v6.url])

        selected_no_pref = rank_and_select(
            [
                (v6, CheckResult(True, 60, "ok")),
                (v4, CheckResult(True, 120, "ok")),
            ],
            max_per_channel=2,
            prefer_ipv4=False,
        )
        self.assertEqual([ch.url for ch in selected_no_pref], [v6.url, v4.url])

    def test_stability_history_and_cetv_canonical_name(self):
        stable = Channel("CETV-3", "https://stable.example/1")
        fresh = Channel("CETV3", "https://fresh.example/1")
        selected = rank_and_select(
            [
                (fresh, CheckResult(True, 100, "ok", history="1")),
                (stable, CheckResult(True, 140, "ok", history="11111111")),
            ],
            max_per_channel=2,
        )
        # stable: 140 - 120 = 20; fresh: 100
        self.assertEqual([ch.url for ch in selected], [stable.url, fresh.url])
        self.assertEqual(selected[0].name, "CETV3")


if __name__ == "__main__":
    unittest.main()
