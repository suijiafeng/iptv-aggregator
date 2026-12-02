import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from iptv.checker import check_stream, check_streams
from iptv.models import Channel, CheckResult


class StreamCheckerTests(unittest.TestCase):
    def run_hls(self, responses, entry="/master.m3u8"):
        visited = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                visited.append(self.path)
                status, data = responses.get(self.path, (404, b"missing"))
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}{entry}"
                return check_stream(url, timeout=1, max_latency_ms=1000), visited
            finally:
                server.shutdown()
                thread.join()

    @staticmethod
    def master(count):
        return b"#EXTM3U\n" + b"".join(
            f"#EXT-X-STREAM-INF:BANDWIDTH={idx}000\n/variant-{idx}\n".encode()
            for idx in range(1, count + 1)
        )

    def test_falls_back_when_the_first_variant_is_missing(self):
        result, visited = self.run_hls({
            "/master.m3u8": (200, self.master(2)),
            "/variant-2": (200, b"#EXTM3U\n#EXTINF:6,\n/good.ts\n"),
            "/good.ts": (200, bytes(20000)),
        })
        self.assertTrue(result.ok)
        self.assertTrue(result.final_url.endswith("/variant-2"))
        self.assertEqual(result.playback_url, result.final_url)
        self.assertEqual(visited, ["/master.m3u8", "/variant-1", "/variant-2", "/good.ts"])

    def test_tries_at_most_three_variants(self):
        result, visited = self.run_hls({"/master.m3u8": (200, self.master(5))})
        self.assertFalse(result.ok)
        self.assertEqual(visited, ["/master.m3u8", "/variant-1", "/variant-2", "/variant-3"])

    def test_successful_http_with_non_hls_body_is_not_a_valid_variant(self):
        result, _ = self.run_hls({
            "/master.m3u8": (200, self.master(1)),
            "/variant-1": (200, b'{"message": "not available"}'),
        })
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "invalid_hls_variant")

    def test_external_audio_is_checked_and_preserved_with_a_healthy_master(self):
        master = (
            b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Main",URI="/audio.m3u8?locale=en,US"\n'
            b'#EXT-X-STREAM-INF:BANDWIDTH=1000,CODECS="avc1,mp4a",AUDIO="audio"\n/video.m3u8\n'
            b'#EXT-X-STREAM-INF:BANDWIDTH=2000,AUDIO="audio"\n/other.m3u8\n'
        )
        responses = {
            "/master.m3u8": (200, master),
            "/video.m3u8": (200, b"#EXTM3U\n#EXTINF:6,\n/video.ts\n"),
            "/other.m3u8": (200, b"#EXTM3U\n#EXTINF:6,\n/other.ts\n"),
            "/audio.m3u8?locale=en,US": (200, b"#EXTM3U\n#EXTINF:6,\n/audio.aac\n"),
            "/video.ts": (200, bytes(20000)),
            "/other.ts": (200, bytes(20000)),
            "/audio.aac": (200, bytes(500)),
        }
        result, visited = self.run_hls(responses)
        self.assertTrue(result.ok)
        self.assertTrue(result.final_url.endswith("/master.m3u8"))
        self.assertEqual(result.playback_url, "")
        self.assertEqual(visited.count("/audio.aac"), 1)

        del responses["/other.ts"]
        result, _ = self.run_hls(responses)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "hls_incomplete_master")

        del responses["/audio.aac"]
        result, _ = self.run_hls(responses)
        self.assertFalse(result.ok)

    def test_master_with_query_is_not_replaced_by_a_child(self):
        entry = "/master.m3u8?token=example"
        result, _ = self.run_hls({
            entry: (200, self.master(2)),
            "/variant-1": (200, b"#EXTM3U\n#EXTINF:6,\n/good.ts\n"),
            "/variant-2": (200, b"#EXTM3U\n#EXTINF:6,\n/good.ts\n"),
            "/good.ts": (200, bytes(20000)),
        }, entry)
        self.assertTrue(result.ok)
        self.assertTrue(result.final_url.endswith(entry))
        self.assertEqual(result.playback_url, "")

    def test_only_missing_root_entries_skip_next_run(self):
        statuses = ("http_403", "http_429", "http_503", "seg_http_404", "http_404", "http_410")
        channels = [Channel(f"Channel {n}", f"https://example.com/{n}") for n in range(len(statuses))]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            path.write_text(json.dumps({
                ch.url: {"status": status, "checked_at": time.time()}
                for ch, status in zip(channels, statuses)
            }), encoding="utf-8")
            with patch("iptv.checker.check_stream", return_value=CheckResult(True, 25, "ok")):
                results = check_streams(channels, {"cache_file": str(path)}, alias_lookup={})
        self.assertEqual([ch.url for ch, _ in results], [ch.url for ch in channels[:4]])

    def test_unchecked_non_http_is_not_marked_as_success(self):
        result = check_stream("rtmp://example.com/live", timeout=1, max_latency_ms=1000)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "unsupported_protocol")


if __name__ == "__main__":
    unittest.main()
