import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from iptv.models import Channel
from iptv.parser import parse_playlist
from iptv.source_policy import (
    SUPPLEMENTAL_ATTR,
    read_retention_baseline,
    refresh_retained_channels,
    stream_url_allowed,
    supplemental_channels,
)

ROOT = Path(__file__).resolve().parents[1]


class ParserAndPolicyTests(unittest.TestCase):
    def test_refresh_keeps_station_identity_and_supplemental_state(self):
        previous = [
            Channel("CCTV1", "https://example.com/old", "央视频道", tvg_id="cctv1.cn"),
            Channel("No replacement", "https://example.com/reserved", "港澳台"),
            Channel("Supplement", "https://example.com/older", "港澳台", extra_attrs={SUPPLEMENTAL_ATTR: "1"}),
        ]
        checked = [
            Channel("央视1台", "https://example.com/reserved", "国际海外"),
            Channel("央视1台", "https://example.com/new", "国际海外", quality="1080P"),
            Channel("Supplement", "https://example.com/newer", "国际海外"),
        ]
        retained, refreshed = refresh_retained_channels(checked, previous, {})
        self.assertEqual(refreshed, 2)
        self.assertEqual([(ch.name, ch.group, ch.url) for ch in retained], [
            ("CCTV1", "央视频道", "https://example.com/new"),
            ("No replacement", "港澳台", "https://example.com/reserved"),
            ("Supplement", "港澳台", "https://example.com/newer"),
        ])
        self.assertEqual((retained[0].tvg_id, retained[0].quality), ("cctv1.cn", "1080P"))
        self.assertEqual(retained[2].extra_attrs[SUPPLEMENTAL_ATTR], "1")

    def test_supplement_keeps_old_station_keys_urls_and_guide_ids_reserved(self):
        previous = [Channel("CCTV1", "http://example.com/live", tvg_id="existing.cn")]
        candidates = [
            Channel("央视1台", "https://example.com/backup"),
            Channel("Duplicate", "http://example.com:80/live"),
            Channel("New", "https://example.com/new", tvg_id="existing.cn"),
        ]
        added, = supplemental_channels(candidates, previous, {})
        self.assertEqual((added.name, added.tvg_id), ("New", ""))
        self.assertEqual(added.extra_attrs[SUPPLEMENTAL_ATTR], "1")
        self.assertEqual(previous[0].tvg_id, "existing.cn")

    def test_m3u_preserves_commas_in_metadata_and_name(self):
        channels = parse_playlist(
            '\ufeff#EXTM3U\n#EXTINF:-1 tvg-name="News, World" group-title="A, B",News, Live\n'
            'https://example.com/live.m3u8\n',
            "fallback",
        )
        self.assertEqual([(ch.group, ch.tvg_name, ch.name) for ch in channels], [
            ("A, B", "News, World", "News, Live"),
        ])

    def test_m3u_recovers_metadata_after_an_extra_comma(self):
        url = "https://example.com/live.m3u8"
        misplaced = (
            'tvg-id="channel" tvg-name="News, World" tvg-logo="https://example.com/logo.png" '
            'group-title="A, B" tvg-language="en",News, Live'
        )
        previously_written = Channel(
            misplaced, url, "Fallback", tvg_id='tvgid="channel"', tvg_name=misplaced,
        ).to_extinf()

        for entry in (f"#EXTINF:-1,{misplaced}\n{url}", previously_written):
            with self.subTest(entry=entry):
                channel, = parse_playlist(f"#EXTM3U\n{entry}\n", "Fallback")
                self.assertEqual(channel.name, "News, Live")
                self.assertEqual(channel.tvg_name, "News, World")
                self.assertEqual(channel.tvg_id, "channel")
                self.assertEqual(channel.tvg_logo, "https://example.com/logo.png")
                self.assertEqual(channel.group, "A, B")
                self.assertEqual(channel.extra_attrs, {"tvg-language": "en"})

    def test_hls_playlist_is_not_a_channel_catalog(self):
        self.assertEqual(parse_playlist(
            "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nhttps://example.com/seg.ts\n", "g"
        ), [])

    def test_public_urls_only_by_default(self):
        rejected = (
            "http://127.0.0.1:21905/relay/a.m3u8",
            "http://[::1]:1905/a.m3u8",
            "http://192.168.1.12:1905/a.m3u8",
            "http://home.local/a.m3u8",
            "http://10.5/a.m3u8",
            "http://[::ffff:127.0.0.1]/a.m3u8",
            "https://example.com:bad/a.m3u8",
            "file:///tmp/a.m3u8",
            "https://user:secret@example.com/a.m3u8",
        )
        for url in rejected:
            with self.subTest(url=url):
                self.assertFalse(stream_url_allowed(url))
        self.assertTrue(stream_url_allowed("https://example.com/a.m3u8"))
        self.assertTrue(stream_url_allowed("http://192.168.1.12:1905/a.m3u8", allow_private=True))
        self.assertFalse(stream_url_allowed("file:///tmp/a.m3u8", allow_private=True))


class CliPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.source = self.path / "upstream.m3u"
        self.output = self.path / "out"
        self.config = {
            "sources": [{"url": str(self.source)}],
            "min_channels_to_write": 1,
            "min_channel_retention_ratio": 0.6,
            "max_sources_per_channel": 5,
        }

    def run_aggregator(self, entries, *flags):
        self.source.write_text("#EXTM3U\n" + "".join(
            f"#EXTINF:-1,{name}\n{url}\n" for name, url in entries
        ), encoding="utf-8")
        config_file = self.path / "sources.json"
        config_file.write_text(json.dumps(self.config), encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(ROOT / "merge_iptv.py"), "-c", str(config_file), "-o", str(self.output), *flags],
            check=True, capture_output=True, text=True,
        ).stdout

    def test_loopback_not_exported_to_either_format(self):
        self.run_aggregator([
            ("local", "http://127.0.0.1:21905/proxy/local.m3u8"),
            ("public", "https://example.com/public.m3u8"),
        ])
        for name in ("playlist.m3u", "playlist.txt"):
            data = (self.output / name).read_text(encoding="utf-8")
            self.assertNotIn("127.0.0.1", data)
            self.assertIn("https://example.com/public.m3u8", data)

    def test_backup_urls_cannot_hide_channel_loss(self):
        self.config["min_channels_to_write"] = 4
        self.run_aggregator([
            (name, f"https://example.com/{idx}.m3u8")
            for idx, name in enumerate(("Alpha", "Bravo", "Charlie", "Delta"))
        ])
        paths = (self.output / "playlist.m3u", self.output / "playlist.txt")
        originals = [p.read_bytes() for p in paths]
        result = self.run_aggregator([
            ("Alpha", f"https://example.net/{idx}.m3u8") for idx in range(5)
        ])
        self.assertIn("已保留原有输出文件", result)
        self.assertEqual([p.read_bytes() for p in paths], originals)

    def test_new_channels_cannot_hide_loss_of_an_entire_group(self):
        regional = self.path / "regional.m3u"
        self.config["sources"].append({"name": "Regional", "url": str(regional), "default_group": "港澳台"})
        self.config["group_mapping"] = {"港澳台": ["港澳台"]}
        regional.write_text("#EXTM3U\n#EXTINF:-1,区域综合\nhttps://example.com/regional\n", encoding="utf-8")
        self.run_aggregator([("Alpha", "https://example.com/alpha")])
        paths = (self.output / "playlist.m3u", self.output / "playlist.txt")
        originals = [path.read_bytes() for path in paths]

        regional.write_text("<html>Upstream error</html>", encoding="utf-8")
        result = self.run_aggregator([
            ("Alpha", "https://example.com/alpha"), ("Bravo", "https://example.com/bravo"),
        ])
        self.assertIn("[WARN] Regional: 上游响应中没有解析到频道", result)
        self.assertIn("港澳台 0/1", result)
        self.assertEqual([path.read_bytes() for path in paths], originals)

    def test_first_run_does_not_publish_an_empty_list(self):
        result = self.run_aggregator([("local", "http://localhost:1905/a.m3u8")])
        self.assertIn("未生成低质量订阅", result)
        self.assertFalse(self.output.exists())

    def test_consecutive_reductions_use_the_approved_coverage_until_reset(self):
        entries = [(f"Channel {idx}", f"https://example.com/{idx}") for idx in range(10)]
        self.run_aggregator(entries)
        self.run_aggregator(entries[:6])
        playlist = self.output / "playlist.m3u"
        self.assertEqual(len(parse_playlist(playlist.read_text(encoding="utf-8"), "未分类")), 6)

        result = self.run_aggregator(entries[:4])
        self.assertIn("独立频道从 10 降到 4", result)
        self.assertEqual(len(parse_playlist(playlist.read_text(encoding="utf-8"), "未分类")), 6)

        self.config.update(min_channel_retention_ratio=0, min_group_retention_ratio=0)
        self.run_aggregator(entries[:4])
        self.config.update(min_channel_retention_ratio=0.6, min_group_retention_ratio=0.6)
        self.run_aggregator(entries[:3])
        self.assertEqual(len(parse_playlist(playlist.read_text(encoding="utf-8"), "未分类")), 3)

    def test_checked_update_adds_new_channels_without_resetting_the_protected_baseline(self):
        self.config["allow_private_streams"] = True
        self.config["sources"][0]["default_group"] = "港澳台"
        self.config["group_mapping"] = {"港澳台": ["港澳台"]}
        old_entries = [
            ("Alpha", "https://example.com/alpha"),
            ("Alpha", "https://example.com/alpha-backup"),
            ("Zeta", "https://example.com/zeta"),
        ]
        self.run_aggregator(old_entries)

        served = self.path / "hls"
        served.mkdir()
        for name in ("alpha", "alpha-replacement", "bravo", "zeta"):
            (served / f"{name}.m3u8").write_text(f"#EXTM3U\n#EXTINF:6,\n/{name}.m4s\n", encoding="utf-8")
            (served / f"{name}.m4s").write_bytes(name.encode().ljust(20000, b"0"))

        class Handler(SimpleHTTPRequestHandler):
            def __init__(self, *args):
                super().__init__(*args, directory=served)

            def log_message(self, *args):
                pass

        paths = [self.output / f"playlist.{extension}" for extension in ("m3u", "txt")]
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            root = f"http://127.0.0.1:{server.server_port}"
            incomplete = [
                ("Alpha HD", root + "/alpha.m3u8"),
                ("Bravo", root + "/bravo.m3u8"),
                ("Failed", root + "/missing.m3u8"),
            ]
            try:
                first = self.run_aggregator(incomplete, "--check", "--no-cache")
                self.assertIn("更新 1 个旧频道", first)
                self.assertIn("补充 1 个新频道", first)
                self.assertIn("1 个频道的备线从 1 条减至 0 条", first)
                for path in paths:
                    rows = parse_playlist(path.read_text(encoding="utf-8"), "未分类")
                    self.assertCountEqual([(ch.name, ch.url) for ch in rows], [
                        ("Alpha", root + "/alpha.m3u8"),
                        ("Bravo", root + "/bravo.m3u8"),
                        old_entries[2],
                    ])
                    self.assertTrue(all(ch.group == "港澳台" for ch in rows))
                snapshots = [path.read_bytes() for path in paths]
                retry = self.run_aggregator(incomplete, "--check", "--no-cache")
                self.assertIn("已保留原有输出文件", retry)
                self.assertEqual([path.read_bytes() for path in paths], snapshots)

                replacement = [("Alpha HD", root + "/alpha-replacement.m3u8"), *incomplete[1:]]
                refreshed = self.run_aggregator(replacement, "--check", "--no-cache")
                self.assertIn("更新 1 个旧频道", refreshed)
                self.assertIn("补充 0 个新频道", refreshed)
                for path in paths:
                    rows = parse_playlist(path.read_text(encoding="utf-8"), "未分类")
                    self.assertCountEqual([ch.url for ch in rows], [
                        root + "/alpha-replacement.m3u8", root + "/bravo.m3u8", old_entries[2][1],
                    ])

                recovered = replacement + [("Zeta", root + "/zeta.m3u8")]
                self.run_aggregator(recovered, "--check", "--no-cache")
                for path in paths:
                    text = path.read_text(encoding="utf-8")
                    rows = parse_playlist(text, "未分类")
                    self.assertCountEqual([ch.url for ch in rows], [
                        root + "/alpha-replacement.m3u8", root + "/bravo.m3u8", root + "/zeta.m3u8",
                    ])
                    self.assertNotIn(SUPPLEMENTAL_ATTR, text)
            finally:
                server.shutdown()
                thread.join()

    def test_export_with_snapshot_sized_mix(self):
        entries = [
            (f"Channel {idx}", f"http://127.0.0.1:21905/relay/{idx}.m3u8")
            for idx in range(472)
        ] + [
            (f"Channel {idx}", f"https://example.com/{idx}.m3u8")
            for idx in range(472, 624)
        ]
        result = self.run_aggregator(entries)
        self.assertIn("已排除 472 条", result)
        text = (self.output / "playlist.m3u").read_text(encoding="utf-8")
        self.assertEqual(len(parse_playlist(text, "fallback")), 152)
        self.assertEqual(len(read_retention_baseline(text)), 152)

    def test_checked_run_with_local_hls(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                manifest = self.path == "/channel.m3u8"
                data = b"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\n/segment.ts\n" if manifest else bytes(20000)
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl" if manifest else "video/MP2T")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.config["allow_private_streams"] = True
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{server.server_port}/channel.m3u8"
            try:
                self.run_aggregator([("Test HLS", url)], "--check", "--no-cache")
            finally:
                server.shutdown()
                thread.join()
        self.assertIn(url, (self.output / "playlist.m3u").read_text(encoding="utf-8"))

    def test_checked_export_uses_the_working_hls_variant_in_both_formats(self):
        responses = {
            "/master.m3u8": b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\n/bad.m3u8\n"
                            b"#EXT-X-STREAM-INF:BANDWIDTH=2000\n/good.m3u8\n",
            "/good.m3u8": b"#EXTM3U\n#EXTINF:6,\n/good.ts\n",
            "/good.ts": bytes(20000),
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                data = responses.get(self.path)
                if data is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.config["allow_private_streams"] = True
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            root = f"http://127.0.0.1:{server.server_port}"
            try:
                self.run_aggregator([("Channel", root + "/master.m3u8")], "--check", "--no-cache")
            finally:
                server.shutdown()
                thread.join()

        for extension in ("m3u", "txt"):
            path = self.output / f"playlist.{extension}"
            rows = parse_playlist(path.read_text(encoding="utf-8"), "fallback")
            self.assertEqual([row.url for row in rows], [root + "/good.m3u8"])

    def test_checked_export_sorts_only_playable_channels(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/down.m3u8":
                    self.send_error(404)
                    return
                if self.path.endswith(".m3u8"):
                    data = f"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\n{self.path.removesuffix('.m3u8')}.ts\n".encode()
                else:
                    data = self.path.encode().ljust(20000, b"0")
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.config["allow_private_streams"] = True
        self.config["channel_group_mapping"] = {"央视频道": ["cctv"]}
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            root = f"http://127.0.0.1:{server.server_port}"
            try:
                self.run_aggregator([
                    ("CCTV10", root + "/ten.m3u8"),
                    ("CCTV1", root + "/down.m3u8"),
                    ("CCTV2", root + "/two.m3u8"),
                ], "--check", "--no-cache")
            finally:
                server.shutdown()
                thread.join()
        for name in ("playlist.m3u", "playlist.txt"):
            with self.subTest(format=name):
                rows = parse_playlist((self.output / name).read_text(encoding="utf-8"), "fallback")
                self.assertEqual([row.name for row in rows], ["CCTV2", "CCTV10"])

    def test_private_mode_can_keep_lan_urls(self):
        self.config["allow_private_streams"] = True
        self.run_aggregator([("local", "http://192.168.1.20:1905/relay/a.m3u8")])
        self.assertIn("192.168.1.20", (self.output / "playlist.m3u").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
