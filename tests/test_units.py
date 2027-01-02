import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from src import ai, media, monitor, upload


class FakeResp:
    def __init__(self, status_code=200, json_data=None, headers=None, text=""):
        self.status_code = status_code
        self._json = json_data if json_data is not None else {}
        self.headers = headers or {}
        self.text = text or ""

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}: {self.text}")

    def json(self):
        return self._json


class AiTests(unittest.TestCase):
    def setUp(self):
        ai._GROQ_LLM_DEAD = False
        ai._GROQ_WHISPER_DEAD = False

    def test_json_from_plain_fenced_and_noisy(self):
        self.assertEqual(ai._json_from('{"clips": []}'), {"clips": []})
        self.assertEqual(ai._json_from('```json\n{"clips": [1]}\n```'), {"clips": [1]})
        noisy = 'Sure! Here you go: {"clips": [{"start": 1, "end": 2, "score": 8}]} hope that helps'
        self.assertEqual(ai._json_from(noisy)["clips"][0]["score"], 8)
        with self.assertRaises(ValueError):
            ai._json_from("not json at all")

    def test_pick_from_window_filters_bad_clips(self):
        payload = {"clips": [
            {"start": -5, "end": 20, "score": "8.5", "title": "ok"},
            {"start": 0, "end": 10, "score": 9, "title": "too short"},
            {"start": 0, "end": 999, "score": 9, "title": "too long"},
            {"start": 0, "end": 25, "score": 4, "title": "low score"},
            {"start": "x", "end": 25, "score": 9, "title": "bad start"},
        ]}
        with mock.patch.object(ai, "llm", return_value=json.dumps(payload)):
            good = ai._pick_from_window([{"start": 0, "end": 1, "text": "hi"}], "t", 18, 58, 2)
        self.assertEqual([c["title"] for c in good], ["ok"])
        self.assertEqual(good[0]["start"], 0.0)
        self.assertEqual(good[0]["end"], 20.0)

    def test_local_fallback_does_not_crash_on_tail_transcript(self):
        # Transcript ends mid-sentence: the old code indexed segments[len(segments)].
        segs = [
            {"start": i * 3.0, "end": i * 3.0 + 2.8, "text": f"segment {i} it was crazy"}
            for i in range(30)
        ]
        clips = ai._local_fallback_highlights(segs, "Test video", 18, 58, 2)
        self.assertTrue(clips)
        for cl in clips:
            self.assertGreaterEqual(cl["end"] - cl["start"], 18)
            self.assertLessEqual(cl["end"] - cl["start"], 58)
            self.assertLessEqual(cl["end"], segs[-1]["end"])

    def test_pick_highlights_uses_local_heuristic_when_llm_fails(self):
        segs = [
            {"start": i * 3.0, "end": i * 3.0 + 2.8, "text": f"this is insane moment {i}!"}
            for i in range(25)
        ]
        with mock.patch.object(ai, "llm", side_effect=RuntimeError("groq down")):
            clips = ai.pick_highlights(segs, "Test video", 18, 58, 2)
        self.assertTrue(1 <= len(clips) <= 2)

    def test_llm_falls_back_to_openrouter_when_configured(self):
        calls = []

        def fake_post(url, headers=None, timeout=None, json=None):
            calls.append((url, headers))
            if "groq" in url:
                return FakeResp(429, text="tokens per day limit reached")
            return FakeResp(200, {"choices": [{"message": {"content": '{"clips": []}'}}]})

        cfg_patch = {"llm": {
            "groq_model": "groq-x",
            "groq_fallback_models": [],
            "openrouter_models": [],
            "openrouter_auto": True,
        }}
        with mock.patch.object(ai, "CFG", cfg_patch), \
             mock.patch.object(ai, "ORKEY", "or-key"), \
             mock.patch.object(ai.requests, "post", side_effect=fake_post):
            out = ai.llm("sys", "user")
        self.assertEqual(out, '{"clips": []}')
        self.assertTrue(ai._GROQ_LLM_DEAD)
        self.assertEqual(calls[-1][0], ai.OR_URL)
        self.assertEqual(calls[-1][1]["Authorization"], "Bearer or-key")

    def test_groq_reasoning_model_retries_empty_content(self):
        payloads = []
        responses = [
            FakeResp(200, {"choices": [{"message": {"content": ""}}]}),
            FakeResp(200, {"choices": [{"message": {"content": '{"clips": []}'}}]}),
        ]

        def fake_post(url, headers=None, timeout=None, json=None):
            payloads.append(json)
            return responses[len(payloads) - 1]

        with mock.patch.object(ai.requests, "post", side_effect=fake_post):
            out = ai._chat(ai.GROQ_URL, {"Authorization": "Bearer k"},
                           "openai/gpt-oss-20b", "sys", "user")
        self.assertEqual(out, '{"clips": []}')
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[0]["reasoning_effort"], "low")
        self.assertGreater(payloads[1]["max_tokens"], payloads[0]["max_tokens"])

    def test_compact_sampling_covers_whole_video(self):
        segs = [{"start": i * 3.0, "end": i * 3.0 + 2.8, "text": f"plain line {i}"}
                for i in range(3000)]
        segs[5]["text"] = "this is insane!"
        segs[2990]["text"] = "no way this is crazy!"
        compact = ai._compact_transcript_segments(segs, max_segs=70)
        self.assertEqual(len(compact), 70)
        self.assertIn("insane", compact[0]["text"])
        self.assertIn("crazy", compact[-1]["text"])
        starts = [s["start"] for s in compact]
        self.assertEqual(starts, sorted(starts))

    def test_pick_highlights_tops_up_to_requested_count(self):
        segs = [{"start": i * 3.0, "end": i * 3.0 + 2.8, "text": f"this is insane moment {i}!"}
                for i in range(80)]
        llm_reply = json.dumps({"clips": [
            {"start": segs[10]["start"], "end": segs[10]["start"] + 20,
             "score": 9, "title": "one", "hook": "one", "summary": "one"}]})
        with mock.patch.object(ai, "llm", return_value=llm_reply):
            clips = ai.pick_highlights(segs, "Test video", 18, 58, 5)
        self.assertGreater(len(clips), 1)
        self.assertLessEqual(len(clips), 5)
        for i, a in enumerate(clips):
            for b in clips[i + 1:]:
                self.assertFalse(a["start"] < b["end"] - 5 and a["end"] > b["start"] + 5)

    def test_transcribe_retries_rate_limit_then_succeeds(self):
        responses = [
            FakeResp(429, text="rate limit, retry later"),
            FakeResp(200, {"segments": [{"start": 0.0, "end": 2.0, "text": " hello "}]}),
        ]
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.mp3")
            with open(p, "wb") as f:
                f.write(b"x")
            with mock.patch.object(ai.requests, "post", side_effect=responses), \
                 mock.patch.object(ai.time, "sleep", lambda *_: None):
                segs = ai.transcribe([{"path": p, "start": 10.0}])
        self.assertEqual(segs, [{"start": 10.0, "end": 12.0, "text": "hello"}])

    def test_transcribe_raises_after_persistent_429(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.mp3")
            with open(p, "wb") as f:
                f.write(b"x")
            with mock.patch.object(ai.requests, "post",
                                   return_value=FakeResp(429, text="rate limited")), \
                 mock.patch.object(ai.time, "sleep", lambda *_: None):
                with self.assertRaises(RuntimeError):
                    ai.transcribe([{"path": p, "start": 0.0}])


class MediaTests(unittest.TestCase):
    def test_srt_time_format_and_rollover(self):
        self.assertEqual(media._fmt(0), "00:00:00,000")
        self.assertEqual(media._fmt(59.9999), "00:01:00,000")
        self.assertEqual(media._fmt(3661.5), "01:01:01,500")
        self.assertEqual(media._fmt(-1), "00:00:00,000")

    def test_write_srt_skips_empty_and_outside_segments(self):
        segs = [
            {"start": 100.0, "end": 102.0, "text": "hello world again"},
            {"start": 102.0, "end": 103.0, "text": "   "},
            {"start": 120.0, "end": 122.0, "text": "outside clip"},
        ]
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sub.srt")
            media.write_srt(segs, 100.0, 104.0, p)
            with open(p) as f:
                body = f.read()
        self.assertIn("00:00:00,000 --> ", body)
        self.assertIn("HELLO WORLD AGAIN", body)
        self.assertNotIn("OUTSIDE CLIP", body)
        self.assertEqual(body.count("-->"), 1)

    def test_cookies_report_counts_and_detects_auth(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "cookies.txt")
            with open(p, "w") as f:
                f.write("# Netscape HTTP Cookie File\n")
                f.write(".youtube.com\tTRUE\t/\tTRUE\t0\t__Secure-1PSID\tsecret\n")
                f.write(".youtube.com\tTRUE\t/\tFALSE\t0\tPREF\tlang=en\n")
            r = media._cookies_report(p)
        self.assertIn("2 cookies", r)
        self.assertIn("__Secure-1PSID", r)

    def test_cookies_report_flags_missing_auth(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "cookies.txt")
            with open(p, "w") as f:
                f.write(".youtube.com\tTRUE\t/\tFALSE\t0\tPREF\tlang=en\n")
            r = media._cookies_report(p)
        self.assertIn("NONE", r)

    def test_cookies_report_lists_missing_login_cookies(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "cookies.txt")
            with open(p, "w") as f:
                f.write(".youtube.com\tTRUE\t/\tTRUE\t0\t__Secure-3PSID\tsecret\n")
            r = media._cookies_report(p)
        self.assertIn("__Secure-3PSID", r)
        self.assertIn("missing:", r)
        self.assertIn("LOGIN_INFO", r)
        self.assertIn("SAPISID", r)

    def test_cookies_jar_parses_httponly_lines(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "cookies.txt")
            with open(p, "w") as f:
                f.write("#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\t__Secure-1PSID\tabc\n")
                f.write(".youtube.com\tTRUE\t/\tFALSE\t0\tPREF\tlang=en\n")
            jar = media._cookies_jar(p)
        self.assertEqual(jar, {"__Secure-1PSID": "abc", "PREF": "lang=en"})

    def test_cookies_login_state(self):
        class Resp:
            def __init__(self, text, status=200):
                self.text = text
                self.status_code = status

        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "cookies.txt")
            with open(p, "w") as f:
                f.write(".youtube.com\tTRUE\t/\tTRUE\t0\t__Secure-1PSID\tabc\n")
            with mock.patch.object(media.requests, "get", return_value=Resp('x "LOGGED_IN":true y')):
                self.assertTrue(media._cookies_login_state(p))
            with mock.patch.object(media.requests, "get", return_value=Resp('x "LOGGED_IN":false y')):
                self.assertFalse(media._cookies_login_state(p))
            with mock.patch.object(media.requests, "get", return_value=Resp("err", status=429)):
                self.assertIsNone(media._cookies_login_state(p))
            empty = os.path.join(d, "empty.txt")
            open(empty, "w").close()
            self.assertFalse(media._cookies_login_state(empty))

    def test_proxy_comes_from_env_or_config(self):
        with mock.patch.dict(os.environ, {"YT_PROXY": "http://p:1"}):
            self.assertEqual(media._proxy(), "http://p:1")
        env = {k: v for k, v in os.environ.items() if k != "YT_PROXY"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(media._proxy(), "")

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_pick_audio_window_clamps_to_duration(self):
        # 32s of tone; window must stay inside the file.
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src.wav")
            import subprocess
            subprocess.run([
                "ffmpeg", "-nostdin", "-y", "-f", "lavfi",
                "-i", "sine=frequency=440:duration=32", src,
            ], check=True, capture_output=True)
            start, end = media.pick_audio_window(src, d, 18, 58)
        self.assertGreaterEqual(start, 0.0)
        self.assertLessEqual(end, 32.001)
        self.assertGreater(end, start)

    def test_wrap_text_respects_width(self):
        self.assertEqual(media._wrap_text("hello world", 20), ["hello world"])
        lines = media._wrap_text("this is the craziest thing i have seen", 16)
        self.assertEqual(lines, ["this is the", "craziest thing i", "have seen"])
        self.assertEqual(media._wrap_text("", 10), [])
        for line in lines:
            self.assertLessEqual(len(line), 16)

    def test_ass_time_format(self):
        self.assertEqual(media._ass_time(0), "0:00:00.00")
        self.assertEqual(media._ass_time(65.5), "0:01:05.50")
        self.assertEqual(media._ass_time(-3), "0:00:00.00")

    def test_ass_color_converts_rgb_to_bgr(self):
        self.assertEqual(media._ass_color("#FFE600"), "&H0000E6FF&")
        self.assertEqual(media._ass_color("#000000"), "&H00000000&")
        self.assertEqual(media._ass_color("nope"), "&H0000E5FF&")

    def test_caption_cues_split_words_and_timing(self):
        segs = [
            {"start": 10.0, "end": 13.0, "text": "this is absolutely insane right now"},
            {"start": 5.0, "end": 9.0, "text": "outside clip"},
        ]
        cues = media._caption_cues(segs, 9.0, 13.0)
        self.assertEqual([c["words"] for c in cues],
                         [["this", "is", "absolutely"], ["insane", "right", "now"]])
        self.assertEqual(cues[0]["start"], 10.0)
        self.assertAlmostEqual(cues[-1]["end"], 13.0, places=3)
        # key word = longest word in the cue ("absolutely", "insane")
        self.assertEqual(cues[0]["words"][cues[0]["key"]], "absolutely")
        self.assertEqual(cues[1]["words"][cues[1]["key"]], "insane")
        for a, b in zip(cues, cues[1:]):
            self.assertAlmostEqual(a["end"], b["start"], places=3)

    def test_write_ass_outputs_pop_captions_with_highlight(self):
        segs = [{"start": 0.5, "end": 2.0, "text": "this is insane"}]
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "subs.ass")
            media.write_ass(segs, 0.0, 2.0, p, highlight="#FFE600")
            with open(p, encoding="utf-8") as f:
                body = f.read()
        self.assertIn("PlayResX: 1080", body)
        self.assertIn("PlayResY: 1920", body)
        self.assertIn("Style: Pop,DejaVu Sans,84", body)
        self.assertIn("Dialogue: 0,0:00:00.50,0:00:02.00,Pop", body)
        self.assertIn("THIS IS {\\c&H0000E6FF&}INSANE{\\c&H00FFFFFF&}", body)
        self.assertIn("\\fscx78\\fscy78", body)
        self.assertIn("\\t(0,90,\\fscx106\\fscy106)", body)
        self.assertEqual(body.count("Dialogue:"), 1)

    def test_pick_tweet_caption(self):
        cfg = {"tweet_captions": ["  ", "one", "", "two"]}
        seen = {media.pick_tweet_caption(cfg) for _ in range(30)}
        self.assertTrue(seen <= {"one", "two"})
        self.assertTrue(seen)
        self.assertEqual(media.pick_tweet_caption({"tweet_captions": []}), "")
        self.assertEqual(media.pick_tweet_caption({}), "")

    def test_brand_defaults(self):
        b = media._brand({"name": "  ", "handle": None})
        self.assertEqual(b["name"], "ClipFarmer")
        self.assertEqual(b["handle"], "")
        b = media._brand({"name": "me", "handle": "@me", "logo": "assets/logo.png"})
        self.assertEqual(b, {"name": "me", "handle": "@me", "logo": "assets/logo.png"})
        self.assertIsNone(media._logo_path("does/not/exist.png"))


