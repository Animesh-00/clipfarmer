"""Tests for configuration parsing and helper utilities."""
import os
from datetime import timedelta

import pytest

from viralclipbot import utils
from viralclipbot.config import ConfigError, Settings, parse_channel_ids


def test_defaults_from_empty_env():
    settings = Settings.from_env({})
    assert settings.youtube_api_key == ""
    assert settings.ollama_url == "http://localhost:11434"
    assert settings.ollama_model == "llama3.1:8b"
    assert settings.whisper_model == "small"
    assert settings.clip_min_sec == 15.0
    assert settings.clip_max_sec == 60.0
    assert settings.max_clips_per_video == 3
    assert (settings.target_width, settings.target_height, settings.target_fps) == (1080, 1920, 30)
    assert settings.allowed_channel_ids == frozenset()
    assert settings.allow_creative_commons is True
    assert settings.search_license == ""
    assert settings.search_duration == ""
    assert settings.include_shorts is False
    assert settings.use_transcript_api is True


def test_search_license_normalization():
    assert Settings.from_env({"SEARCH_LICENSE": "cc"}).search_license == "creativeCommon"
    assert Settings.from_env({"SEARCH_LICENSE": "creativeCommon"}).search_license == "creativeCommon"
    assert Settings.from_env({"SEARCH_LICENSE": "any"}).search_license == "any"
    assert Settings.from_env({"SEARCH_LICENSE": "youtube"}).search_license == "youtube"
    assert Settings.from_env({"SEARCH_LICENSE": ""}).search_license == ""
    with pytest.raises(ConfigError):
        Settings.from_env({"SEARCH_LICENSE": "bogus"})


def test_search_duration_normalization():
    assert Settings.from_env({"SEARCH_DURATION": ""}).search_duration == ""
    assert Settings.from_env({"SEARCH_DURATION": "auto"}).search_duration == ""
    assert Settings.from_env({"SEARCH_DURATION": "any"}).search_duration == "any"
    assert Settings.from_env({"SEARCH_DURATION": "short"}).search_duration == "short"
    assert Settings.from_env({"SEARCH_DURATION": "medium"}).search_duration == "medium"
    assert Settings.from_env({"SEARCH_DURATION": "long"}).search_duration == "long"
    assert Settings.from_env({"SEARCH_DURATION": "long-form"}).search_duration == "long"
    with pytest.raises(ConfigError):
        Settings.from_env({"SEARCH_DURATION": "bogus"})


def test_env_override_parsing():
    env = {
        "YOUTUBE_API_KEY": " key123 ",
        "OLLAMA_URL": "http://127.0.0.1:11434/",
        "OLLAMA_MODEL": "qwen2.5:7b",
        "WHISPER_MODEL": "base",
        "CLIP_MIN_SEC": "12.5",
        "CLIP_MAX_SEC": "45",
        "MAX_CLIPS_PER_VIDEO": "5",
        "TARGET_WIDTH": "720",
        "TARGET_HEIGHT": "1280",
        "TARGET_FPS": "25",
        "ALLOWED_CHANNEL_IDS": "UC_a, UC_b ,,UC_c",
        "ALLOW_CREATIVE_COMMONS": "false",
        "SEARCH_LICENSE": "any",
        "SEARCH_DURATION": "long",
        "INCLUDE_SHORTS": "yes",
        "USE_TRANSCRIPT_API": "0",
        "OLLAMA_TIMEOUT_SEC": "90",
    }
    settings = Settings.from_env(env)
    assert settings.youtube_api_key == "key123"
    assert settings.ollama_url == "http://127.0.0.1:11434"
    assert settings.ollama_model == "qwen2.5:7b"
    assert settings.whisper_model == "base"
    assert settings.clip_min_sec == 12.5
    assert settings.clip_max_sec == 45.0
    assert settings.max_clips_per_video == 5
    assert (settings.target_width, settings.target_height, settings.target_fps) == (720, 1280, 25)
    assert settings.allowed_channel_ids == frozenset({"UC_a", "UC_b", "UC_c"})
    assert settings.allow_creative_commons is False
    assert settings.search_license == "any"
    assert settings.search_duration == "long"
    assert settings.include_shorts is True
    assert settings.use_transcript_api is False
    assert settings.ollama_timeout_sec == 90


