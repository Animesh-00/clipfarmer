"""Tests for the free-licensed fallback sources (no network)."""
import io
import json
import urllib.request

from typer.testing import CliRunner

from viralclipbot import cli, discovery, freevideo, rights
from viralclipbot.config import Settings

runner = CliRunner()


# ---------------------------------------------------------------------------
# License + duration helpers
# ---------------------------------------------------------------------------
def test_classify_license_allows_only_reuse_and_modification():
    assert freevideo.classify_license("http://creativecommons.org/licenses/publicdomain/") == "publicdomain"
    assert freevideo.classify_license("https://creativecommons.org/publicdomain/zero/1.0/") == "cc0"
    assert freevideo.classify_license("https://creativecommons.org/licenses/by/4.0/") == "cc-by"
    assert freevideo.classify_license("CC BY 3.0") == "cc-by"
    assert freevideo.classify_license("https://creativecommons.org/licenses/by-sa/4.0/") == "cc-by-sa"
    assert freevideo.classify_license("CC BY-SA 4.0") == "cc-by-sa"
    # NonCommercial / NoDerivatives / unknown are rejected.
    assert freevideo.classify_license("https://creativecommons.org/licenses/by-nc/4.0/") is None
    assert freevideo.classify_license("https://creativecommons.org/licenses/by-nd/4.0/") is None
    assert freevideo.classify_license("CC BY-NC-SA 3.0") is None
    assert freevideo.classify_license("All rights reserved") is None
    assert freevideo.classify_license("") is None


def test_parse_duration_accepts_seconds_and_colon_formats():
    assert freevideo.parse_duration("554.99") == 554.99
    assert freevideo.parse_duration("10:21") == 621.0
    assert freevideo.parse_duration("1:02:03") == 3723.0
    assert freevideo.parse_duration(300) == 300.0
    assert freevideo.parse_duration(None) == 0.0
    assert freevideo.parse_duration("garbage") == 0.0


def test_select_archive_file_picks_smallest_mp4_in_range():
    files = [
        {"name": "a_edit.mp4", "format": "HiRes MPEG4", "size": "172035430", "length": "555.18"},
        {"name": "a.mp4", "format": "MPEG4", "size": "57591076", "length": "554.95"},
        {"name": "a.ogv", "format": "Ogg Video", "size": "39412437", "length": "555.38"},
        {"name": "a.txt", "format": "Text", "size": "100", "length": ""},
        {"name": "long.mp4", "format": "MPEG4", "size": "50000000", "length": "3600"},
        {"name": "huge.mp4", "format": "MPEG4", "size": "999999999", "length": "300"},
    ]
    chosen = freevideo.select_archive_file(files, min_duration=60, max_duration=1200)
    assert chosen is not None
    assert chosen["name"] == "a.mp4"  # mp4 preferred over ogv; smallest valid mp4
    assert chosen["duration"] == 554.95


def test_archive_candidate_builds_download_url_and_rejects_bad_license():
    meta = {
        "metadata": {"title": "Duck and Cover", "licenseurl": "http://creativecommons.org/licenses/publicdomain/",
                     "mediatype": "movies", "creator": "US Federal Civil Defense"},
        "files": [
            {"name": "Duck.mp4", "format": "MPEG4", "size": "57591076", "length": "554.95"},
        ],
    }
    cand = freevideo.archive_candidate({"identifier": "DuckandC1951", "downloads": 1234}, meta,
                                       min_duration=60, max_duration=1200)
    assert cand is not None
    assert cand.video_id == "DuckandC1951"
    assert cand.source == "archive.org"
    assert cand.license_family == "publicdomain"
    assert cand.download_url == "https://archive.org/download/DuckandC1951/Duck.mp4"
    assert cand.duration_sec == 554.95
    d = cand.to_dict()
    assert d["source"] == "archive.org" and d["available"] is True

    bad_meta = dict(meta)
    bad_meta["metadata"] = dict(meta["metadata"], licenseurl="https://creativecommons.org/licenses/by-nc/4.0/")
    assert freevideo.archive_candidate({"identifier": "X"}, bad_meta, min_duration=60, max_duration=1200) is None


