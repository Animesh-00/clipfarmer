"""End-to-end pipeline tests.

External services (yt-dlp, Groq, YouTube upload) are mocked; ffmpeg rendering
is real, so these tests prove a clip is actually rendered and uploaded as a
vertical video with audio.
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from unittest import mock

from src import ai, config, main, media, upload

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _make_video(path, duration, size="320x180"):
    subprocess.run([
        "ffmpeg", "-nostdin", "-y",
        "-f", "lavfi", "-i", f"testsrc=size={size}:rate=24:duration={duration}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", path,
    ], check=True, capture_output=True)


def _probe(path):
    out = subprocess.run([
        "ffprobe", "-v", "error", "-show_entries",
        "stream=codec_type,codec_name,width,height:format=duration",
        "-of", "json", path,
    ], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not installed")
class PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="cf_pipeline_")
        cls.source = os.path.join(cls.tmp, "source.mp4")
        _make_video(cls.source, 100)
        cls.short_source = os.path.join(cls.tmp, "short.mp4")
        _make_video(cls.short_source, 20)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self._cfg_snapshot = json.loads(json.dumps(config.CFG))
        config.CFG["clip"].update({
            "width": 540,
            "height": 960,
            "min_duration": 18,
            "max_duration": 30,
            "max_clips_per_video": 2,
        })
        self.out_dir = tempfile.mkdtemp(prefix="out_", dir=self.tmp)
        self.uploaded = []

    def tearDown(self):
        config.CFG.clear()
        config.CFG.update(self._cfg_snapshot)

    # -- helpers -----------------------------------------------------------
    def _fake_download(self, url, out_dir, source=None):
        os.makedirs(out_dir, exist_ok=True)
        dst = os.path.join(out_dir, "source.mp4")
        shutil.copyfile(source or self.source, dst)
        return dst

    def _fake_upload(self, path, title, description, **kwargs):
        vid = f"VID{len(self.uploaded) + 1}"
        saved = os.path.join(self.out_dir, vid + ".mp4")
        shutil.copyfile(path, saved)
        self.uploaded.append({
            "path": saved, "title": title, "description": description, "kwargs": kwargs,
        })
        return vid

    def _segments(self, start=10.0, count=14):
        return [
            {"start": start + i * 2.0, "end": start + i * 2.0 + 1.9,
             "text": f"this is test subtitle line {i}"}
            for i in range(count)
        ]

    def _run(self, *, source=None, transcribe=None, llm=None, extract=None,
             pick_window=None, local_whisper=None, upload_effect=None):
        state = {"seen_videos": [], "uploaded_clips": [], "initialized": True}
        video = {
            "id": "abc123", "title": "Original long title",
            "url": "https://www.youtube.com/watch?v=abc123", "channel": "test",
        }
        patches = [
            mock.patch.object(media, "download_video",
                              side_effect=lambda url, out: self._fake_download(url, out, source)),
            mock.patch.object(media, "extract_audio_chunks",
                              side_effect=extract or (lambda src, work: [{"path": "x", "start": 0.0}])),
            mock.patch.object(ai, "transcribe",
                              side_effect=transcribe or (lambda chunks: self._segments())),
            mock.patch.object(ai, "llm",
                              side_effect=llm or (lambda system, user: json.dumps({
                                  "clips": [{"start": 10.0, "end": 38.0, "score": 9,
                                             "hook": "Hook", "title": "Test clip",
                                             "summary": "Summary"}],
                              }))),
            mock.patch.object(upload, "upload", side_effect=upload_effect or self._fake_upload),
            mock.patch.object(main.time, "sleep", lambda *_: None),
        ]
        if pick_window:
            patches.append(mock.patch.object(media, "pick_audio_window", side_effect=pick_window))
        if local_whisper:
            patches.append(mock.patch.object(ai, "transcribe_local_window", side_effect=local_whisper))

        log = io.StringIO()
        with ExitStack() as stack, contextlib.redirect_stdout(log):
            for p in patches:
                stack.enter_context(p)
            budget = main.process_video(video, state, 1)
        return state, budget, log.getvalue()

    def _assert_vertical_video(self, path, want_streams=True):
        info = _probe(path)
        streams = info["streams"]
        videos = [s for s in streams if s["codec_type"] == "video"]
        audios = [s for s in streams if s["codec_type"] == "audio"]
        if want_streams:
            self.assertEqual(len(videos), 1, f"expected 1 video stream, got {streams}")
            self.assertEqual(videos[0]["codec_name"], "h264")
            self.assertEqual((videos[0]["width"], videos[0]["height"]), (540, 960))
            self.assertEqual(len(audios), 1, f"expected 1 audio stream, got {streams}")
            self.assertEqual(audios[0]["codec_name"], "aac")
        return videos, audios, float(info["format"]["duration"])

    # -- tests -------------------------------------------------------------
    def test_llm_path_uploads_vertical_video_with_audio(self):
        state, budget, log = self._run()
        self.assertEqual(budget, 0)
        self.assertEqual(state["uploaded_clips"], ["abc123:10:38"])
        self.assertEqual(len(self.uploaded), 1)
        up = self.uploaded[0]

        videos, audios, dur = self._assert_vertical_video(up["path"])
        self.assertTrue(26.0 <= dur <= 30.0, f"unexpected clip duration {dur}")

        # The main filter graph (subtitles + watermark + phonk bed + amix) ran;
        # the simple fallback renderer was not needed.
        self.assertIn("AURA clip rendered", log)
        self.assertNotIn("main render failed", log)

        self.assertEqual(up["title"], "Test clip #shorts")
        self.assertIn("Summary", up["description"])
        self.assertIn("https://www.youtube.com/watch?v=abc123", up["description"])
        self.assertEqual(up["kwargs"]["privacy"], config.CFG["upload"]["privacy"])
        self.assertEqual(up["kwargs"]["category_id"], config.CFG["upload"]["category_id"])

    def test_groq_whisper_down_falls_back_to_local_whisper(self):
        def boom(chunks):
            raise RuntimeError("Whisper daily limit hit")

        def local_window(src, start, end, work):
            return [
                {"start": 5.0 + i * 2.0, "end": 5.0 + i * 2.0 + 1.8,
                 "text": f"local subtitle {i}"}
                for i in range(13)
            ]

        llm = mock.Mock(side_effect=AssertionError("LLM should not be called here"))
        state, budget, log = self._run(
            transcribe=boom,
            pick_window=lambda *a, **k: (5.0, 32.0),
            local_whisper=local_window,
            llm=llm,
        )
        self.assertEqual(budget, 0)
        self.assertEqual(state["uploaded_clips"], ["abc123:5:32"])
        self.assertEqual(len(self.uploaded), 1)
        self.assertEqual(llm.call_count, 0)

        _, _, dur = self._assert_vertical_video(self.uploaded[0]["path"])
        self.assertTrue(25.0 <= dur <= 28.0, f"unexpected clip duration {dur}")
        self.assertTrue(self.uploaded[0]["title"].startswith("local subtitle"))
        self.assertTrue(self.uploaded[0]["title"].endswith("#shorts"))
        self.assertIn("AURA clip rendered", log)
        self.assertNotIn("main render failed", log)

    def test_llm_down_uses_local_heuristic_and_still_uploads(self):
        def llm_down(system, user):
            raise RuntimeError("All LLM providers failed")

        state, budget, log = self._run(llm=llm_down)
        self.assertEqual(budget, 0)
        self.assertEqual(len(self.uploaded), 1)
        self.assertEqual(len(state["uploaded_clips"]), 1)
        key = state["uploaded_clips"][0]
        start, end = (int(x) for x in key.split(":")[1:])
        self.assertTrue(18 <= end - start <= 30, f"heuristic clip length off: {key}")
        self._assert_vertical_video(self.uploaded[0]["path"])
        self.assertNotIn("main render failed", log)

    def test_short_video_is_skipped_and_marked_seen(self):
        state, budget, log = self._run(source=self.short_source)
        self.assertEqual(budget, 1)
        self.assertEqual(self.uploaded, [])
        self.assertIn("abc123", state["seen_videos"])
        self.assertIn("skipping very short video", log)

    def test_upload_limit_error_ends_run_without_crashing(self):
        def limited(path, title, description, **kwargs):
            raise RuntimeError("uploadLimitExceeded: YouTube daily upload limit hit")

        state, budget, log = self._run(upload_effect=limited)
        self.assertEqual(budget, 0)
        self.assertEqual(state["uploaded_clips"], [])
        self.assertIn("ending run", log)


if __name__ == "__main__":
    unittest.main()
