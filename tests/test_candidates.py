import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from iptv.checker import check_streams
from iptv.dedup import dedup_channels
from iptv.models import Channel, CheckResult
from iptv.ranker import rank_and_select


class CandidateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "cache.json"
        self.config = {"cache_file": str(self.path), "exclude_hosts": ["blocked.example"]}
        self.rows = [Channel("CCTV1", f"https://example.com/live?token={n}") for n in range(3)]

    def check(self, results, **options):
        rows = dedup_channels(self.rows, keep_variants=True)
        with patch("iptv.checker.check_stream", side_effect=results) as probe:
            kept = check_streams(rows, self.config, {}, **options)
        self.calls = [call.args[0] for call in probe.call_args_list]
        return [ch for ch, _ in kept]

    def seed(self, statuses):
        self.path.write_text(json.dumps({
            row.url: {"status": status, "checked_at": time.time()}
            for row, status in zip(self.rows, statuses)
        }))

    def test_retry_once_then_stop_and_cache_only_attempted_urls(self):
        a, b, c = self.rows
        self.rows = [a, Channel("CCTV-1", a.url), b, c]
        kept = self.check([CheckResult(False, 0, "http_404"), CheckResult(True, 10, "ok")])
        self.assertEqual(kept, [b])
        self.assertEqual(self.calls, [a.url, b.url])
        saved = json.loads(self.path.read_text())
        self.assertEqual(set(saved), {a.url, b.url})
        self.assertEqual(saved[a.url]["status"], "http_404")
        self.assertEqual(saved[b.url]["status"], "ok")

    def test_prefer_success_and_skip_only_dead_variant(self):
        a, b, c = self.rows
        self.seed(["http_410", "slow", "ok"])
        self.assertEqual(self.check([CheckResult(False, 0, "error"), CheckResult(True, 10, "ok")]), [b])
        self.assertEqual(self.calls, [c.url, b.url])

    def test_refresh_and_no_cache(self):
        self.seed(["http_404", "http_410", "http_404"])
        before = self.path.read_bytes()
        self.assertEqual(self.check([]), [])
        self.assertEqual(self.calls, [])
        cached = self.path.read_bytes()
        self.assertTrue(before)
        self.assertEqual(self.check([CheckResult(True, 10, "ok")], no_cache=True), self.rows[:1])
        self.assertEqual(self.path.read_bytes(), cached)
        self.assertEqual(self.check([CheckResult(True, 10, "ok")], refresh_cache=True), self.rows[:1])
        self.assertEqual(json.loads(self.path.read_text())[self.rows[0].url]["status"], "ok")

    def test_rejected_redirect_and_video_probe_retry(self):
        with patch("iptv.checker.shutil.which", return_value="ffprobe"), patch(
            "iptv.checker.probe_stream_with_ffprobe", side_effect=[(False, ""), (True, "4K")]
        ):
            kept = self.check([
                CheckResult(True, 10, "ok", final_url="https://blocked.example/a"),
                CheckResult(True, 20, "ok"), CheckResult(True, 30, "ok"),
            ], ffprobe=True)
        self.assertEqual(kept, self.rows[2:])
        saved = json.loads(self.path.read_text())
        self.assertEqual([k for k in saved if not k.startswith("sha256:")], [self.rows[2].url])
        self.assertEqual([v["history"] for v in saved.values() if v["status"] == "ffprobe"], ["0"])

    def test_cross_channel_identity_survives_ranking(self):
        self.rows = [self.rows[0], Channel("CCTV2", self.rows[1].url)]
        kept = self.check([CheckResult(True, 10, "ok"), CheckResult(True, 20, "ok")])
        self.assertEqual(kept, self.rows)
        results = [(ch, CheckResult(True, 10, "ok", playback_url="https://cdn.example/live")) for ch in kept]
        self.assertEqual(rank_and_select(results, 1), self.rows)
