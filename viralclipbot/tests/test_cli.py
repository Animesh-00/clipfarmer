"""Tests for the `run` command's keep-trying loop (no network, no downloads)."""
from typer.testing import CliRunner

from viralclipbot import cli, discovery, downloader, rights

runner = CliRunner()


def make_candidate(vid):
    return discovery.Candidate(
        video_id=vid,
        title=f"Video {vid}",
        duration_sec=300.0,
        license="creativeCommon",
    )


def clipped(vid):
    return {"video_id": vid, "status": "clipped", "clips": [{"video": "clip_01.mp4"}]}


def failed(vid):
    return {"video_id": vid, "status": "failed", "reason": "download failed", "clips": []}


def invoke_run(tmp_path, monkeypatch, args, env_extra=None):
    monkeypatch.chdir(tmp_path)
    env = {"YOUTUBE_API_KEY": "test-key"}
    if env_extra:
        env.update(env_extra)
    return runner.invoke(cli.app, ["run", "--query", "money", *args], env=env)


def test_run_expands_search_until_a_clip_is_rendered(tmp_path, monkeypatch):
    discover_calls = []
    processed = []

    def fake_discover(query, client, settings, **kwargs):
        discover_calls.append(kwargs["max_videos"])
        n = kwargs["max_videos"]
        return [make_candidate(f"v{i}") for i in range(1, n + 1)], []

    def fake_process(video, settings, **kwargs):
        processed.append(video["video_id"])
        return clipped(video["video_id"]) if video["video_id"] == "v5" else failed(video["video_id"])

    monkeypatch.setattr(cli.discovery, "discover_videos", fake_discover)
    monkeypatch.setattr(cli, "_process_video", fake_process)

    result = invoke_run(
        tmp_path,
        monkeypatch,
        [
            "--max-videos",
            "2",
            "--max-candidates",
            "8",
            "--candidates-output",
            str(tmp_path / "candidates.json"),
        ],
    )

    assert result.exit_code == 0, result.output
    # Round 1 asks for 2 candidates (both fail) -> expands to 7 (max(2*2, 2+5)),
    # then stops as soon as the first clip is rendered.
    assert discover_calls == [2, 7]
    assert processed == ["v1", "v2", "v3", "v4", "v5"]
    assert (tmp_path / "candidates.json").exists()


def test_run_stops_once_min_clips_rendered(tmp_path, monkeypatch):
    discover_calls = []
    processed = []
    seen_kwargs = {}

    def fake_discover(query, client, settings, **kwargs):
        discover_calls.append(kwargs["max_videos"])
        seen_kwargs.update(kwargs)
        return [make_candidate(f"v{i}") for i in range(1, 6)], []

    def fake_process(video, settings, **kwargs):
        processed.append(video["video_id"])
        return clipped(video["video_id"])

    monkeypatch.setattr(cli.discovery, "discover_videos", fake_discover)
    monkeypatch.setattr(cli, "_process_video", fake_process)

    result = invoke_run(
        tmp_path,
        monkeypatch,
        [
            "--max-videos",
            "5",
            "--video-duration",
            "long",
            "--candidates-output",
            str(tmp_path / "candidates.json"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert discover_calls == [5]
    assert processed == ["v1"]
    assert seen_kwargs["duration_filter"] == "long"


def test_run_min_clips_zero_processes_whole_batch_without_expanding(tmp_path, monkeypatch):
    discover_calls = []
    processed = []

    def fake_discover(query, client, settings, **kwargs):
        discover_calls.append(kwargs["max_videos"])
        return [make_candidate(f"v{i}") for i in range(1, 5)], []

    def fake_process(video, settings, **kwargs):
        processed.append(video["video_id"])
        return failed(video["video_id"])

    monkeypatch.setattr(cli.discovery, "discover_videos", fake_discover)
    monkeypatch.setattr(cli, "_process_video", fake_process)

    result = invoke_run(
        tmp_path,
        monkeypatch,
        [
            "--max-videos",
            "4",
            "--min-clips",
            "0",
            "--candidates-output",
            str(tmp_path / "candidates.json"),
        ],
    )

    # No clips and all four failed -> exit code 1, but the whole batch ran.
    assert result.exit_code == 1
    assert discover_calls == [4]
    assert processed == ["v1", "v2", "v3", "v4"]


def test_run_expansion_stops_when_no_new_candidates(tmp_path, monkeypatch):
    discover_calls = []
    processed = []

    def fake_discover(query, client, settings, **kwargs):
        discover_calls.append(kwargs["max_videos"])
        # Always the same two candidates, even when more are requested.
        return [make_candidate("v1"), make_candidate("v2")], []

    def fake_process(video, settings, **kwargs):
        processed.append(video["video_id"])
        return failed(video["video_id"])

    monkeypatch.setattr(cli.discovery, "discover_videos", fake_discover)
    monkeypatch.setattr(cli, "_process_video", fake_process)

    result = invoke_run(
        tmp_path,
        monkeypatch,
        [
            "--max-videos",
            "2",
            "--max-candidates",
            "10",
            "--candidates-output",
            str(tmp_path / "candidates.json"),
        ],
    )

    assert result.exit_code == 1
    assert discover_calls == [2, 7]  # one expansion, then no new ids -> stop
    assert processed == ["v1", "v2"]


def test_run_stops_immediately_on_youtube_bot_check(tmp_path, monkeypatch):
    discover_calls = []
    downloads = []

    def fake_discover(query, client, settings, **kwargs):
        discover_calls.append(kwargs["max_videos"])
        return [make_candidate(f"v{i}") for i in range(1, 6)], []

    def fake_check(video, settings, user_confirmed=False):
        return rights.RightsDecision(
            allowed=True, reason="Allowed: Creative Commons license", basis="creative_commons"
        )

    def fake_download(video, settings, **kwargs):
        downloads.append(video["video_id"])
        raise downloader.BotCheckError("yt-dlp was refused by YouTube's bot check")

    monkeypatch.setattr(cli.discovery, "discover_videos", fake_discover)
    monkeypatch.setattr(cli.rights, "check_rights", fake_check)
    monkeypatch.setattr(cli.downloader, "download_video", fake_download)
    # Auto mode falls back to the free-licensed sources after a bot check;
    # keep the test offline by making that search return nothing.
    monkeypatch.setattr(cli.freevideo, "search_free_videos", lambda *a, **k: ([], []))

    result = invoke_run(
        tmp_path,
        monkeypatch,
        [
            "--max-videos",
            "5",
            "--max-candidates",
            "25",
            "--candidates-output",
            str(tmp_path / "candidates.json"),
        ],
    )

    # The first bot check ends the run: no further downloads, no search expansion.
    assert result.exit_code == 1
    assert discover_calls == [5]
    assert downloads == ["v1"]
    assert "bot check" in result.output.lower()
