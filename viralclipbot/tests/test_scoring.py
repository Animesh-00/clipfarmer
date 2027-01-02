"""Tests for clip-moment scoring, LLM JSON validation, and heuristic fallback."""
import json

import pytest

from viralclipbot import scorer
from viralclipbot.config import Settings


def make_settings(**overrides):
    base = {
        "clip_min_sec": 15.0,
        "clip_max_sec": 55.0,
        "max_clips_per_video": 2,
        "ollama_model": "llama3.1:8b",
        "ollama_url": "http://localhost:11434",
    }
    base.update(overrides)
    return Settings(**base)


def make_transcript():
    lines = [
        (0.0, 3.5, "Welcome back to the channel."),
        (3.5, 8.0, "Here is the secret nobody tells you about saving money."),
        (8.0, 12.5, "Most people make this huge mistake with their first paycheck."),
        (12.5, 17.0, "The truth is actually simple and it changed my life."),
        (17.0, 22.0, "Step one is to track every single expense for thirty days."),
        (22.0, 27.0, "You will be shocked by how much money disappears on small things."),
        (27.0, 32.0, "Step two is to automate your savings on payday."),
        (32.0, 38.0, "Why does this work? Because you never see the money you save."),
        (38.0, 44.0, "Do this for three months and you will have a real emergency fund."),
        (44.0, 50.0, "Here is the part that nobody expects: it is completely free to start."),
        (50.0, 56.0, "Thanks for watching and subscribe for more money tips."),
    ]
    return {
        "video_id": "vid123",
        "duration": 56.0,
        "source": "test",
        "segments": [{"start": s, "end": e, "text": t} for s, e, t in lines],
    }


# ---------------------------------------------------------------------------
# parse_llm_json
# ---------------------------------------------------------------------------
def test_parse_llm_json_plain_array():
    payload = [{"start": 3.5, "end": 20.0, "score": 0.9}]
    assert scorer.parse_llm_json(json.dumps(payload)) == payload


def test_parse_llm_json_markdown_fence():
    text = "```json\n" + json.dumps([{"start": 1, "end": 20, "score": 0.5}]) + "\n```"
    parsed = scorer.parse_llm_json(text)
    assert len(parsed) == 1


def test_parse_llm_json_with_surrounding_prose():
    text = 'Sure! Here are the clips:\n[{"start": 1, "end": 20, "score": 0.5}]\nHope that helps.'
    parsed = scorer.parse_llm_json(text)
    assert parsed[0]["start"] == 1


def test_parse_llm_json_object_with_clips_key():
    text = json.dumps({"clips": [{"start": 2, "end": 30, "score": 0.7}], "note": "x"})
    parsed = scorer.parse_llm_json(text)
    assert parsed == [{"start": 2, "end": 30, "score": 0.7}]


def test_parse_llm_json_single_clip_object():
    text = json.dumps({"start": 2, "end": 30, "score": 0.7, "hook": "hi"})
    parsed = scorer.parse_llm_json(text)
    assert len(parsed) == 1
    assert parsed[0]["end"] == 30


@pytest.mark.parametrize("bad", ["", "not json at all", "{\"foo\": 1}", "[1, 2, 3]"])
def test_parse_llm_json_rejects_garbage(bad):
    if bad == "[1, 2, 3]":
        # A list of non-dicts yields no usable clips rather than crashing.
        assert scorer.parse_llm_json(bad) == []
        return
    with pytest.raises(ValueError):
        scorer.parse_llm_json(bad)


# ---------------------------------------------------------------------------
# normalize_clip validation
# ---------------------------------------------------------------------------
def test_normalize_clip_valid():
    raw = {
        "start": 3.5,
        "end": 20.0,
        "score": 0.87,
        "hook": "  The secret   nobody tells you ",
        "reason": "strong hook",
        "caption": "the secret nobody tells you",
        "on_screen_text": "THE SECRET",
    }
    clip = scorer.normalize_clip(raw, min_sec=15, max_sec=55, duration=60.0)
    assert clip is not None
    assert clip["start"] == 3.5
    assert clip["end"] == 20.0
    assert clip["score"] == 0.87
    assert clip["hook"] == "The secret nobody tells you"
    assert clip["reason"] == "strong hook"
    assert clip["caption"] == "the secret nobody tells you"
    assert clip["on_screen_text"] == "THE SECRET"
    assert clip["scorer"] == "ollama"