@pytest.mark.parametrize(
    "env",
    [
        {"CLIP_MIN_SEC": "60", "CLIP_MAX_SEC": "30"},
        {"CLIP_MIN_SEC": "abc"},
        {"TARGET_WIDTH": "1920", "TARGET_HEIGHT": "1080"},
        {"TARGET_WIDTH": "1081", "TARGET_HEIGHT": "1920"},
        {"MAX_CLIPS_PER_VIDEO": "0"},
        {"MAX_SOURCE_DURATION_SEC": "30", "CLIP_MAX_SEC": "60"},
        {"SEARCH_DURATION": "bogus"},
    ],
)
def test_invalid_config_raises(env):
    with pytest.raises(ConfigError):
        Settings.from_env(env)


def test_parse_channel_ids():
    assert parse_channel_ids(None) == frozenset()
    assert parse_channel_ids("") == frozenset()
    assert parse_channel_ids("a,b") == frozenset({"a", "b"})
    assert parse_channel_ids(["a,b", " c "]) == frozenset({"a", "b", "c"})


def test_dotenv_reader(tmp_path, monkeypatch):
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "# comment\nYOUTUBE_API_KEY=secret-value\nOLLAMA_MODEL='llama3.2:3b'\n"
        'CLIP_MIN_SEC="20"\nexport ALLOW_CREATIVE_COMMONS=false\nNOT_A_PAIR\n',
        encoding="utf-8",
    )
    # Isolate from the real process environment: Settings.from_env() merges
    # .env with os.environ, and CI (or a developer's shell) may set
    # YOUTUBE_API_KEY and other variables that would override the file.
    monkeypatch.setattr(os, "environ", {})
    settings = Settings.from_env(env_file=str(dotenv))
    # Compare without echoing the values so a regression can never print a
    # real API key into the test log.
    assert (settings.youtube_api_key == "secret-value") is True
    assert (settings.ollama_model == "llama3.2:3b") is True
    assert settings.clip_min_sec == 20.0
    assert settings.allow_creative_commons is False


def test_process_env_overrides_dotenv(tmp_path, monkeypatch):
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "YOUTUBE_API_KEY=file-value\nOLLAMA_MODEL='qwen2.5:7b'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(os, "environ", {"YOUTUBE_API_KEY": "env-value"})
    settings = Settings.from_env(env_file=str(dotenv))
    assert (settings.youtube_api_key == "env-value") is True
    # Values only present in .env still apply.
    assert settings.ollama_model == "qwen2.5:7b"


def test_parse_duration_offset():
    assert utils.parse_duration_offset("30d") == timedelta(days=30)
    assert utils.parse_duration_offset("12h") == timedelta(hours=12)
    assert utils.parse_duration_offset("45m") == timedelta(minutes=45)
    assert utils.parse_duration_offset("10s") == timedelta(seconds=10)
    assert utils.parse_duration_offset("2w") == timedelta(weeks=2)
    assert utils.parse_duration_offset("90") == timedelta(seconds=90)
    with pytest.raises(ValueError):
        utils.parse_duration_offset("yesterday")


def test_parse_iso8601_duration_and_datetime():
    assert utils.parse_iso8601_duration("PT1H2M3S") == 3723.0
    assert utils.parse_iso8601_duration("PT45S") == 45.0
    assert utils.parse_iso8601_duration("PT5M") == 300.0
    assert utils.parse_iso8601_duration("P1DT1H") == 90000.0
    with pytest.raises(ValueError):
        utils.parse_iso8601_duration("5 minutes")
    dt = utils.parse_iso8601_datetime("2027-01-01T00:00:00Z")
    assert dt.tzinfo is not None
    assert dt.year == 2027 and dt.hour == 0


def test_srt_timestamp_and_wrap_text():
    assert utils.srt_timestamp(0) == "00:00:00,000"
    assert utils.srt_timestamp(3723.456) == "01:02:03,456"
    assert utils.wrap_text("one two three four", 9) == ["one two", "three", "four"]
    assert utils.wrap_text("", 10) == []
