import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from iptv.models import Channel, CheckResult
from iptv.parser import parse_playlist
from iptv.ranker import rank_and_select
from iptv.resolution import enrich_resolutions
from iptv.resolution_cache import cache_key
from iptv.resolution_probe import VideoInfo, probe_video, quality_label
from iptv.writer import write_outputs


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)
        self.path = self.out / "resolution_cache.json"
        self.options = {"enabled": True, "workers": 1}
        self.url = "https://example.com/live?id=2&token=secret"
        self.hd = VideoInfo(1920, 1080, "h264", "progressive")
        mock = patch("iptv.resolution.shutil.which", return_value="ffprobe")
        mock.start()
        self.addCleanup(mock.stop)

    def run_detection(self, rows, **kwargs):
        enrich_resolutions(rows, {"resolution_detection": self.options}, self.out, {}, **kwargs)

    def test_interlaced_and_low_resolution_labels(self):
        self.assertEqual(quality_label(1080, "tt"), "1080i")
        self.assertEqual(quality_label(576, "bb"), "576i")
        self.assertEqual(quality_label(480), "480P")
        self.assertEqual(quality_label(1440), "1440P")
        self.assertEqual(quality_label(2160), "4K")

    def test_sample_first_scoring_and_m3u_round_trip(self):
        ch = Channel("甲", self.url)
        res = CheckResult(True, 150, "ok", media_sample=b"sample")
        with patch("iptv.resolution.probe_video", return_value=self.hd) as probe:
            self.run_detection([(ch, res)])
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(probe.call_args.args[0], b"sample")
        self.assertFalse(res.media_sample)
        other = Channel("甲", "https://other.example/1")
        ranked = rank_and_select([(other, CheckResult(True, 100, "ok")), (ch, res)], 1)
        self.assertEqual(ranked, [ch])
        write_outputs(ranked, [], self.out)
        row = parse_playlist((self.out / "playlist.m3u").read_text(), "其他")[0]
        self.assertEqual(row.quality, "1080P")
        self.assertEqual(row.extra_attrs["tvg-resolution"], "1920x1080")
        self.assertEqual(row.url, self.url)

    def test_fallback_to_selected_playback_address_and_cache_identity(self):
        res = CheckResult(True, 10, "ok", playback_url=self.url, media_sample=b"fragment")
        with patch("iptv.resolution.probe_video", side_effect=[None, self.hd]) as probe:
            self.run_detection([(Channel("甲", "https://other.example"), res)])
        self.assertEqual(probe.call_args.args[0], self.url)
        self.assertNotIn("secret", self.path.read_text())
        changed = Channel("甲", self.url.replace("secret", "new"))
        with patch("iptv.resolution.probe_video") as probe:
            self.run_detection([(changed, CheckResult(True, 10, "ok"))])
            probe.assert_not_called()
        self.assertEqual(changed.quality, "1080P")
        key = cache_key("甲", self.url)
        self.assertNotEqual(key, cache_key("乙", self.url))
        self.assertNotEqual(key, cache_key("甲", self.url.replace("id=2", "id=3")))

    def test_expired_refresh_failure_does_not_extend_success_ttl(self):
        key = cache_key("甲", self.url)
        for days, expected in [(8, "720P"), (31, "")]:
            checked = time.time() - 86400 * days
            self.path.write_text(json.dumps({key: {"width": 1280, "height": 720, "checked_at": checked}}))
            ch = Channel("甲", self.url)
            with patch("iptv.resolution.probe_video", return_value=None) as probe:
                self.run_detection([(ch, CheckResult(True, 10, "ok"))])
                probe.assert_called_once()
            self.assertEqual(ch.quality, expected)
            if expected:
                self.assertEqual(json.loads(self.path.read_text())[key]["checked_at"], checked)

    def test_budget_prioritizes_one_route_per_missing_station(self):
        self.options["max_probes_per_run"] = 2
        rows = [(Channel(name, f"https://example.com/{i}"), CheckResult(True, i, "ok"))
                for i, name in enumerate(["甲", "甲", "乙"])]
        with patch("iptv.resolution.probe_video", return_value=self.hd) as probe:
            self.run_detection(rows, no_cache=True)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual([ch.quality for ch, _ in rows], ["1080P", "", "1080P"])
        self.assertFalse(self.path.exists())

    def test_manifest_and_strict_results_do_not_need_new_probes(self):
        rows = [(Channel("甲", self.url), CheckResult(True, 20, "ok", manifest_size="1280x720", detected_quality="720P")),
                (Channel("乙", self.url), CheckResult(True, 10, "ok", video=self.hd))]
        with patch("iptv.resolution.probe_video") as probe:
            self.run_detection(rows)
            probe.assert_not_called()
        self.assertEqual([ch.extra_attrs["tvg-resolution"] for ch, _ in rows], ["1280x720", "1920x1080"])

    def test_unavailable_probe_and_corrupt_cache_preserve_route(self):
        self.path.write_text("broken")
        ch = Channel("甲", self.url, quality="HD")
        rows = [(ch, CheckResult(True, 100, "ok"))]
        with patch("iptv.resolution.shutil.which", return_value=None):
            self.run_detection(rows)
        self.assertEqual(rank_and_select(rows, 1), [ch])
        self.assertEqual(ch.quality, "HD")
        self.assertNotIn("tvg-resolution", ch.extra_attrs)

    def test_stale_measurement_has_a_refresh_slot(self):
        self.options["max_probes_per_run"] = 5
        key = cache_key("甲", self.url)
        self.path.write_text(json.dumps({key: {
            "width": 1280, "height": 720, "checked_at": time.time() - 8 * 86400,
        }}))
        rows = [(Channel("甲", self.url), CheckResult(True, 300, "ok"))]
        rows.extend((Channel(str(i), f"https://example.com/{i}"), CheckResult(True, i, "ok"))
                    for i in range(6))
        with patch("iptv.resolution.probe_video", return_value=self.hd) as probe:
            self.run_detection(rows)
        self.assertEqual(probe.call_count, 5)
        self.assertEqual(rows[0][0].quality, "1080P")

    def test_deadline_does_not_cache_a_skipped_attempt(self):
        self.options["max_seconds"] = 0
        with patch("iptv.resolution.probe_video") as probe:
            self.run_detection([(Channel("甲", self.url), CheckResult(True, 10, "ok"))])
            probe.assert_not_called()
        self.assertEqual(json.loads(self.path.read_text()), {})

    def test_timeout_and_no_video_are_not_measurements(self):
        with patch("iptv.resolution_probe.subprocess.run", side_effect=subprocess.TimeoutExpired("ffprobe", 1)):
            self.assertIsNone(probe_video(self.url, 1))
        with patch("iptv.resolution_probe.subprocess.run", return_value=subprocess.CompletedProcess([], 0, b'{"streams":[]}')):
            self.assertIsNone(probe_video(self.url, 1))
