import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from iptv.checker import check_stream, check_streams, filter_placeholder_collisions
from iptv.models import Channel, CheckResult
from iptv.source_policy import is_excluded_host, normalize_excluded_hosts


class StreamCheckerTests(unittest.TestCase):
    def run_hls(self, responses, entry="/master.m3u8"):
        visited = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                visited.append(self.path)
                requested_range = self.headers.get("Range")
                status, data, *extra_headers = responses.get(
                    (self.path, requested_range), responses.get(self.path, (404, b"missing")),
                )
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                for name, value in extra_headers:
                    self.send_header(name, value)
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

    def test_uses_recent_media_and_retries_one_previous_segment(self):
        responses = {
            "/master.m3u8": (200, b"#EXTM3U\n#EXTINF:6,\n/expired.ts\n#EXTINF:6,\n/previous.ts\n#EXTINF:6,\n/latest.ts\n"),
            "/latest.ts": (200, bytes(20000)),
            "/previous.ts": (200, bytes(20000)),
        }
        result, visited = self.run_hls(responses)
        self.assertTrue(result.ok)
        self.assertEqual(visited, ["/master.m3u8", "/latest.ts"])

        del responses["/latest.ts"]
        result, visited = self.run_hls(responses)
        self.assertTrue(result.ok)
        self.assertEqual(visited, ["/master.m3u8", "/latest.ts", "/previous.ts"])

    def test_requires_hls_init_and_key_even_after_encryption_is_disabled(self):
        responses = {
            "/master.m3u8": (
                200,
                b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="/key",IV=0x01\n'
                b'#EXT-X-MAP:URI="/init.mp4"\n#EXT-X-KEY:METHOD=NONE\n#EXTINF:6,\n/media.m4s\n',
            ),
            "/key": (200, bytes(16)),
            "/init.mp4": (200, bytes(200)),
            "/media.m4s": (200, bytes(20000)),
        }
        result, visited = self.run_hls(responses)
        self.assertTrue(result.ok)
        self.assertEqual(visited, ["/master.m3u8", "/key", "/init.mp4", "/media.m4s"])

        with self.subTest("initialization missing"):
            result, _ = self.run_hls({**responses, "/init.mp4": (404, b"")})
            self.assertEqual(result.status, "hls_init_seg_http_404")
        with self.subTest("invalid key"):
            result, _ = self.run_hls({**responses, "/key": (200, b"wrong key")})
            self.assertEqual(result.status, "hls_key_invalid_key_length")

    def test_hls_checks_the_declared_init_and_media_byte_ranges(self):
        responses = {
            "/master.m3u8": (
                200,
                b'#EXTM3U\n#EXT-X-MAP:URI="/media.mp4",BYTERANGE="12@4"\n'
                b"#EXTINF:6,\n#EXT-X-BYTERANGE:24@16\n/media.mp4\n"
                b"#EXTINF:6,\n#EXT-X-BYTERANGE:24\n/media.mp4\n",
            ),
            ("/media.mp4", "bytes=4-15"): (206, bytes(12), ("Content-Range", "bytes 4-15/64")),
            ("/media.mp4", "bytes=40-63"): (206, bytes(24), ("Content-Range", "bytes 40-63/64")),
        }
        result, visited = self.run_hls(responses)
        self.assertTrue(result.ok)
        self.assertEqual(visited, ["/master.m3u8", "/media.mp4", "/media.mp4"])

        responses[("/media.mp4", "bytes=4-15")] = (200, bytes(64))
        result, _ = self.run_hls(responses)
        self.assertEqual(result.status, "hls_init_seg_range_mismatch")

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
                refreshed = check_streams(channels, {"cache_file": str(path)}, alias_lookup={}, refresh_cache=True)
                self.assertEqual([ch.url for ch, _ in refreshed], [ch.url for ch in channels])
                cached = json.loads(path.read_text(encoding="utf-8"))
                self.assertTrue(all(entry["status"] == "ok" for entry in cached.values()))

    def test_unchecked_non_http_is_not_marked_as_success(self):
        result = check_stream("rtmp://example.com/live", timeout=1, max_latency_ms=1000)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "unsupported_protocol")

    def test_excluded_hosts_matches_ip_port_and_subdomains(self):
        blocked = normalize_excluded_hosts(["63.141.230.178", "204.12.234.154:88", "ads.example.com"])
        self.assertTrue(is_excluded_host("http://63.141.230.178:82/gslb/zbdq5.m3u8?id=cctv1", blocked))
        self.assertTrue(is_excluded_host("http://204.12.234.154:88/applive/102.m3u8", blocked))
        self.assertFalse(is_excluded_host("http://204.12.234.154:82/live/cctv1.m3u8", blocked))
        self.assertTrue(is_excluded_host("https://cdn.ads.example.com/live.m3u8", blocked))
        self.assertFalse(is_excluded_host("https://good.example.com/live.m3u8", blocked))

    def test_check_streams_rejects_redirects_to_excluded_hosts(self):
        channels = [
            Channel("CCTV1", "http://relay.example.com/live/cctv1.m3u8"),
            Channel("CCTV2", "http://good.example.com/live/cctv2.m3u8"),
        ]
        fake_results = {
            "http://relay.example.com/live/cctv1.m3u8": CheckResult(
                True, 50.0, "ok", final_url="http://204.12.234.154:88/applive/102.m3u8?t=1&k=abc"
            ),
            "http://good.example.com/live/cctv2.m3u8": CheckResult(
                True, 50.0, "ok", final_url="http://good.example.com/live/cctv2.m3u8"
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {
                "cache_file": str(Path(tmp) / "cache.json"),
                "exclude_hosts": ["204.12.234.154"],
            }
            with patch("iptv.checker.check_stream", side_effect=lambda u, *_: fake_results[u]):
                kept = check_streams(channels, cfg, alias_lookup={})
        self.assertEqual([ch.name for ch, _ in kept], ["CCTV2"])

    def test_check_streams_drops_single_ad_pool_redirect_without_hurting_other_channels(self):
        channels = [
            Channel("山东卫视", "http://204.12.221.218:8181/3m1080p/sdws.m3u8"),
            Channel("CCTV1", "http://204.12.221.218:8181/3m1080p/cctv1.m3u8"),
        ]
        fake_results = {
            "http://204.12.221.218:8181/3m1080p/sdws.m3u8": CheckResult(
                True, 50.0, "ok", final_url="http://107.150.35.234:88/applive/mkt.m3u8?t=1&k=abc"
            ),
            "http://204.12.221.218:8181/3m1080p/cctv1.m3u8": CheckResult(
                True, 50.0, "ok", final_url="http://204.12.242.162:82/live/cctv1.m3u8?jsbt=1"
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"cache_file": str(Path(tmp) / "cache.json")}
            with patch("iptv.checker.check_stream", side_effect=lambda u, *_: fake_results[u]):
                kept = check_streams(channels, cfg, alias_lookup={})
        self.assertEqual([ch.name for ch, _ in kept], ["CCTV1"])

    def test_placeholder_collisions_strip_ephemeral_tokens_but_keep_channel_ids(self):
        ad_candidates = [
            (
                Channel("CCTV1", "http://a.example/cctv1"),
                CheckResult(True, 30.0, "ok", final_url="http://204.12.234.154:88/applive/102.m3u8?u=1.1.1.1&t=100&k=aaa&a=tvzb0005"),
            ),
            (
                Channel("CCTV7", "http://a.example/cctv7"),
                CheckResult(True, 30.0, "ok", final_url="http://204.12.234.154:88/applive/102.m3u8?u=1.1.1.1&t=101&k=bbb&a=tvzb0005"),
            ),
            (
                Channel("CETV1", "http://a.example/cetv1"),
                CheckResult(True, 30.0, "ok", final_url="http://204.12.234.154:88/applive/102.m3u8?u=1.1.1.1&t=102&k=ccc&a=tvzb0005"),
            ),
            (
                Channel("Movie1", "http://api.example/play.php?id=101&token=x"),
                CheckResult(True, 30.0, "ok", final_url="http://api.example/play.php?id=101&token=x"),
            ),
            (
                Channel("Movie2", "http://api.example/play.php?id=102&token=y"),
                CheckResult(True, 30.0, "ok", final_url="http://api.example/play.php?id=102&token=y"),
            ),
            (
                Channel("Movie3", "http://api.example/play.php?id=103&token=z"),
                CheckResult(True, 30.0, "ok", final_url="http://api.example/play.php?id=103&token=z"),
            ),
        ]
        kept, dropped = filter_placeholder_collisions(ad_candidates, threshold=3, alias_lookup={})
        self.assertEqual([ch.name for ch, _ in kept], ["Movie1", "Movie2", "Movie3"])
        self.assertEqual([ch.name for ch in dropped], ["CCTV1", "CCTV7", "CETV1"])

    def test_host_cascade_wipes_tainted_ad_host_but_preserves_healthy_cdn(self):
        # Tainted ad relay: 3 colliding channels + 1 non-colliding ad stream on same target/source host
        candidates = [
            (Channel("CCTV1", "http://bad.example/live/cctv1hd.m3u8"), CheckResult(True, 30.0, "ok", final_url="http://ad-cdn.example:88/applive/102.m3u8?t=1&k=a")),
            (Channel("CCTV7", "http://bad.example/live/cctv7hd.m3u8"), CheckResult(True, 30.0, "ok", final_url="http://ad-cdn.example:88/applive/102.m3u8?t=2&k=b")),
            (Channel("CETV1", "http://bad.example/live/cetv1hd.m3u8"), CheckResult(True, 30.0, "ok", final_url="http://ad-cdn.example:88/applive/102.m3u8?t=3&k=c")),
            (Channel("CCTV2", "http://bad.example/live/cctv2hd.m3u8"), CheckResult(True, 30.0, "ok", final_url="http://ad-cdn.example:88/applive/yss.m3u8?t=4&k=d")),
        ]
        # Healthy CDN: 15 channels, 3 happen to hit a temporary slate (20% < 25% threshold)
        for i in range(1, 13):
            candidates.append((
                Channel(f"Local{i}", f"http://good-cdn.example/live/ch{i}.m3u8"),
                CheckResult(True, 30.0, "ok", final_url=f"http://good-cdn.example/live/ch{i}.m3u8"),
            ))
        for i in range(13, 16):
            candidates.append((
                Channel(f"Slate{i}", f"http://good-cdn.example/live/ch{i}.m3u8"),
                CheckResult(True, 30.0, "ok", final_url="http://good-cdn.example/live/slate.m3u8"),
            ))

        kept, dropped = filter_placeholder_collisions(candidates, threshold=3, alias_lookup={})
        kept_names = [ch.name for ch, _ in kept]
        dropped_names = [ch.name for ch in dropped]
        # Entire bad.example / ad-cdn.example wiped (including non-colliding CCTV2)
        self.assertEqual(set(dropped_names), {"CCTV1", "CCTV7", "CETV1", "CCTV2", "Slate13", "Slate14", "Slate15"})
        # All 12 healthy channels on good-cdn.example preserved!
        self.assertEqual(kept_names, [f"Local{i}" for i in range(1, 13)])

    def test_redirect_slug_mismatch_catches_hijack_without_hurting_legit_relays(self):
        candidates = [
            # Hijacked relay: 3 distinct named channels redirected to unrelated short stems (no URL collisions!)
            (Channel("CCTV1", "http://hijack.example/live/cctv1hd.m3u8"), CheckResult(True, 30.0, "ok", final_url="http://ad2.example:88/applive/102.m3u8")),
            (Channel("CCTV2", "http://hijack.example/live/cctv2hd.m3u8"), CheckResult(True, 30.0, "ok", final_url="http://ad2.example:88/applive/yss.m3u8")),
            (Channel("CCTV4", "http://hijack.example/live/cctv4hd.m3u8"), CheckResult(True, 30.0, "ok", final_url="http://ad2.example:88/applive/mkt.m3u8")),
            # Legitimate named relay: cctv1hd -> cctv1md, hnws -> hnwshd
            (Channel("CCTV1", "http://good-relay.example/live/cctv1hd.m3u8"), CheckResult(True, 30.0, "ok", final_url="http://edge.example:82/live/cctv1md.m3u8")),
            (Channel("湖南卫视", "http://good-relay.example/live/hnwshd.m3u8"), CheckResult(True, 30.0, "ok", final_url="http://edge.example:82/live/hnws.m3u8")),
            (Channel("浙江卫视", "http://good-relay.example/live/zjwshd.m3u8"), CheckResult(True, 30.0, "ok", final_url="http://edge.example:82/live/zjwsmd.m3u8")),
            # Legitimate numeric-ID relay (like migu/huya)
            (Channel("南京十八", "http://migu-relay.example/838151753"), CheckResult(True, 30.0, "ok", final_url="http://migu.example/kailu/nanjingsb/index.m3u8")),
            (Channel("南京教科", "http://migu-relay.example/838153729"), CheckResult(True, 30.0, "ok", final_url="http://migu.example/kailu/nanjingkj/index.m3u8")),
            (Channel("CETV1", "http://migu-relay.example/923287154"), CheckResult(True, 30.0, "ok", final_url="http://migu.example/kailu/cetv1/index.m3u8")),
            # Legitimate PHP proxy with numeric ?id= (e.g. huya.php?id=11342424)
            (Channel("刘德华", "https://huya-proxy.example/huya.php?id=11342424"), CheckResult(True, 30.0, "ok", final_url="http://edge.huya.example/src/1394575547-10057.flv")),
            (Channel("成龙", "https://huya-proxy.example/huya.php?id=11342386"), CheckResult(True, 30.0, "ok", final_url="http://edge.huya.example/src/1394565191-10057.flv")),
            (Channel("王晶", "https://huya-proxy.example/huya.php?id=11602058"), CheckResult(True, 30.0, "ok", final_url="http://edge.huya.example/src/1524434111-10057.flv")),
            # Legitimate PHP proxy redirecting pinyin abbreviations to full official pinyin slugs
            (Channel("河北经济", "http://hebei.example/php/hebei.php?id=jjsh"), CheckResult(True, 30.0, "ok", final_url="https://tv.pull.hebtv.com/jishi/jingjishenghuo.m3u8")),
            (Channel("河北都市", "http://hebei.example/php/hebei.php?id=hbds"), CheckResult(True, 30.0, "ok", final_url="https://tv.pull.hebtv.com/jishi/dushipindao.m3u8")),
            (Channel("河北影视", "http://hebei.example/php/hebei.php?id=hbys"), CheckResult(True, 30.0, "ok", final_url="https://tv.pull.hebtv.com/zhibo/yingshijupindao.m3u8")),
        ]
        kept, dropped = filter_placeholder_collisions(candidates, threshold=3, alias_lookup={})
        self.assertEqual(len(dropped), 3)
        self.assertTrue(all("hijack.example" in ch.url for ch in dropped))
        self.assertEqual(len(kept), 12)


if __name__ == "__main__":
    unittest.main()