class UploadTests(unittest.TestCase):
    def _run_upload(self, init_resp, put_resp=None):
        put_resp = put_resp or FakeResp(200, {"id": "VID123"})
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "clip.mp4")
            with open(p, "wb") as f:
                f.write(b"0123456789")
            with mock.patch.dict(os.environ, {
                "YT_CLIENT_ID": "cid", "YT_CLIENT_SECRET": "sec", "YT_REFRESH_TOKEN": "ref",
            }), \
                 mock.patch.object(upload.requests, "post",
                                   side_effect=[FakeResp(200, {"access_token": "tok"}), init_resp]) as post, \
                 mock.patch.object(upload.requests, "put", return_value=put_resp) as put:
                result = upload.upload(p, "T" * 150, "D" * 6000)
        return result, post, put

    def test_upload_flow_success(self):
        init = FakeResp(200, {}, headers={"Location": "https://upload.example/session"})
        result, post, put = self._run_upload(init)
        self.assertEqual(result, "VID123")
        init_call = post.call_args_list[1]
        self.assertEqual(init_call.kwargs["headers"]["X-Upload-Content-Length"], "10")
        self.assertEqual(len(init_call.kwargs["json"]["snippet"]["title"]), 100)
        self.assertEqual(len(init_call.kwargs["json"]["snippet"]["description"]), 4900)
        put_kwargs = put.call_args.kwargs
        self.assertEqual(put.call_args.args[0], "https://upload.example/session")
        self.assertEqual(put_kwargs["headers"]["Content-Length"], "10")
        self.assertEqual(put_kwargs["headers"]["Content-Type"], "video/mp4")

    def test_quota_exceeded_is_reported(self):
        init = FakeResp(403, text='{"error": {"errors": [{"reason": "quotaExceeded"}]}}')
        with self.assertRaises(RuntimeError) as ctx:
            self._run_upload(init)
        self.assertIn("quotaExceeded", str(ctx.exception))

    def test_upload_limit_exceeded_is_reported(self):
        init = FakeResp(400, text='{"error": {"errors": [{"reason": "uploadLimitExceeded"}]}}')
        with self.assertRaises(RuntimeError) as ctx:
            self._run_upload(init)
        self.assertIn("uploadLimitExceeded", str(ctx.exception))