def test_commons_candidate_filters_by_license_duration_and_size():
    page = {
        "title": "File:Example clip.webm",
        "imageinfo": [
            {
                "mime": "video/webm",
                "size": 33982357,
                "duration": 161.0,
                "url": "https://upload.wikimedia.org/wikipedia/commons/x/example.webm",
                "descriptionurl": "https://commons.wikimedia.org/wiki/File:Example_clip.webm",
                "extmetadata": {
                    "LicenseShortName": {"value": "CC BY-SA 4.0"},
                    "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/4.0"},
                    "Artist": {"value": "<a href='x'>Someone</a>"},
                },
            }
        ],
    }
    cand = freevideo.commons_candidate(page, min_duration=60, max_duration=1200)
    assert cand is not None
    assert cand.source == "commons.wikimedia.org"
    assert cand.license_family == "cc-by-sa"
    assert cand.title == "Example clip"
    assert cand.channel_title == "Someone"
    assert cand.download_url.startswith("https://upload.wikimedia.org/")

    assert freevideo.commons_candidate(page, min_duration=600, max_duration=1200) is None
    bad = json.loads(json.dumps(page))
    bad["imageinfo"][0]["extmetadata"]["LicenseShortName"]["value"] = "CC BY-NC 4.0"
    bad["imageinfo"][0]["extmetadata"]["LicenseUrl"]["value"] = "https://creativecommons.org/licenses/by-nc/4.0/"
    assert freevideo.commons_candidate(bad, min_duration=60, max_duration=1200) is None


def test_query_variants_broadens_when_exact_query_is_empty():
    variants = freevideo.query_variants("how to save money")
    assert variants[0] == "how to save money"
    assert "save money" in variants
    assert "money" in variants
    variants2 = freevideo.query_variants("startup founder stories")
    assert variants2[0] == "startup founder stories"
    assert "startup founder" in variants2
    assert "founder stories" in variants2
    assert "startup" in variants2
    assert freevideo.query_variants("   ") == []


# ---------------------------------------------------------------------------
# Rights gate for free sources
# ---------------------------------------------------------------------------
def test_rights_gate_allows_free_license_only_when_cc_switch_enabled():
    video = {
        "video_id": "DuckandC1951",
        "title": "Duck and Cover",
        "source": "archive.org",
        "license_family": "publicdomain",
        "privacy_status": "public",
    }
    allowed = rights.check_rights(video, Settings(allow_creative_commons=True))
    assert allowed.allowed and allowed.basis == "free_license"

    denied = rights.check_rights(video, Settings(allow_creative_commons=False))
    assert not denied.allowed

    for family in ("cc-by", "cc-by-sa", "cc0"):
        ok = rights.check_rights(dict(video, license_family=family), Settings(allow_creative_commons=True))
        assert ok.allowed, family
    for family in ("cc-by-nc", "cc-by-nd", "", "unknown"):
        no = rights.check_rights(dict(video, license_family=family), Settings(allow_creative_commons=True))
        assert not no.allowed, family


# ---------------------------------------------------------------------------
# Direct download
# ---------------------------------------------------------------------------
class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_download_free_video_streams_to_downloads_dir(tmp_path, monkeypatch):
    settings = Settings(download_dir=tmp_path / "downloads", output_dir=tmp_path / "output")
    payload = b"x" * 2048
    seen = {}

    def fake_urlopen(req, timeout=60):
        seen["url"] = req.full_url
        return _FakeResponse(payload)

    monkeypatch.setattr(freevideo.urllib.request, "urlopen", fake_urlopen)
    cand = {"video_id": "DuckandC1951", "download_url": "https://archive.org/download/DuckandC1951/Duck.mp4"}
    path = freevideo.download_free_video(cand, settings)
    assert path.exists()
    assert path.name == "source.mp4"
    assert path.read_bytes() == payload
    assert seen["url"].endswith("Duck.mp4")

    # Second call reuses the existing file without downloading again.
    def boom(req, timeout=60):
        raise AssertionError("should reuse the existing download")

    monkeypatch.setattr(freevideo.urllib.request, "urlopen", boom)
    again = freevideo.download_free_video(cand, settings)
    assert again == path


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------
def make_candidate(vid):
    return discovery.Candidate(video_id=vid, title=f"Video {vid}", duration_sec=300.0, license="creativeCommon")


