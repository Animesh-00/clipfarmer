import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from src import config, media, thirdparty


class FakeStream:
    def __init__(self, body=b"", headers=None, status=200, json_data=None):
        self._body = body
        self.headers = headers or {}
        self.status_code = status
        self._json = json_data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]


MP4_BYTES = b"\x00" * 120_000


def _piped_info():
    return {
        "title": "Test video",
        "videoStreams": [
            {"itag": -1, "quality": "LBRY", "mimeType": "video/mp4",
             "videoOnly": False, "url": "https://player.odycdn.com/mirror.mp4"},
            {"itag": 18, "quality": "360p", "mimeType": "video/mp4",
             "videoOnly": False, "url": "https://proxy.example/videoplayback?itag=18"},
            {"itag": 22, "quality": "720p", "mimeType": "video/mp4",
             "videoOnly": False, "url": "https://proxy.example/videoplayback?itag=22"},
        ],
        "audioStreams": [],
    }


class VideoIdTests(unittest.TestCase):
    def test_watch_short_and_shortlink_urls(self):
        self.assertEqual(thirdparty.video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
                         "dQw4w9WgXcQ")
        self.assertEqual(thirdparty.video_id("https://www.youtube.com/shorts/abcDEF12345"),
                         "abcDEF12345")
        self.assertEqual(thirdparty.video_id("https://youtu.be/dQw4w9WgXcQ?t=10"),
                         "dQw4w9WgXcQ")
        self.assertEqual(thirdparty.video_id("https://www.youtube.com/live/dQw4w9WgXcQ"),
                         "dQw4w9WgXcQ")
        self.assertIsNone(thirdparty.video_id("https://example.com/not-a-video"))


