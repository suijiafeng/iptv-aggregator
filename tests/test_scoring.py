import unittest

from iptv.audit import FilterReport
from iptv.dedup import dedup_by_final_url
from iptv.history import record_outcomes
from iptv.media_http import _calc_speed_kbps
from iptv.models import Channel, CheckResult
from iptv.ranker import rank_and_select
from iptv.scoring import route_sort_key, speed_adjustment, stability_adjustment


class ScoringTests(unittest.TestCase):
    def test_decimal_kbps_and_smooth_threshold(self):
        self.assertEqual(_calc_speed_kbps(125000, 1), 1000)
        self.assertEqual(_calc_speed_kbps(8191, 1), 0)
        self.assertEqual(speed_adjustment(0, 3), 0)
        self.assertEqual(speed_adjustment(6000, 3), 0)
        self.assertLess(speed_adjustment(5999, 3) - speed_adjustment(6001, 3), 1)
        self.assertGreater(speed_adjustment(6000, 5), 0)
        self.assertEqual(speed_adjustment(24000, 3), -120)

    def test_total_latency_matters_even_when_per_hop_is_lower(self):
        ch = Channel("甲", "https://a.example/1")
        direct = CheckResult(True, 300, "ok")
        hls = CheckResult(True, 800, "ok", hops=4)
        self.assertEqual(route_sort_key((ch, hls))[0], 560)
        self.assertLess(route_sort_key((ch, direct)), route_sort_key((ch, hls)))

    def test_history_window_and_legacy_migration(self):
        url = "https://a.example/1?token=private"
        cache = {url: {"status": "ok", "streak": 12}}
        record_outcomes(cache, {url: "slow"})
        self.assertNotIn(url, cache)
        record_outcomes(cache, {url: "ok"})
        self.assertEqual(cache[url]["history"], "1111111101")
        self.assertEqual(cache[url]["streak"], 1)
        self.assertEqual(len(cache), 1)
        self.assertEqual(stability_adjustment("11"), 0)
        for hits, score in [(10, -150), (9, -100), (7, 0), (6, 100), (4, 300)]:
            self.assertEqual(stability_adjustment("1" * hits + "0" * (10 - hits)), score)

    def test_final_url_keeps_measurements_together(self):
        target = "https://cdn.example/1"
        a = Channel("甲", "https://a.example/1", tvg_logo="logo")
        b = Channel("甲", "https://b.example/1")
        slow = CheckResult(True, 100, "ok", target, speed_kbps=50, history="0000000001", stability_streak=1)
        fast = CheckResult(True, 200, "ok", target, speed_kbps=5000, history="1111111111", stability_streak=10)
        kept, count = dedup_by_final_url([(a, slow), (b, fast)])
        self.assertEqual((kept, count), ([(b, fast)], 1))
        self.assertEqual(b.tvg_logo, "logo")
        self.assertEqual(fast.latency_ms, 200)
        # Even a faster alternate route cannot donate its measurements to the winner.
        other = CheckResult(True, 2000, "ok", target, speed_kbps=80000,
                            detected_quality="4K", stability_streak=30)
        dedup_by_final_url([(b, fast), (a, other)])
        self.assertEqual((fast.speed_kbps, fast.detected_quality, fast.stability_streak), (5000, "", 10))

    def test_report_handles_route_limit_and_duplicate_playback(self):
        report = FilterReport(True)
        rows = [(Channel("甲", f"https://a.example/{i}"), CheckResult(True, delay, "ok"))
                for i, delay in enumerate([400, 100, 200])]
        rows[0][1].playback_url = rows[1][0].url
        self.assertEqual(rank_and_select(rows, 1, report=report), [rows[1][0]])
        self.assertEqual(report.counts["优选", "超过线路上限"], 1)
        self.assertEqual(report.counts["去重", "播放地址重复"], 1)