def make_free(vid):
    return freevideo.FreeCandidate(
        video_id=vid,
        title=f"Free {vid}",
        source="archive.org",
        download_url=f"https://archive.org/download/{vid}/{vid}.mp4",
        license_family="publicdomain",
        duration_sec=300.0,
    )


def invoke_run(tmp_path, monkeypatch, args):
    monkeypatch.chdir(tmp_path)
    return runner.invoke(
        cli.app, ["run", "--query", "money", *args], env={"YOUTUBE_API_KEY": "test-key"}
    )


def test_run_falls_back_to_free_sources_after_youtube_bot_check(tmp_path, monkeypatch):
    processed = []

    def fake_discover(query, client, settings, **kwargs):
        return [make_candidate("yt1")], []

    def fake_free_search(query, **kwargs):
        return [make_free("ia_one")], []

    def fake_process(video, settings, **kwargs):
        processed.append(video["video_id"])
        if video.get("source") in freevideo.FREE_SOURCES:
            return {"video_id": video["video_id"], "status": "clipped", "clips": [{"video": "clip_01.mp4"}]}
        return {"video_id": video["video_id"], "status": "failed", "reason": "bot check", "clips": [], "bot_check": True}

    monkeypatch.setattr(cli.discovery, "discover_videos", fake_discover)
    monkeypatch.setattr(cli.freevideo, "search_free_videos", fake_free_search)
    monkeypatch.setattr(cli, "_process_video", fake_process)

    result = invoke_run(
        tmp_path,
        monkeypatch,
        ["--max-videos", "1", "--candidates-output", str(tmp_path / "candidates_money.json")],
    )

    assert result.exit_code == 0, result.output
    assert processed == ["yt1", "ia_one"]
    assert (tmp_path / "candidates_money_free.json").exists()


def test_run_source_free_skips_youtube_entirely(tmp_path, monkeypatch):
    processed = []

    def boom_discover(*args, **kwargs):
        raise AssertionError("YouTube discovery must not run with --source free")

    def fake_free_search(query, **kwargs):
        return [make_free("ia_one")], []

    def fake_process(video, settings, **kwargs):
        processed.append(video["video_id"])
        return {"video_id": video["video_id"], "status": "clipped", "clips": [{"video": "clip_01.mp4"}]}

    monkeypatch.setattr(cli.discovery, "discover_videos", boom_discover)
    monkeypatch.setattr(cli.freevideo, "search_free_videos", fake_free_search)
    monkeypatch.setattr(cli, "_process_video", fake_process)

    result = invoke_run(
        tmp_path,
        monkeypatch,
        ["--source", "free", "--candidates-output", str(tmp_path / "candidates_money.json")],
    )

    assert result.exit_code == 0, result.output
    assert processed == ["ia_one"]


def test_process_video_uses_freevideo_download_for_free_sources(tmp_path, monkeypatch):
    settings = Settings(download_dir=tmp_path / "downloads", output_dir=tmp_path / "output")

    def fake_check(video, settings, user_confirmed=False):
        return rights.RightsDecision(allowed=True, reason="Allowed: publicdomain", basis="free_license")

    def boom_ytdlp(*args, **kwargs):
        raise AssertionError("downloader.download_video must not run for free sources")

    def fail_free(video, settings, **kwargs):
        raise freevideo.FreeVideoError("archive unavailable")

    monkeypatch.setattr(cli.rights, "check_rights", fake_check)
    monkeypatch.setattr(cli.downloader, "download_video", boom_ytdlp)
    monkeypatch.setattr(cli.freevideo, "download_free_video", fail_free)

    video = make_free("ia_one").to_dict()
    result = cli._process_video(
        video,
        settings,
        clips_per_video=1,
        platform="shorts",
        user_confirmed=False,
        allow_overlaps=False,
        use_llm=False,
    )
    assert result["status"] == "failed"
    assert "archive unavailable" in result["reason"]