class PipedTests(unittest.TestCase):
    def test_pick_prefers_highest_youtube_muxed_ignoring_lbry_mirror(self):
        vurl, aurl, label = thirdparty.pick_piped_stream(_piped_info())
        self.assertEqual(vurl, "https://proxy.example/videoplayback?itag=22")
        self.assertIsNone(aurl)
        self.assertEqual(label, "720p muxed")

    def test_pick_respects_max_height(self):
        vurl, _, _ = thirdparty.pick_piped_stream(_piped_info(), max_height=480)
        self.assertEqual(vurl, "https://proxy.example/videoplayback?itag=18")

    def test_pick_adaptive_video_plus_audio(self):
        info = {
            "videoStreams": [
                {"itag": 137, "quality": "1080p", "mimeType": "video/mp4",
                 "videoOnly": True, "url": "https://proxy.example/v137"},
            ],
            "audioStreams": [
                {"itag": 139, "mimeType": "audio/mp4", "bitrate": 48000,
                 "url": "https://proxy.example/a139"},
                {"itag": 140, "mimeType": "audio/mp4", "bitrate": 128000,
                 "url": "https://proxy.example/a140"},
            ],
        }
        vurl, aurl, label = thirdparty.pick_piped_stream(info)
        self.assertEqual(vurl, "https://proxy.example/v137")
        self.assertEqual(aurl, "https://proxy.example/a140")
        self.assertIn("adaptive", label)

    def test_pick_returns_none_when_only_mirror_streams(self):
        info = _piped_info()
        info["videoStreams"] = [info["videoStreams"][0]]
        self.assertIsNone(thirdparty.pick_piped_stream(info))

    def test_download_piped_falls_through_dead_instance(self):
        calls = []

        def fake_get(url, headers=None, timeout=None, stream=None, proxies=None):
            calls.append(url)
            if "dead.example" in url:
                raise RuntimeError("connection refused")
            if url.endswith("/streams/dQw4w9WgXcQ"):
                return FakeStream(json_data=_piped_info(), status=200)
            return FakeStream(body=MP4_BYTES, headers={"Content-Length": str(len(MP4_BYTES))})

        with tempfile.TemporaryDirectory() as d:
            log = io.StringIO()
            with mock.patch.object(thirdparty.requests, "get", side_effect=fake_get), \
                 contextlib.redirect_stdout(log):
                path = thirdparty.download_piped(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ", d,
                    ["https://dead.example", "https://live.example"])
            self.assertEqual(path, os.path.join(d, "source.mp4"))
            self.assertEqual(os.path.getsize(path), len(MP4_BYTES))
        self.assertTrue(calls[0].startswith("https://dead.example/"))
        self.assertTrue(calls[1].startswith("https://live.example/"))
        self.assertIn("dead.example", log.getvalue())
        self.assertIn("third-party (Piped) ready", log.getvalue())

    def test_download_piped_raises_when_all_instances_fail(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(thirdparty.requests, "get",
                                   side_effect=RuntimeError("blocked")), \
                 contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(RuntimeError) as ctx:
                    thirdparty.download_piped(
                        "https://www.youtube.com/watch?v=dQw4w9WgXcQ", d,
                        ["https://a.example", "https://b.example"])
        self.assertIn("all Piped instances failed", str(ctx.exception))


class CobaltTests(unittest.TestCase):
    def test_download_cobalt_tunnel(self):
        posted = {}

        def fake_post(url, json=None, headers=None, timeout=None):
            posted["url"] = url
            posted["json"] = json
            posted["headers"] = headers
            return FakeStream(json_data={"status": "tunnel",
                                         "url": "https://cobalt.example/tunnel?id=1"},
                              status=200)

        def fake_get(url, **kwargs):
            self.assertEqual(url, "https://cobalt.example/tunnel?id=1")
            return FakeStream(body=MP4_BYTES)

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(thirdparty.requests, "post", side_effect=fake_post), \
                 mock.patch.object(thirdparty.requests, "get", side_effect=fake_get), \
                 contextlib.redirect_stdout(io.StringIO()):
                path = thirdparty.download_cobalt(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ", d,
                    "https://cobalt.example", api_key="k1")
            self.assertEqual(path, os.path.join(d, "source.mp4"))
            self.assertEqual(os.path.getsize(path), len(MP4_BYTES))
        self.assertEqual(posted["url"], "https://cobalt.example/")
        self.assertEqual(posted["headers"]["Authorization"], "Api-Key k1")
        self.assertEqual(posted["json"]["url"], "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_download_cobalt_reports_error_code(self):
        resp = FakeStream(json_data={"status": "error",
                                     "error": {"code": "error.api.auth.jwt.missing"}},
                          status=400)
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(thirdparty.requests, "post", return_value=resp), \
                 contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(RuntimeError) as ctx:
                    thirdparty.download_cobalt(
                        "https://www.youtube.com/watch?v=dQw4w9WgXcQ", d,
                        "https://api.cobalt.tools")
        self.assertIn("error.api.auth.jwt.missing", str(ctx.exception))


class CobaltCommunityTests(unittest.TestCase):
    RELAY_ERR = FakeStream(json_data={
        "status": "error",
        "error": {"code": "relay.all_instances_failed",
                  "context": {"message": "All configured instances failed",
                              "attempts": ["a: error.api.youtube.login"]}},
    }, status=502)
    RELAY_TUNNEL = FakeStream(json_data={
        "status": "tunnel", "url": "https://nuko-c.example/tunnel?id=1"})
    JWT_ERR = FakeStream(json_data={
        "status": "error", "error": {"code": "error.api.auth.jwt.missing"}}, status=400)

    def test_retries_until_relay_answers(self):
        posted = []

        def fake_post(url, json=None, headers=None, timeout=None):
            posted.append((url, json["videoQuality"]))
            if len(posted) < 4:
                return self.RELAY_ERR
            return self.RELAY_TUNNEL

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(thirdparty.requests, "post", side_effect=fake_post), \
                 mock.patch.object(thirdparty.requests, "get",
                                   return_value=FakeStream(body=MP4_BYTES)), \
                 mock.patch.object(thirdparty.time, "sleep", lambda *_: None), \
                 contextlib.redirect_stdout(io.StringIO()) as log:
                path = thirdparty.download_cobalt_community(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ", d,
                    ["https://relay.example"], rounds=4, delay=0)
            self.assertEqual(path, os.path.join(d, "source.mp4"))
            self.assertEqual(os.path.getsize(path), len(MP4_BYTES))
        # one request per round, quality stepping down each round
        self.assertEqual(len(posted), 4)
        self.assertEqual([q for _, q in posted], ["1080", "720", "480", "360"])
        self.assertIn("Cobalt community round 4/4", log.getvalue())
        self.assertIn("answered (q=360)", log.getvalue())

    def test_waits_for_rate_limit_reset_instead_of_hammering(self):
        posted = []
        sleeps = []

        def fake_post(url, json=None, headers=None, timeout=None):
            posted.append(json["videoQuality"])
            if len(posted) == 1:
                return FakeStream(json_data={
                    "status": "error",
                    "error": {"code": "relay.all_instances_failed"},
                }, status=502, headers={"RateLimit-Remaining": "0",
                                        "RateLimit-Reset": "180"})
            return self.RELAY_TUNNEL

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(thirdparty.requests, "post", side_effect=fake_post), \
                 mock.patch.object(thirdparty.requests, "get",
                                   return_value=FakeStream(body=MP4_BYTES)), \
                 mock.patch.object(thirdparty.time, "sleep", lambda s: sleeps.append(s)), \
                 contextlib.redirect_stdout(io.StringIO()) as log:
                path = thirdparty.download_cobalt_community(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ", d,
                    ["https://relay.example"], rounds=3, delay=0)
            self.assertTrue(os.path.exists(path))
        self.assertTrue(any(s >= 180 for s in sleeps), sleeps)
        self.assertIn("rate limited", log.getvalue())
        self.assertEqual(len(posted), 2)

    def test_empty_tunnel_download_is_retried(self):
        gets = []

        def fake_get(url, **kwargs):
            gets.append(url)
            if len(gets) == 1:
                return FakeStream(body=b"", headers={"Content-Length": "0"})
            return FakeStream(body=MP4_BYTES)

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(thirdparty.requests, "post",
                                   return_value=self.RELAY_TUNNEL), \
                 mock.patch.object(thirdparty.requests, "get", side_effect=fake_get), \
                 mock.patch.object(thirdparty.time, "sleep", lambda *_: None), \
                 contextlib.redirect_stdout(io.StringIO()) as log:
                path = thirdparty.download_cobalt_community(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ", d,
                    ["https://relay.example"], rounds=2, delay=0)
            self.assertEqual(os.path.getsize(path), len(MP4_BYTES))
        self.assertEqual(len(gets), 2)
        self.assertIn("tunnel failed", log.getvalue())

    def test_expired_tunnel_is_not_downloaded(self):
        exp = (thirdparty.time.time() - 60) * 1000
        tunnel = FakeStream(json_data={
            "status": "tunnel",
            "url": f"https://relay.example/tunnel/clxxped?id=1&exp={int(exp)}&sig=x"})

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(thirdparty.requests, "post", return_value=tunnel), \
                 mock.patch.object(thirdparty.requests, "get",
                                   side_effect=AssertionError("must not fetch expired tunnel")), \
                 mock.patch.object(thirdparty.time, "sleep", lambda *_: None), \
                 contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(RuntimeError) as ctx:
                    thirdparty.download_cobalt_community(
                        "https://www.youtube.com/watch?v=dQw4w9WgXcQ", d,
                        ["https://relay.example"], rounds=1, delay=0)
        self.assertIn("expired", str(ctx.exception))

    def test_jwt_instance_is_skipped_after_first_refusal(self):
        calls = []

        def fake_post(url, json=None, headers=None, timeout=None):
            calls.append(url)
            if "jwt.example" in url:
                return self.JWT_ERR
            return self.RELAY_TUNNEL

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(thirdparty.requests, "post", side_effect=fake_post), \
                 mock.patch.object(thirdparty.requests, "get",
                                   return_value=FakeStream(body=MP4_BYTES)), \
                 mock.patch.object(thirdparty.time, "sleep", lambda *_: None), \
                 contextlib.redirect_stdout(io.StringIO()):
                thirdparty.download_cobalt_community(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ", d,
                    ["https://jwt.example", "https://plain.example"], rounds=3, delay=0)
        jwt_calls = [c for c in calls if "jwt.example" in c]
        self.assertEqual(len(jwt_calls), 1)
        self.assertEqual(len(calls), 2)

    def test_raises_after_all_rounds_fail(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(thirdparty.requests, "post",
                                   return_value=self.RELAY_ERR), \
                 mock.patch.object(thirdparty.time, "sleep", lambda *_: None), \
                 contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(RuntimeError) as ctx:
                    thirdparty.download_cobalt_community(
                        "https://www.youtube.com/watch?v=dQw4w9WgXcQ", d,
                        ["https://relay.example"], rounds=2, delay=0)
        self.assertIn("cobalt community failed", str(ctx.exception))
        self.assertIn("relay.all_instances_failed", str(ctx.exception))


class DownloadOrderTests(unittest.TestCase):
    def setUp(self):
        self._cfg = config.CFG.get("download")
        config.CFG["download"] = {"thirdparty_first": True}

    def tearDown(self):
        if self._cfg is None:
            config.CFG.pop("download", None)
        else:
            config.CFG["download"] = self._cfg

    def _fake_source(self, out_dir):
        os.makedirs(out_dir, exist_ok=True)
        p = os.path.join(out_dir, "source.mp4")
        with open(p, "wb") as f:
            f.write(MP4_BYTES)
        return p

    def test_thirdparty_is_tried_first_and_skips_ytdlp(self):
        def fake_tp(url, out_dir):
            return self._fake_source(out_dir)

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(media, "_thirdparty_download", side_effect=fake_tp) as tp, \
                 mock.patch.object(media, "_ytdlp_download",
                                   side_effect=AssertionError("yt-dlp must not run")), \
                 contextlib.redirect_stdout(io.StringIO()):
                path = media.download_video("https://www.youtube.com/watch?v=dQw4w9WgXcQ", d)
            self.assertTrue(os.path.exists(path))
            self.assertEqual(tp.call_count, 1)

    def test_falls_back_to_ytdlp_when_all_thirdparty_fail(self):
        def fake_ytdlp(url, out_dir, allow_thirdparty_fallback=False):
            return self._fake_source(out_dir)

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(media, "_thirdparty_download",
                                   side_effect=RuntimeError("piped,cobalt down")), \
                 mock.patch.object(media, "_ytdlp_download", side_effect=fake_ytdlp) as yt, \
                 contextlib.redirect_stdout(io.StringIO()) as log:
                path = media.download_video("https://www.youtube.com/watch?v=dQw4w9WgXcQ", d)
            self.assertTrue(os.path.exists(path))
            self.assertEqual(yt.call_count, 1)
        self.assertIn("all third-party sources failed", log.getvalue())

    def test_thirdparty_first_false_uses_ytdlp_first(self):
        config.CFG["download"] = {"thirdparty_first": False}

        def fake_tp(url, out_dir):
            return self._fake_source(out_dir)

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(media, "_ytdlp_download",
                                   side_effect=AssertionError("yt-dlp should be first")), \
                 mock.patch.object(media, "_thirdparty_download", side_effect=fake_tp):
                with contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(AssertionError):
                        media.download_video("https://www.youtube.com/watch?v=dQw4w9WgXcQ", d)

    def test_thirdparty_settings_read_config_and_env(self):
        config.CFG["download"] = {
            "piped_instances": ["https://a.example"],
            "cobalt_api_url": "https://cobalt.example",
            "cobalt_api_key": "k",
            "cobalt_instances": ["https://c1.example", "https://c2.example"],
            "cobalt_rounds": 5,
        }
        env = {k: v for k, v in os.environ.items()
               if k not in ("PIPED_INSTANCES", "COBALT_API_URL", "COBALT_API_KEY",
                            "COBALT_INSTANCES")}
        with mock.patch.dict(os.environ, env, clear=True):
            s = media._thirdparty_settings()
        self.assertEqual(s["instances"], ["https://a.example"])
        self.assertEqual(s["cobalt_url"], "https://cobalt.example")
        self.assertEqual(s["cobalt_instances"], ["https://c1.example", "https://c2.example"])
        self.assertEqual(s["cobalt_rounds"], 5)
        with mock.patch.dict(os.environ, {**env, "PIPED_INSTANCES": "https://b.example,https://c.example",
                                          "COBALT_API_URL": "https://env-cobalt.example",
                                          "COBALT_INSTANCES": "https://env1.example,https://env2.example"}):
            s = media._thirdparty_settings()
        self.assertEqual(s["instances"], ["https://b.example", "https://c.example"])
        self.assertEqual(s["cobalt_url"], "https://env-cobalt.example")
        self.assertEqual(s["cobalt_instances"], ["https://env1.example", "https://env2.example"])

    def test_thirdparty_settings_defaults_to_community_cobalt(self):
        config.CFG["download"] = {"thirdparty_first": True}
        env = {k: v for k, v in os.environ.items()
               if k not in ("PIPED_INSTANCES", "COBALT_API_URL", "COBALT_API_KEY",
                            "COBALT_INSTANCES")}
        with mock.patch.dict(os.environ, env, clear=True):
            s = media._thirdparty_settings()
        self.assertEqual(s["cobalt_instances"], thirdparty.DEFAULT_COBALT_INSTANCES)
        self.assertEqual(s["cobalt_rounds"], 3)

    def test_thirdparty_download_chain_cobalt_then_community_then_piped(self):
        config.CFG["download"] = {
            "thirdparty_first": True,
            "piped_instances": ["https://piped.example"],
            "cobalt_api_url": "https://cobalt.example",
            "cobalt_instances": ["https://community.example"],
        }
        calls = []

        def fake_cobalt(*a, **k):
            calls.append("cobalt")
            raise RuntimeError("cobalt down")

        def fake_community(url, out_dir, instances=None, rounds=3, **k):
            calls.append(f"community:{instances[0]}:r{rounds}")
            raise RuntimeError("community down")

        def fake_piped(url, out_dir, instances, **k):
            calls.append(f"piped:{instances[0]}")
            return self._fake_source(out_dir)

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(thirdparty, "download_cobalt", side_effect=fake_cobalt), \
                 mock.patch.object(thirdparty, "download_cobalt_community", side_effect=fake_community), \
                 mock.patch.object(thirdparty, "download_piped", side_effect=fake_piped), \
                 contextlib.redirect_stdout(io.StringIO()):
                path = media._thirdparty_download("https://www.youtube.com/watch?v=dQw4w9WgXcQ", d)
            self.assertTrue(os.path.exists(path))
        self.assertEqual(calls, ["cobalt", "community:https://community.example:r3",
                                 "piped:https://piped.example"])

    def test_thirdparty_download_community_success_skips_piped(self):
        config.CFG["download"] = {
            "thirdparty_first": True,
            "piped_instances": ["https://piped.example"],
            "cobalt_api_url": "",
            "cobalt_instances": ["https://community.example"],
            "cobalt_rounds": 2,
        }

        def fake_community(url, out_dir, instances=None, rounds=3, **k):
            self.assertEqual(rounds, 2)
            return self._fake_source(out_dir)

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(thirdparty, "download_cobalt_community", side_effect=fake_community), \
                 mock.patch.object(thirdparty, "download_piped",
                                   side_effect=AssertionError("piped must not run")), \
                 contextlib.redirect_stdout(io.StringIO()):
                path = media._thirdparty_download("https://www.youtube.com/watch?v=dQw4w9WgXcQ", d)
            self.assertTrue(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
