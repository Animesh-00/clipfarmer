"""Tests for the hard rights gate and the gated downloader."""
import subprocess

import pytest

from viralclipbot import downloader, rights
from viralclipbot.config import Settings


def make_settings(**overrides):
    base = {"allowed_channel_ids": frozenset({"UC_allowed"})}
    base.update(overrides)
    return Settings(**base)


def make_video(**overrides):
    video = {
        "video_id": "abc123",
        "title": "A normal video",
        "channel_id": "UC_other",
        "license": "youtube",
        "privacy_status": "public",
        "upload_status": "processed",
        "live_broadcast_content": "none",
        "age_restricted": False,
    }
    video.update(overrides)
    return video


# ---------------------------------------------------------------------------
# Allowed paths
# ---------------------------------------------------------------------------
def test_creative_commons_is_allowed():
    decision = rights.check_rights(make_video(license="creativeCommon"), make_settings())
    assert decision.allowed is True
    assert decision.basis == "creative_commons"
    assert "Creative Commons" in decision.reason


def test_creative_commons_blocked_when_disabled():
    settings = make_settings(allow_creative_commons=False)
    decision = rights.check_rights(make_video(license="creativeCommon"), settings)
    assert decision.allowed is False
    assert decision.basis == "no_permission"
    assert decision.reason == rights.SKIP_NO_PERMISSION


def test_allowlisted_channel_is_allowed_with_standard_license():
    decision = rights.check_rights(make_video(channel_id="UC_allowed"), make_settings())
    assert decision.allowed is True
    assert decision.basis == "allowlisted_channel"


def test_user_confirmation_allows_unknown_channel():
    decision = rights.check_rights(
        make_video(channel_id="UC_someone_else"), make_settings(), user_confirmed=True
    )
    assert decision.allowed is True
    assert decision.basis == "user_confirmed"


# ---------------------------------------------------------------------------
# Denied path
# ---------------------------------------------------------------------------
def test_standard_license_unknown_channel_is_skipped():
    decision = rights.check_rights(make_video(), make_settings())
    assert decision.allowed is False
    assert decision.basis == "no_permission"
    assert decision.reason == "Skipped: no download permission"


def test_empty_allowlist_and_no_confirmation_denies():
    decision = rights.check_rights(make_video(), Settings())
    assert decision.allowed is False
    assert decision.reason == rights.SKIP_NO_PERMISSION


# ---------------------------------------------------------------------------
# Hard blocks that nothing can override
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "overrides, fragment",
    [
        ({"privacy_status": "private"}, "private"),
        ({"privacy_status": "membersOnly"}, "private or members-only"),
        ({"privacy_status": "subscriberOnly"}, "private or members-only"),
        ({"age_restricted": True}, "age-restricted"),
        ({"content_rating": {"ytRating": "ytAgeRestricted"}}, "age-restricted"),
        ({"live_broadcast_content": "live"}, "live"),
        ({"live_broadcast_content": "upcoming"}, "live or upcoming"),
        ({"upload_status": "failed"}, "not available"),
        ({"upload_status": "rejected"}, "not available"),
        ({"available": False}, "unavailable"),
        ({"title": "Private video"}, "unavailable"),
        ({"title": "Deleted video"}, "unavailable"),
    ],
)
def test_hard_blocks_override_license_allowlist_and_confirmation(overrides, fragment):
    settings = make_settings(allowed_channel_ids=frozenset({"UC_other"}))
    video = make_video(
        license="creativeCommon",
        channel_id="UC_other",
        **overrides,
    )
    decision = rights.check_rights(video, settings, user_confirmed=True)
    assert decision.allowed is False
    assert decision.basis == "blocked_unavailable"
    assert fragment in decision.reason
    assert decision.reason.startswith("Skipped:")


def test_camel_case_api_fields_are_understood():
    video = {
        "video_id": "x",
        "channelId": "UC_blocked",
        "privacyStatus": "membersOnly",
        "uploadStatus": "processed",
        "liveBroadcastContent": "none",
        "contentRating": {"ytRating": "ytAgeRestricted"},
        "license": "creativeCommon",
    }
    decision = rights.check_rights(video, make_settings(), user_confirmed=True)
    assert decision.allowed is False
    assert decision.basis == "blocked_unavailable"


# ---------------------------------------------------------------------------
# assert_download_allowed
# ---------------------------------------------------------------------------
def test_assert_download_allowed_raises_for_blocked_video():
    with pytest.raises(rights.RightsError) as excinfo:
        rights.assert_download_allowed(make_video(), make_settings())
    assert excinfo.value.decision.reason == "Skipped: no download permission"


def test_assert_download_allowed_returns_decision_for_allowed_video():
    decision = rights.assert_download_allowed(
        make_video(license="creativeCommon"), make_settings()
    )
    assert decision.allowed is True
    assert decision.basis == "creative_commons"


# ---------------------------------------------------------------------------
# Downloader honours the gate before touching yt-dlp
# ---------------------------------------------------------------------------
def test_downloader_skips_blocked_video_without_invoking_ytdlp(tmp_path, monkeypatch):
    settings = make_settings(download_dir=tmp_path)
    calls = []

    monkeypatch.setattr(downloader.utils, "which", lambda binary: f"/usr/bin/{binary}")

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(downloader.utils, "run_command", fake_run)

    with pytest.raises(rights.RightsError) as excinfo:
        downloader.download_video(make_video(video_id="blocked1"), settings)
    assert excinfo.value.decision.reason == "Skipped: no download permission"
    assert calls == []
    assert not (downloader.video_download_dir("blocked1", settings)).exists()


def test_downloader_downloads_allowed_video(tmp_path, monkeypatch):
    settings = make_settings(download_dir=tmp_path)
    calls = []

    monkeypatch.setattr(downloader.utils, "which", lambda binary: f"/usr/bin/{binary}")

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        work_dir = downloader.video_download_dir("allowed1", settings)
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "source.mp4").write_bytes(b"fake video bytes")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(downloader.utils, "run_command", fake_run)

    video = make_video(video_id="allowed1", license="creativeCommon")
    path = downloader.download_video(video, settings)
    assert path.exists()
    assert path.name == "source.mp4"
    assert len(calls) == 1
    cmd = calls[0]
    assert cmd[0].endswith("yt-dlp")
    assert "https://www.youtube.com/watch?v=allowed1" in cmd
    # Never bypass auth: no cookies / login flags are passed.
    assert "--cookies" not in cmd
    assert "--cookies-from-browser" not in cmd

    # A second call reuses the existing download instead of downloading again.
    path2 = downloader.download_video(video, settings)
    assert path2 == path
    assert len(calls) == 1


def test_downloader_requires_permission_for_unknown_channel(tmp_path, monkeypatch):
    settings = make_settings(download_dir=tmp_path)
    calls = []
    monkeypatch.setattr(downloader.utils, "which", lambda binary: f"/usr/bin/{binary}")
    monkeypatch.setattr(
        downloader.utils,
        "run_command",
        lambda cmd, **kwargs: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    with pytest.raises(rights.RightsError):
        downloader.download_video(make_video(channel_id="UC_stranger"), settings)
    assert calls == []