@pytest.mark.parametrize(
    "raw",
    [
        {"start": 30.0, "end": 20.0, "score": 0.5},  # start after end
        {"start": 10.0, "end": 10.0, "score": 0.5},  # zero length
        {"start": 0.0, "end": 10.0, "score": 0.5},  # too short (< 15s)
        {"start": 0.0, "end": 70.0, "score": 0.5},  # too long (> 55s)
        {"start": -5.0, "end": 15.0, "score": 0.5},  # negative start
        {"start": 50.0, "end": 70.0, "score": 0.5},  # past source duration
        {"start": "abc", "end": 20.0, "score": 0.5},  # non-numeric
        {"start": 3.5, "score": 0.5},  # missing end
        {},
    ],
)
def test_normalize_clip_rejects_invalid(raw):
    assert scorer.normalize_clip(raw, min_sec=15, max_sec=55, duration=60.0) is None


def test_normalize_clip_rejects_too_long_without_duration():
    raw = {"start": 0.0, "end": 80.0, "score": 0.9}
    assert scorer.normalize_clip(raw, min_sec=15, max_sec=55) is None


def test_normalize_clip_clamps_small_duration_overshoot_and_score():
    raw = {"start": 10.0, "end": 60.4, "score": 1.7}
    clip = scorer.normalize_clip(raw, min_sec=15, max_sec=55, duration=60.0)
    assert clip is not None
    assert clip["end"] == 60.0
    assert clip["score"] == 1.0

    raw_low = {"start": 10.0, "end": 30.0, "score": -3}
    clip_low = scorer.normalize_clip(raw_low, min_sec=15, max_sec=55, duration=60.0)
    assert clip_low["score"] == 0.0


def test_normalize_clip_defaults_missing_text_fields():
    clip = scorer.normalize_clip(
        {"start": 10.0, "end": 30.0, "score": 0.4}, min_sec=15, max_sec=55, duration=60.0
    )
    assert clip["hook"] == "Watch this"
    assert clip["caption"] == "Watch this"
    assert clip["reason"] == ""
    assert clip["on_screen_text"] == ""


def test_normalize_clip_accepts_numeric_strings():
    raw = {"start": "3.5", "end": "20", "score": "0.6"}
    clip = scorer.normalize_clip(raw, min_sec=15, max_sec=55, duration=60.0)
    assert clip is not None
    assert clip["start"] == 3.5
    assert clip["end"] == 20.0
    assert clip["score"] == 0.6


# ---------------------------------------------------------------------------
# Overlap selection
# ---------------------------------------------------------------------------
def test_select_clips_skips_overlaps_and_prefers_higher_score():
    clips = [
        {"start": 0.0, "end": 20.0, "score": 0.5},
        {"start": 5.0, "end": 25.0, "score": 0.9},
        {"start": 30.0, "end": 45.0, "score": 0.7},
    ]
    selected = scorer.select_clips(clips, 3)
    assert [(c["start"], c["end"]) for c in selected] == [(5.0, 25.0), (30.0, 45.0)]


def test_select_clips_respects_max_clips():
    clips = [
        {"start": 0.0, "end": 20.0, "score": 0.5},
        {"start": 25.0, "end": 45.0, "score": 0.9},
        {"start": 60.0, "end": 80.0, "score": 0.7},
    ]
    selected = scorer.select_clips(clips, 2)
    assert len(selected) == 2
    assert [c["start"] for c in selected] == [25.0, 60.0]


def test_select_clips_allows_overlaps_when_requested():
    clips = [
        {"start": 0.0, "end": 20.0, "score": 0.5},
        {"start": 5.0, "end": 25.0, "score": 0.9},
    ]
    selected = scorer.select_clips(clips, 2, allow_overlaps=True)
    assert len(selected) == 2


def test_touching_clips_do_not_count_as_overlap():
    clips = [
        {"start": 0.0, "end": 20.0, "score": 0.9},
        {"start": 20.0, "end": 40.0, "score": 0.8},
    ]
    selected = scorer.select_clips(clips, 2)
    assert len(selected) == 2