class MonitorTests(unittest.TestCase):
    def _entries(self):
        return [
            SimpleNamespace(yt_videoid="long1", link="https://www.youtube.com/watch?v=long1",
                            title="A long form video"),
            SimpleNamespace(yt_videoid="short1", link="https://www.youtube.com/shorts/short1",
                            title="A short"),
        ]

    def _run(self, state, backfill):
        with mock.patch.object(monitor, "_channel_id", return_value="UC123"), \
             mock.patch.object(monitor.feedparser, "parse",
                               return_value=SimpleNamespace(entries=self._entries())):
            return monitor.new_videos("chan", state, backfill=backfill)

    def test_first_run_without_backfill_marks_seen_and_skips(self):
        state = {"seen_videos": [], "uploaded_clips": [], "initialized": False}
        out = self._run(state, backfill=False)
        self.assertEqual(out, [])
        self.assertIn("long1", state["seen_videos"])
        self.assertIn("short1", state["seen_videos"])

    def test_first_run_with_backfill_returns_videos(self):
        state = {"seen_videos": [], "uploaded_clips": [], "initialized": False}
        out = self._run(state, backfill=True)
        self.assertEqual([v["id"] for v in out], ["long1"])
        self.assertIn("short1", state["seen_videos"])

    def test_initialized_state_returns_new_videos_only_once(self):
        state = {"seen_videos": [], "uploaded_clips": [], "initialized": True}
        out = self._run(state, backfill=True)
        self.assertEqual([v["id"] for v in out], ["long1"])
        state["seen_videos"].append("long1")
        self.assertEqual(self._run(state, backfill=True), [])

    def test_ytdlp_common_uses_proxy_and_cookies(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "cookies.txt"), "w") as f:
                f.write("x")
            cwd = os.getcwd()
            os.chdir(d)
            try:
                with mock.patch.dict(os.environ, {"YT_PROXY": "socks5://127.0.0.1:1080"}):
                    args = monitor._ytdlp_common()
            finally:
                os.chdir(cwd)
        self.assertEqual(args[args.index("--proxy") + 1], "socks5://127.0.0.1:1080")
        self.assertEqual(args[args.index("--cookies") + 1], "cookies.txt")


if __name__ == "__main__":
    unittest.main()
