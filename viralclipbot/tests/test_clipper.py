"""Pure tests for caption/thumbnail helpers that do not need FFmpeg installed."""
import re

from viralclipbot import clipper
from viralclipbot.config import Settings


def make_transcript():
    lines = [
        (0.0, 2.0, "Welcome back to the channel."),
        (2.0, 6.0, "Here is the secret nobody tells you about saving money."),
        (6.0, 9.0, "Most people make this huge mistake with their first paycheck."),
        (9.0, 13.0, "The truth is actually simple and it changed my life."),
        (13.0, 17.0, "Step one is to track every single expense for thirty days."),
        (17.0, 20.0, "Thanks for watching and subscribe."),
    ]
    return {
        "video_id": "vid",
        "duration": 20.0,
        "segments": [{"start": s, "end": e, "text": t} for s, e, t in lines],
    }


def parse_srt(text):
    blocks = []
    for raw in re.split(r"\n\s*\n", text.strip()):
        if not raw.strip():
            continue
        lines = raw.strip().splitlines()
        blocks.append(
            {
                "index": int(lines[0]),
                "timing": lines[1],
                "text_lines": lines[2:],
            }
        )
    return blocks


def srt_seconds(stamp):
    match = re.match(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})", stamp.strip())
    h, m, s, ms = (int(g) for g in match.groups())
    return h * 3600 + m * 60 + s + ms / 1000.0


# ---------------------------------------------------------------------------
# SRT generation
# ---------------------------------------------------------------------------
def test_write_srt_timings_are_clip_relative_and_within_bounds(tmp_path):
    transcript = make_transcript()
    path = clipper.write_srt(transcript, 4.0, 16.5, tmp_path / "clip_01.srt")
    blocks = parse_srt(path.read_text(encoding="utf-8"))
    assert blocks, "expected caption cues"
    assert [b["index"] for b in blocks] == list(range(1, len(blocks) + 1))

    previous_end = -1.0
    for block in blocks:
        start_s, end_raw = block["timing"].split("-->")
        start = srt_seconds(start_s)
        end = srt_seconds(end_raw)
        assert 0.0 <= start < end <= 12.5 + 0.01  # clip window is 12.5s long
        assert start >= previous_end - 0.01
        previous_end = end
        assert 1 <= len(block["text_lines"]) <= 2
        for line in block["text_lines"]:
            assert len(line) <= 24
            assert line == line.strip()

    all_text = " ".join(" ".join(b["text_lines"]) for b in blocks)
    assert "secret" in all_text
    assert "Welcome" not in all_text  # before the clip window
    assert "Thanks" not in all_text  # after the clip window


def test_write_srt_empty_when_no_speech_in_window(tmp_path):
    path = clipper.write_srt(make_transcript(), 30.0, 40.0, tmp_path / "empty.srt")
    assert path.read_text(encoding="utf-8").strip() == ""


def test_write_srt_handles_long_segment_by_splitting(tmp_path):
    transcript = {
        "segments": [
            {
                "start": 0.0,
                "end": 12.0,
                "text": " ".join(["word"] * 40),  # 40 words in one segment
            }
        ]
    }
    path = clipper.write_srt(transcript, 0.0, 12.0, tmp_path / "long.srt")
    blocks = parse_srt(path.read_text(encoding="utf-8"))
    assert len(blocks) >= 3
    total_words = 0
    for block in blocks:
        assert 1 <= len(block["text_lines"]) <= 2
        for line in block["text_lines"]:
            assert len(line) <= 24
        total_words += sum(len(line.split()) for line in block["text_lines"])
    assert total_words == 40


# ---------------------------------------------------------------------------
# ASS burn-in files
# ---------------------------------------------------------------------------
def test_caption_ass_from_srt_has_playres_and_styles(tmp_path):
    transcript = make_transcript()
    srt_path = clipper.write_srt(transcript, 0.0, 14.0, tmp_path / "clip_01.srt")
    ass_path = clipper.write_caption_ass_from_srt(
        srt_path, tmp_path / "captions.ass", width=1080, height=1920
    )
    text = ass_path.read_text(encoding="utf-8")
    assert "PlayResX: 1080" in text
    assert "PlayResY: 1920" in text
    assert "Style: Cap,DejaVu Sans,65," in text  # 1920 * 0.034
    dialogue_lines = [line for line in text.splitlines() if line.startswith("Dialogue:")]
    srt_blocks = parse_srt(srt_path.read_text(encoding="utf-8"))
    assert len(dialogue_lines) == len(srt_blocks)
    assert all("{\\fad(80,80)}" in line for line in dialogue_lines)


def test_caption_ass_escapes_override_braces(tmp_path):
    srt = tmp_path / "weird.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\n{evil} text\n\n"
        "2\n00:00:02,000 --> 00:00:04,000\nsecond line\n",
        encoding="utf-8",
    )
    ass = clipper.write_caption_ass_from_srt(srt, tmp_path / "weird.ass", width=1080, height=1920)
    text = ass.read_text(encoding="utf-8")
    assert "{evil}" not in text
    assert "(evil) text" in text
    assert "second line" in text


def test_title_ass_wraps_and_escapes(tmp_path):
    ass = clipper.write_title_ass(
        tmp_path / "title.ass",
        width=1080,
        height=1920,
        duration=20.0,
        headline="why this matters to everyone right now {careful}",
        on_screen_text="the secret",
    )
    assert ass is not None
    text = ass.read_text(encoding="utf-8")
    assert "PlayResX: 1080" in text
    assert "PlayResY: 1920" in text
    assert "Style: Headline," in text
    assert "Style: OnScreen," in text
    assert "{careful}" not in text
    assert "\\N" in text  # wrapped across lines
    assert "THE SECRET" in text
    dialogues = [line for line in text.splitlines() if line.startswith("Dialogue:")]
    assert len(dialogues) == 2
    assert all(",0:00:00.00,0:00:02.80," in line or ",0:00:03.00," in line for line in dialogues)


def test_title_ass_returns_none_when_empty(tmp_path):
    assert (
        clipper.write_title_ass(
            tmp_path / "none.ass", width=1080, height=1920, duration=10.0, headline="", on_screen_text=""
        )
        is None
    )
    assert not (tmp_path / "none.ass").exists()


def test_title_ass_uses_full_duration_for_short_clips(tmp_path):
    ass = clipper.write_title_ass(
        tmp_path / "short.ass", width=1080, height=1920, duration=1.2, headline="Short clip"
    )
    text = ass.read_text(encoding="utf-8")
    assert ",0:00:00.00,0:00:01.20," in text


# ---------------------------------------------------------------------------
# Config sanity used by the clipper
# ---------------------------------------------------------------------------
def test_default_targets_are_vertical_hd():
    settings = Settings()
    assert (settings.target_width, settings.target_height, settings.target_fps) == (1080, 1920, 30)