# ---------------------------------------------------------------------------
# Heuristic fallback
# ---------------------------------------------------------------------------
def test_heuristic_moments_returns_valid_non_overlapping_clips():
    settings = make_settings()
    clips = scorer.heuristic_moments(make_transcript(), settings, 2)
    assert 1 <= len(clips) <= 2
    previous_end = -1.0
    for clip in clips:
        assert clip["scorer"] == "heuristic"
        assert clip["start"] < clip["end"]
        length = clip["end"] - clip["start"]
        assert settings.clip_min_sec - 0.05 <= length <= settings.clip_max_sec + 0.05
        assert 0.0 <= clip["start"] < 56.0
        assert clip["end"] <= 56.0 + 0.5
        assert clip["start"] >= previous_end - 0.05
        assert clip["hook"]
        assert clip["caption"]
        assert 0.0 <= clip["score"] <= 1.0
        previous_end = clip["end"]


def test_heuristic_moments_empty_transcript_returns_empty():
    assert scorer.heuristic_moments({"segments": []}, make_settings(), 2) == []
    assert scorer.heuristic_moments({}, make_settings(), 2) == []


# ---------------------------------------------------------------------------
# score_moments with Ollama
# ---------------------------------------------------------------------------
def test_score_moments_uses_validated_ollama_clips(monkeypatch):
    captured = {}

    def fake_call(prompt, settings, system=None):
        captured["prompt"] = prompt
        captured["system"] = system
        captured["model"] = settings.ollama_model
        return json.dumps(
            [
                {"start": 3.5, "end": 20.0, "score": 0.91, "hook": "The money secret",
                 "reason": "strong opening", "caption": "the secret nobody tells you",
                 "on_screen_text": "THE SECRET"},
                {"start": 5.0, "end": 12.0, "score": 0.99, "hook": "Too short",
                 "reason": "invalid length", "caption": "x", "on_screen_text": ""},
                {"start": 40.0, "end": 30.0, "score": 0.5, "hook": "Reversed"},
            ]
        )

    monkeypatch.setattr(scorer, "call_ollama", fake_call)
    clips = scorer.score_moments(make_transcript(), make_settings(), 1)
    assert len(clips) == 1
    clip = clips[0]
    assert clip["scorer"] == "ollama"
    assert clip["start"] == 3.5 and clip["end"] == 20.0
    assert clip["score"] == 0.91
    assert clip["hook"] == "The money secret"
    # Prompt was built from the transcript and configured bounds.
    assert "[3.5-8.0] Here is the secret" in captured["prompt"]
    assert "between 15 and 55 seconds" in captured["prompt"]
    assert captured["system"]
    assert captured["model"] == "llama3.1:8b"


def test_score_moments_falls_back_to_heuristic_when_ollama_fails(monkeypatch):
    def boom(prompt, settings, system=None):
        raise scorer.OllamaError("connection refused")

    monkeypatch.setattr(scorer, "call_ollama", boom)
    clips = scorer.score_moments(make_transcript(), make_settings(), 2)
    assert len(clips) >= 1
    assert all(clip["scorer"] == "heuristic" for clip in clips)


def test_score_moments_falls_back_when_ollama_returns_bad_json(monkeypatch):
    monkeypatch.setattr(scorer, "call_ollama", lambda prompt, settings, system=None: "oops not json")
    clips = scorer.score_moments(make_transcript(), make_settings(), 2)
    assert len(clips) >= 1
    assert all(clip["scorer"] == "heuristic" for clip in clips)


def test_score_moments_falls_back_when_all_llm_clips_invalid(monkeypatch):
    bad = json.dumps([{"start": 0, "end": 2, "score": 0.9}])
    monkeypatch.setattr(scorer, "call_ollama", lambda prompt, settings, system=None: bad)
    clips = scorer.score_moments(make_transcript(), make_settings(), 1)
    assert len(clips) == 1
    assert clips[0]["scorer"] == "heuristic"


def test_score_moments_no_llm_skips_ollama(monkeypatch):
    def should_not_be_called(*args, **kwargs):
        raise AssertionError("call_ollama must not be called when use_llm=False")

    monkeypatch.setattr(scorer, "call_ollama", should_not_be_called)
    clips = scorer.score_moments(make_transcript(), make_settings(), 1, use_llm=False)
    assert len(clips) == 1
    assert clips[0]["scorer"] == "heuristic"


def test_score_moments_llm_returns_empty_list_falls_back(monkeypatch):
    monkeypatch.setattr(scorer, "call_ollama", lambda prompt, settings, system=None: "[]")
    clips = scorer.score_moments(make_transcript(), make_settings(), 1)
    assert len(clips) == 1
    assert clips[0]["scorer"] == "heuristic"
