"""Command line interface for ViralClipBot.

Commands:
    discover  search YouTube and rank candidates by viral score
    analyze   process candidates from a candidates.json file
    clip      cut one manual clip from a permitted video
    run       discover + analyze in one go
    doctor    check dependencies and configuration

This tool never uploads or publishes clips.
"""
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Mapping, NoReturn, Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import __version__, clipper, discovery, downloader, freevideo, rights, scorer, transcriber, utils
from . import manifest as manifest_mod
from .config import ConfigError, Settings, parse_channel_ids
from .youtube_client import MissingApiKeyError, QuotaExceededError, YouTubeClient, YouTubeError

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="ViralClipBot — find viral-potential videos and cut permitted clips locally. Never uploads.",
)
console = Console(highlight=False)
err_console = Console(stderr=True, highlight=False)

PLATFORMS = ("shorts", "tiktok", "reels")
_KNOWN_WHISPER_MODELS = {
    "tiny", "tiny.en", "base", "base.en", "small", "small.en",
    "medium", "medium.en", "large-v1", "large-v2", "large-v3",
    "distil-small.en", "distil-medium.en", "distil-large-v2", "distil-large-v3",
    "turbo", "large-v3-turbo",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _fail(message: str, code: int = 1) -> NoReturn:
    err_console.print(f"[bold red]error:[/bold red] {escape(str(message))}")
    raise typer.Exit(code=code)


def _load_settings(allowed_channels: Optional[List[str]] = None) -> Settings:
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        _fail(f"invalid configuration: {exc}")
    extra = parse_channel_ids(allowed_channels or [])
    if extra:
        settings = replace(settings, allowed_channel_ids=settings.allowed_channel_ids | extra)
    return settings


def _validated_platform(platform: str) -> str:
    value = str(platform or "").strip().lower()
    if value not in PLATFORMS:
        _fail(f"unsupported platform {platform!r}; choose one of: {', '.join(PLATFORMS)}")
    return value


def _print_candidates_table(candidates: List[discovery.Candidate], limit: int = 25) -> None:
    if not candidates:
        console.print("No candidates passed the filters.")
        return
    table = Table(title="Ranked candidates (viral_score 0-100)")
    table.add_column("#", justify="right")
    table.add_column("Video ID")
    table.add_column("Score", justify="right")
    table.add_column("Views/h", justify="right")
    table.add_column("Dur", justify="right")
    table.add_column("License")
    table.add_column("Title", overflow="fold")
    for i, c in enumerate(candidates[:limit], start=1):
        minutes = int(c.duration_sec // 60)
        seconds = int(c.duration_sec % 60)
        table.add_row(
            str(i),
            escape(c.video_id),
            f"{c.viral_score:.1f}",
            f"{c.views_per_hour:,.0f}",
            f"{minutes}:{seconds:02d}",
            escape(c.license),
            escape(c.title[:70]),
        )
    console.print(table)
    if len(candidates) > limit:
        console.print(f"... and {len(candidates) - limit} more in the JSON file")


def _print_results(results: List[Dict[str, Any]]) -> None:
    if not results:
        console.print("Nothing was processed.")
        return
    table = Table(title="Run summary")
    table.add_column("Video ID")
    table.add_column("Status")
    table.add_column("Clips", justify="right")
    table.add_column("Details", overflow="fold")
    for r in results:
        clip_count = len([c for c in (r.get("clips") or []) if c.get("video")])
        detail = r.get("reason") or ""
        if not detail and r.get("manifest"):
            detail = f"manifest: {r['manifest']}"
        table.add_row(
            escape(str(r.get("video_id") or "?")),
            escape(str(r.get("status") or "?")),
            str(clip_count),
            escape(str(detail)[:160]),
        )
    console.print(table)


def _print_run_totals(results: List[Dict[str, Any]]) -> Dict[str, int]:
    totals = {
        "videos": len(results),
        "clipped": sum(1 for r in results if r.get("status") == "clipped"),
        "skipped": sum(1 for r in results if r.get("status") == "skipped"),
        "failed": sum(1 for r in results if r.get("status") == "failed"),
        "no_clips": sum(1 for r in results if r.get("status") == "no_clips"),
        "clips": sum(
            len([c for c in (r.get("clips") or []) if c.get("video")]) for r in results
        ),
    }
    console.print(
        f"Videos: {totals['videos']} | clipped: {totals['clipped']} | skipped: {totals['skipped']} "
        f"| failed: {totals['failed']} | clips rendered: {totals['clips']}"
    )
    return totals


# ---------------------------------------------------------------------------
# Core pipeline
# ---------------------------------------------------------------------------
def _process_video(
    video: Mapping[str, Any],
    settings: Settings,
    *,
    clips_per_video: int,
    platform: str,
    user_confirmed: bool,
    allow_overlaps: bool,
    use_llm: bool,
    burn_captions: bool = True,
    manual_clip: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Rights gate -> download -> transcript -> scoring -> render -> manifest."""
    video_id = str(video.get("video_id") or "").strip()
    if not video_id:
        return {"video_id": "", "status": "failed", "reason": "missing video_id", "clips": []}

    decision = rights.check_rights(video, settings, user_confirmed=user_confirmed)
    if not decision.allowed:
        utils.warn(f"{video_id}: {decision.reason}")
        return {
            "video_id": video_id,
            "status": "skipped",
            "reason": decision.reason,
            "basis": decision.basis,
            "clips": [],
        }

    is_free_source = str(video.get("source") or "").strip().lower() in freevideo.FREE_SOURCES

    # Download (re-checks rights internally and logs "Skipped: no download permission")
    try:
        if is_free_source:
            source = freevideo.download_free_video(video, settings)
        else:
            source = downloader.download_video(video, settings, user_confirmed=user_confirmed)
    except rights.RightsError as exc:
        utils.warn(f"{video_id}: {exc.decision.reason}")
        return {
            "video_id": video_id,
            "status": "skipped",
            "reason": exc.decision.reason,
            "basis": exc.decision.basis,
            "clips": [],
        }
    except Exception as exc:
        utils.error(f"{video_id}: download failed: {exc}")
        result: Dict[str, Any] = {
            "video_id": video_id,
            "status": "failed",
            "reason": f"download failed: {exc}",
            "clips": [],
        }
        if isinstance(exc, downloader.BotCheckError):
            result["bot_check"] = True
        return result

    out_dir = utils.ensure_dir(settings.video_output_dir(video_id))
    download_dir = downloader.video_download_dir(video_id, settings)
    source_duration = clipper.probe_duration(source, settings) or float(
        video.get("duration_sec") or 0.0
    )

    # Transcript: youtube-transcript-api first, then local faster-whisper
    transcript: Optional[Dict[str, Any]] = None
    try:
        transcript = transcriber.get_transcript(
            video_id,
            settings,
            media_path=source,
            work_dir=download_dir,
            video_duration=source_duration or None,
            use_transcript_api=not is_free_source,
        )
    except transcriber.TranscriptionError as exc:
        if manual_clip is None:
            utils.error(f"{video_id}: transcription failed: {exc}")
            manifest = manifest_mod.new_manifest(
                video_id,
                candidate=video,
                settings=settings,
                rights_decision=decision,
                platform=platform,
            )
            manifest["status"] = "failed"
            manifest_mod.add_error(manifest, f"transcription failed: {exc}")
            manifest_path = manifest_mod.save_manifest(out_dir, video_id, manifest)
            return {
                "video_id": video_id,
                "status": "failed",
                "reason": f"transcription failed: {exc}",
                "clips": [],
                "manifest": str(manifest_path),
            }
        utils.warn(f"{video_id}: no transcript ({exc}); rendering the manual clip without captions")

    if transcript is not None:
        utils.write_json(out_dir / "transcript.json", transcript)

    # Clip moments
    if manual_clip is not None:
        clip_specs: List[Dict[str, Any]] = [dict(manual_clip)]
    else:
        clip_specs = scorer.score_moments(
            transcript or {},
            settings,
            clips_per_video,
            allow_overlaps=allow_overlaps,
            video_duration=source_duration or None,
            use_llm=use_llm,
        )
    if not clip_specs:
        manifest = manifest_mod.new_manifest(
            video_id,
            candidate=video,
            settings=settings,
            rights_decision=decision,
            transcript=transcript,
            platform=platform,
        )
        manifest["status"] = "no_clips"
        manifest["source_duration_sec"] = source_duration
        manifest_mod.add_error(manifest, "no valid clip moments were found")
        manifest_path = manifest_mod.save_manifest(out_dir, video_id, manifest)
        return {
            "video_id": video_id,
            "status": "no_clips",
            "reason": "no valid clip moments were found",
            "clips": [],
            "manifest": str(manifest_path),
        }

    # Render every clip
    clip_results: List[Dict[str, Any]] = []
    render_errors: List[str] = []
    for index, spec in enumerate(clip_specs, start=1):
        try:
            result = clipper.render_clip(
                source,
                out_dir,
                spec,
                settings=settings,
                index=index,
                transcript=transcript,
                burn_captions=burn_captions,
            )
        except clipper.ClipperError as exc:
            utils.error(f"{video_id} clip {index}: {exc}")
            render_errors.append(f"clip {index}: {exc}")
            continue
        except Exception as exc:  # keep going with the remaining clips
            utils.error(f"{video_id} clip {index}: unexpected render error: {exc}")
            render_errors.append(f"clip {index}: {exc}")
            continue
        clip_results.append(result)

    manifest = manifest_mod.new_manifest(
        video_id,
        candidate=video,
        settings=settings,
        rights_decision=decision,
        transcript=transcript,
        platform=platform,
    )
    manifest["source_duration_sec"] = source_duration
    for result in clip_results:
        manifest_mod.add_clip(manifest, result)
    for error in render_errors:
        manifest_mod.add_error(manifest, error)
    rendered = len(clip_results)
    if rendered:
        manifest["status"] = "clipped"
    elif render_errors:
        manifest["status"] = "failed"
    else:
        manifest["status"] = "no_clips"
    manifest_path = manifest_mod.save_manifest(out_dir, video_id, manifest)

    status = "clipped" if rendered else "failed"
    reason = ""
    if not rendered:
        reason = render_errors[0] if render_errors else "no clips rendered"
    return {
        "video_id": video_id,
        "status": status,
        "reason": reason,
        "clips": clip_results,
        "manifest": str(manifest_path),
    }


def _clips_render_count(results: List[Dict[str, Any]]) -> int:
    return sum(
        len([c for c in (r.get("clips") or []) if isinstance(c, dict) and c.get("video")])
        for r in results
    )


def _run_pipeline(
    candidates: List[discovery.Candidate],
    settings: Settings,
    *,
    clips_per_video: int,
    platform: str,
    user_confirmed: bool,
    allow_overlaps: bool,
    use_llm: bool,
    burn_captions: bool = True,
    min_clips: int = 0,
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for candidate in candidates:
        utils.info(f"=== processing {candidate.video_id}: {candidate.title[:80]} ===")
        try:
            result = _process_video(
                candidate.to_dict(),
                settings,
                clips_per_video=clips_per_video,
                platform=platform,
                user_confirmed=user_confirmed,
                allow_overlaps=allow_overlaps,
                use_llm=use_llm,
                burn_captions=burn_captions,
            )
        except KeyboardInterrupt:
            utils.warn("interrupted by user")
            break
        except Exception as exc:  # never let one video kill the whole run
            utils.error(f"{candidate.video_id}: unexpected error: {exc}")
            result = {
                "video_id": candidate.video_id,
                "status": "failed",
                "reason": f"unexpected error: {exc}",
                "clips": [],
            }
        results.append(result)
        if result.get("bot_check"):
            utils.warn(
                "stopping: YouTube refused the download with a bot check; further downloads "
                "from this network will fail the same way"
            )
            break
        if min_clips > 0 and _clips_render_count(results) >= min_clips:
            break
    return results


# ---------------------------------------------------------------------------
# discover
# ---------------------------------------------------------------------------
@app.command()
def discover(
    query: str = typer.Option(..., "--query", "-q", help="Search query for YouTube discovery."),
    max_videos: int = typer.Option(20, "--max-videos", min=1, max=50, help="Maximum candidates to keep."),
    published_after: Optional[str] = typer.Option(
        "30d", "--published-after", help="Only videos newer than this (e.g. 30d, 12h). Use 'none' to disable."
    ),
    min_duration: float = typer.Option(60.0, "--min-duration", min=0.0, help="Minimum source duration (seconds)."),
    max_duration: Optional[float] = typer.Option(
        None, "--max-duration", min=1.0, help="Maximum source duration (seconds). Default: MAX_SOURCE_DURATION_SEC."
    ),
    order: str = typer.Option("viewCount", "--order", help="Search order: viewCount or relevance (also date/rating)."),
    include_shorts: bool = typer.Option(False, "--include-shorts", help="Include Shorts (<=60s) as candidates."),
    license_filter: Optional[str] = typer.Option(
        None,
        "--license",
        help="Only return videos with this license: creativeCommon (auto default), any, or youtube.",
    ),
    duration_filter: Optional[str] = typer.Option(
        None,
        "--video-duration",
        help="Only return videos of this length: medium (4-20 min, auto default), short, long, or any.",
    ),
    output: Path = typer.Option(Path("candidates.json"), "--output", "-o", help="Where to write candidates JSON."),
    json_only: bool = typer.Option(False, "--json", help="Print the full candidates JSON to stdout."),
) -> None:
    """Search YouTube, filter, rank by viral score, and save candidates.json."""
    settings = _load_settings()
    if order not in {"viewCount", "relevance", "date", "rating"}:
        _fail("--order must be one of: viewCount, relevance, date, rating")
    published_value: Optional[str] = None
    if published_after and published_after.strip().lower() not in {"", "none", "off", "false"}:
        published_value = published_after.strip()
    max_dur = float(max_duration) if max_duration is not None else float(settings.max_source_duration_sec)
    if max_dur < min_duration:
        _fail("--max-duration must be >= --min-duration")
    try:
        resolved_license = discovery.resolve_license_filter(settings, explicit=license_filter)
        resolved_duration = discovery.resolve_duration_filter(
            settings,
            explicit=duration_filter,
            min_duration=min_duration,
            max_duration=max_dur,
            include_shorts=bool(include_shorts or settings.include_shorts),
        )
    except ConfigError as exc:
        _fail(str(exc))

    client = YouTubeClient.from_settings(settings)
    now = utils.utcnow()
    try:
        candidates, skipped = discovery.discover_videos(
            query,
            client,
            settings,
            max_videos=max_videos,
            published_after=published_value,
            min_duration=min_duration,
            max_duration=max_dur,
            order=order,
            include_shorts=bool(include_shorts or settings.include_shorts),
            license_filter=resolved_license,
            duration_filter=resolved_duration,
            now=now,
        )
    except MissingApiKeyError as exc:
        _fail(str(exc))
    except QuotaExceededError as exc:
        _fail(str(exc))
    except YouTubeError as exc:
        _fail(str(exc))
    except ValueError as exc:
        _fail(str(exc))

    payload = discovery.discovery_payload(
        query,
        candidates,
        skipped,
        params={
            "max_videos": max_videos,
            "published_after": published_value,
            "min_duration": min_duration,
            "max_duration": max_dur,
            "order": order,
            "include_shorts": bool(include_shorts or settings.include_shorts),
            "license_filter": resolved_license,
            "video_duration": resolved_duration,
        },
        generated_at=now,
    )
    try:
        saved = discovery.save_candidates_file(output, payload)
    except OSError as exc:
        _fail(f"could not write {output}: {exc}")

    if json_only:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    _print_candidates_table(candidates)
    console.print(
        f"Saved {len(candidates)} candidate(s) to [bold]{escape(str(saved))}[/bold] "
        f"({len(skipped)} skipped by filters/API status)."
    )
    if candidates:
        console.print(
            "Next: [bold]viralclipbot analyze --candidates "
            f"{escape(str(saved))}[/bold] (add --i-have-rights only if you have permission)."
        )


# ---------------------------------------------------------------------------
# analyze
# ---------------------------------------------------------------------------
@app.command()
def analyze(
    candidates_file: Path = typer.Option(
        Path("candidates.json"), "--candidates", "-c", help="Candidates JSON produced by `discover`."
    ),
    clips_per_video: int = typer.Option(3, "--clips-per-video", min=1, max=10),
    platform: str = typer.Option("shorts", "--platform", help="Target platform: shorts | tiktok | reels."),
    i_have_rights: bool = typer.Option(
        False, "--i-have-rights", help="Confirm you own or have permission to use every candidate being downloaded."
    ),
    allowed_channels: Optional[List[str]] = typer.Option(
        None, "--allowed-channel", help="Channel ID you own or may clip (repeatable)."
    ),
    allow_overlaps: bool = typer.Option(False, "--allow-overlaps", help="Allow overlapping clip suggestions."),
    no_llm: bool = typer.Option(False, "--no-llm", help="Skip Ollama and use the heuristic scorer."),
    no_captions: bool = typer.Option(False, "--no-captions", help="Do not burn captions into clips."),
    limit: Optional[int] = typer.Option(None, "--limit", min=1, help="Process at most N candidates."),
) -> None:
    """Download, transcribe, score, and clip permitted candidates from a JSON file."""
    settings = _load_settings(allowed_channels)
    platform = _validated_platform(platform)
    if not Path(candidates_file).exists():
        _fail(f"candidates file not found: {candidates_file}")
    try:
        candidates, meta = discovery.load_candidates_file(candidates_file)
    except Exception as exc:
        _fail(f"could not read {candidates_file}: {exc}")
    if limit is not None:
        candidates = candidates[:limit]
    if not candidates:
        _fail(f"no candidates found in {candidates_file}")

    console.print(
        f"Analyzing {len(candidates)} candidate(s) from {escape(str(candidates_file))} "
        f"(clips/video={clips_per_video}, platform={platform}, llm={'off' if no_llm else settings.ollama_model})"
    )
    results = _run_pipeline(
        candidates,
        settings,
        clips_per_video=clips_per_video,
        platform=platform,
        user_confirmed=bool(i_have_rights),
        allow_overlaps=bool(allow_overlaps),
        use_llm=not no_llm,
        burn_captions=not no_captions,
    )
    _print_results(results)
    totals = _print_run_totals(results)
    if totals["clips"] == 0 and totals["failed"] > 0:
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# clip (manual single clip)
# ---------------------------------------------------------------------------
def _fetch_metadata(video_id: str, settings: Settings) -> Dict[str, Any]:
    """Best-effort metadata fetch so the rights gate can see license/privacy."""
    try:
        client = YouTubeClient.from_settings(settings)
        items = client.get_videos([video_id])
        if items:
            return discovery.candidate_from_api_item(items[0]).to_dict()
        utils.warn(f"video {video_id} was not returned by the YouTube API")
    except Exception as exc:
        utils.warn(
            f"could not fetch metadata for {video_id} ({str(exc)[:160]}); "
            "rights depend on the allowlist or --i-have-rights"
        )
    return {"video_id": video_id, "license": "unknown"}


@app.command()
def clip(
    video_id: str = typer.Option(..., "--video-id", help="YouTube video ID to clip."),
    start: float = typer.Option(..., "--start", min=0.0, help="Clip start time in seconds."),
    end: float = typer.Option(..., "--end", min=0.0, help="Clip end time in seconds."),
    platform: str = typer.Option("shorts", "--platform", help="Target platform: shorts | tiktok | reels."),
    title: Optional[str] = typer.Option(None, "--title", help="Headline shown at the top of the clip."),
    on_screen_text: Optional[str] = typer.Option(None, "--on-screen-text", help="Short center text overlay."),
    caption: Optional[str] = typer.Option(None, "--caption", help="Caption stored in the manifest."),
    i_have_rights: bool = typer.Option(
        False, "--i-have-rights", help="Confirm you own or have permission to use this video."
    ),
    allowed_channels: Optional[List[str]] = typer.Option(
        None, "--allowed-channel", help="Channel ID you own or may clip (repeatable)."
    ),
    no_llm: bool = typer.Option(False, "--no-llm", help="Present for consistency; manual clips do not use an LLM."),
    no_captions: bool = typer.Option(False, "--no-captions", help="Do not burn captions into the clip."),
) -> None:
    """Cut one manually specified clip from a permitted video."""
    settings = _load_settings(allowed_channels)
    platform = _validated_platform(platform)
    video_id = video_id.strip()
    if not video_id:
        _fail("--video-id must not be empty")
    if end <= start:
        _fail("--end must be greater than --start")
    duration = end - start
    if duration < settings.clip_min_sec or duration > settings.clip_max_sec:
        utils.warn(
            f"manual clip length {duration:.1f}s is outside the configured range "
            f"{settings.clip_min_sec:.0f}-{settings.clip_max_sec:.0f}s; rendering anyway"
        )

    video = _fetch_metadata(video_id, settings)
    headline = title if title is not None else str(video.get("title") or "")
    manual = {
        "start": round(float(start), 3),
        "end": round(float(end), 3),
        "score": 1.0,
        "hook": headline,
        "caption": caption or headline,
        "on_screen_text": on_screen_text or "",
        "reason": "Manual clip requested via CLI",
        "scorer": "manual",
    }
    result = _process_video(
        video,
        settings,
        clips_per_video=1,
        platform=platform,
        user_confirmed=bool(i_have_rights),
        allow_overlaps=True,
        use_llm=False,
        burn_captions=not no_captions,
        manual_clip=manual,
    )
    _print_results([result])
    if result["status"] == "skipped":
        console.print(escape(str(result.get("reason") or "Skipped")))
        raise typer.Exit(code=1)
    if result["status"] != "clipped":
        _fail(result.get("reason") or "clip rendering failed")
    out_dir = settings.video_output_dir(video_id)
    for item in result.get("clips") or []:
        console.print(
            f"Clip: {escape(str(out_dir / str(item.get('video'))))} "
            f"(srt: {escape(str(item.get('srt')))} , thumb: {escape(str(item.get('thumbnail'))) })"
        )
    if result.get("manifest"):
        console.print(f"Manifest: {escape(str(result['manifest']))}")


# ---------------------------------------------------------------------------
# run helpers: free-licensed fallback (Archive.org / Wikimedia Commons)
# ---------------------------------------------------------------------------
def _print_free_candidates_table(candidates: List[freevideo.FreeCandidate], limit: int = 25) -> None:
    if not candidates:
        console.print("No free-licensed candidates found.")
        return
    table = Table(title="Free-licensed candidates (Archive.org / Wikimedia Commons)")
    table.add_column("#", justify="right")
    table.add_column("Video ID")
    table.add_column("Source")
    table.add_column("License")
    table.add_column("Dur", justify="right")
    table.add_column("Title", overflow="fold")
    for i, c in enumerate(candidates[:limit], start=1):
        minutes = int(c.duration_sec // 60)
        seconds = int(c.duration_sec % 60)
        table.add_row(
            str(i),
            escape(c.video_id),
            escape(c.source),
            escape(c.license_family),
            f"{minutes}:{seconds:02d}",
            escape(c.title[:70]),
        )
    console.print(table)


def _run_free_fallback(
    query: str,
    settings: Settings,
    *,
    clips_per_video: int,
    platform: str,
    allow_overlaps: bool,
    use_llm: bool,
    burn_captions: bool,
    min_clips: int,
    max_candidates: int,
    min_duration: float,
    max_duration: float,
    candidates_output: Path,
) -> List[Dict[str, Any]]:
    try:
        candidates, skipped = freevideo.search_free_videos(
            query,
            max_results=max_candidates,
            min_duration=min_duration,
            max_duration=max_duration,
        )
    except Exception as exc:
        utils.error(f"free-licensed video search failed: {exc}")
        return []
    utils.info(
        f"free-licensed search for {query!r}: {len(candidates)} candidate(s), {len(skipped)} skipped"
    )
    if not candidates:
        utils.warn("no free-licensed videos matched this query; nothing to clip")
        return []
    payload = {
        "query": query,
        "source": "free (Archive.org + Wikimedia Commons)",
        "params": {
            "max_videos": max_candidates,
            "min_duration": min_duration,
            "max_duration": max_duration,
        },
        "candidates": [c.to_dict() for c in candidates],
        "skipped": skipped,
    }
    try:
        out_path = Path(candidates_output)
        free_path = out_path.with_name(out_path.stem + "_free.json")
        utils.write_json(free_path, payload)
        console.print(f"Saved {len(candidates)} free-licensed candidate(s) to {escape(str(free_path))}")
    except OSError as exc:
        utils.warn(f"could not write free candidates file: {exc}")
    _print_free_candidates_table(candidates)
    return _run_pipeline(
        candidates,
        settings,
        clips_per_video=clips_per_video,
        platform=platform,
        user_confirmed=False,
        allow_overlaps=allow_overlaps,
        use_llm=use_llm,
        burn_captions=burn_captions,
        min_clips=min_clips,
    )


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------
@app.command()
def run(
    query: str = typer.Option(..., "--query", "-q", help="Search query for YouTube discovery."),
    max_videos: int = typer.Option(10, "--max-videos", min=1, max=50, help="Maximum candidates to process."),
    clips_per_video: int = typer.Option(3, "--clips-per-video", min=1, max=10),
    platform: str = typer.Option("shorts", "--platform", help="Target platform: shorts | tiktok | reels."),
    published_after: Optional[str] = typer.Option(
        "30d", "--published-after", help="Only videos newer than this (e.g. 30d, 12h). Use 'none' to disable."
    ),
    min_duration: float = typer.Option(60.0, "--min-duration", min=0.0, help="Minimum source duration (seconds)."),
    max_duration: Optional[float] = typer.Option(
        None, "--max-duration", min=1.0, help="Maximum source duration (seconds). Default: MAX_SOURCE_DURATION_SEC."
    ),
    order: str = typer.Option("viewCount", "--order", help="Search order: viewCount or relevance (also date/rating)."),
    include_shorts: bool = typer.Option(False, "--include-shorts", help="Include Shorts (<=60s) as candidates."),
    license_filter: Optional[str] = typer.Option(
        None,
        "--license",
        help="Only return videos with this license: creativeCommon (auto default), any, or youtube.",
    ),
    duration_filter: Optional[str] = typer.Option(
        None,
        "--video-duration",
        help="Only return videos of this length: medium (4-20 min, auto default), short, long, or any.",
    ),
    i_have_rights: bool = typer.Option(
        False, "--i-have-rights", help="Confirm you own or have permission to use every discovered candidate."
    ),
    allowed_channels: Optional[List[str]] = typer.Option(
        None, "--allowed-channel", help="Channel ID you own or may clip (repeatable)."
    ),
    allow_overlaps: bool = typer.Option(False, "--allow-overlaps", help="Allow overlapping clip suggestions."),
    no_llm: bool = typer.Option(False, "--no-llm", help="Skip Ollama and use the heuristic scorer."),
    no_captions: bool = typer.Option(False, "--no-captions", help="Do not burn captions into clips."),
    candidates_output: Path = typer.Option(
        Path("candidates.json"), "--candidates-output", help="Where to save the discovery results."
    ),
    min_clips: int = typer.Option(
        1,
        "--min-clips",
        min=0,
        help="Keep trying more candidates until at least this many clips are rendered (0 = only the first batch).",
    ),
    max_candidates: int = typer.Option(
        25,
        "--max-candidates",
        min=1,
        help="Upper limit of candidates to try while expanding the search to reach --min-clips.",
    ),
    source_mode: str = typer.Option(
        "auto",
        "--source",
        help=(
            "Video source: auto (YouTube first; if YouTube bot-checks this runner, fall back to "
            "free-licensed videos on Archive.org / Wikimedia Commons), youtube, or free."
        ),
    ),
) -> None:
    """Discover candidates, apply the rights gate, and clip permitted videos."""
    settings = _load_settings(allowed_channels)
    platform = _validated_platform(platform)
    source_mode = str(source_mode or "auto").strip().lower()
    if source_mode not in {"auto", "youtube", "free"}:
        _fail("--source must be one of: auto, youtube, free")
    if order not in {"viewCount", "relevance", "date", "rating"}:
        _fail("--order must be one of: viewCount, relevance, date, rating")
    published_value: Optional[str] = None
    if published_after and published_after.strip().lower() not in {"", "none", "off", "false"}:
        published_value = published_after.strip()
    max_dur = float(max_duration) if max_duration is not None else float(settings.max_source_duration_sec)
    if max_dur < min_duration:
        _fail("--max-duration must be >= --min-duration")
    include_shorts_value = bool(include_shorts or settings.include_shorts)
    try:
        resolved_license = discovery.resolve_license_filter(
            settings, explicit=license_filter, user_confirmed=bool(i_have_rights)
        )
        resolved_duration = discovery.resolve_duration_filter(
            settings,
            explicit=duration_filter,
            min_duration=min_duration,
            max_duration=max_dur,
            include_shorts=include_shorts_value,
        )
    except ConfigError as exc:
        _fail(str(exc))

    client = YouTubeClient.from_settings(settings) if source_mode != "free" else None
    now = utils.utcnow()
    min_clips_target = max(0, int(min_clips))
    max_candidates = max(int(max_candidates), int(max_videos))
    requested = int(max_videos)
    processed: set[str] = set()
    results: List[Dict[str, Any]] = []
    first_round = True
    bot_blocked = False
    while source_mode != "free":
        try:
            candidates, skipped = discovery.discover_videos(
                query,
                client,
                settings,
                max_videos=requested,
                published_after=published_value,
                min_duration=min_duration,
                max_duration=max_dur,
                order=order,
                include_shorts=include_shorts_value,
                license_filter=resolved_license,
                duration_filter=resolved_duration,
                now=now,
            )
        except (MissingApiKeyError, QuotaExceededError, YouTubeError, ValueError) as exc:
            if not first_round:
                utils.warn(f"could not fetch more candidates: {exc}")
                break
            _fail(str(exc))

        payload = discovery.discovery_payload(
            query,
            candidates,
            skipped,
            params={
                "max_videos": requested,
                "published_after": published_value,
                "min_duration": min_duration,
                "max_duration": max_dur,
                "order": order,
                "include_shorts": include_shorts_value,
                "license_filter": resolved_license,
                "video_duration": resolved_duration,
            },
            generated_at=now,
        )
        try:
            saved = discovery.save_candidates_file(candidates_output, payload)
            console.print(f"Saved {len(candidates)} candidate(s) to {escape(str(saved))}")
        except OSError as exc:
            utils.warn(f"could not write {candidates_output}: {exc}")

        if first_round:
            _print_candidates_table(candidates)

        batch = [c for c in candidates if c.video_id not in processed]
        if not batch:
            if first_round:
                console.print("No candidates passed the filters; nothing to clip.")
            break
        first_round = False
        processed.update(c.video_id for c in batch)

        remaining = max(0, min_clips_target - _clips_render_count(results))
        results.extend(
            _run_pipeline(
                batch,
                settings,
                clips_per_video=clips_per_video,
                platform=platform,
                user_confirmed=bool(i_have_rights),
                allow_overlaps=bool(allow_overlaps),
                use_llm=not no_llm,
                burn_captions=not no_captions,
                min_clips=remaining,
            )
        )
        rendered = _clips_render_count(results)
        if any(r.get("bot_check") for r in results):
            bot_blocked = True
            if source_mode == "auto":
                utils.warn(
                    "YouTube refused the download with its bot check (common on GitHub-hosted "
                    "runners). Not bypassing the check — switching to free-licensed videos on "
                    "Archive.org / Wikimedia Commons."
                )
            else:
                utils.error(
                    "YouTube refused the download with its bot check ('Sign in to confirm you're "
                    "not a bot'). This is a network-level block, common on GitHub-hosted runners; "
                    "run with --source auto or --source free to use Archive.org / Wikimedia "
                    "Commons instead. Not bypassing the check."
                )
            break
        if rendered >= min_clips_target:
            break
        if requested >= max_candidates:
            break
        next_requested = min(max_candidates, max(requested * 2, requested + 5))
        if next_requested <= requested:
            break
        utils.info(
            f"no clips yet ({rendered}/{min_clips_target} rendered); expanding search "
            f"from {requested} to {next_requested} candidates"
        )
        requested = next_requested

    if source_mode == "free" or (bot_blocked and source_mode == "auto"):
        rendered = _clips_render_count(results)
        remaining = max(0, min_clips_target - rendered) if min_clips_target > 0 else 0
        if min_clips_target == 0 or remaining > 0:
            if source_mode == "free":
                utils.info("using free-licensed sources (Archive.org / Wikimedia Commons)")
            results.extend(
                _run_free_fallback(
                    query,
                    settings,
                    clips_per_video=clips_per_video,
                    platform=platform,
                    allow_overlaps=bool(allow_overlaps),
                    use_llm=not no_llm,
                    burn_captions=not no_captions,
                    min_clips=remaining,
                    max_candidates=max_candidates,
                    min_duration=min_duration,
                    max_duration=max_dur,
                    candidates_output=candidates_output,
                )
            )

    _print_results(results)
    totals = _print_run_totals(results)
    if totals["clips"] == 0 and totals["failed"] > 0:
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------
def _check_tool(binary: str, version_args: List[str]) -> tuple[bool, str]:
    resolved = utils.which(binary)
    if not resolved:
        return False, f"'{binary}' not found on PATH"
    try:
        proc = utils.run_command([resolved, *version_args], timeout=30)
    except Exception as exc:
        return False, f"could not run {binary}: {exc}"
    lines = [line.strip() for line in (proc.stdout or proc.stderr or "").splitlines() if line.strip()]
    detail = lines[0][:80] if lines else "version unknown"
    return True, f"{resolved} ({detail})"


def _check_ffmpeg_encoders(settings: Settings) -> tuple[bool, str]:
    try:
        proc = utils.run_command(
            [settings.ffmpeg_bin, "-hide_banner", "-encoders"], timeout=30
        )
    except Exception as exc:
        return False, f"could not list encoders: {exc}"
    text = proc.stdout or ""
    missing = [name for name in ("libx264", "aac") if name not in text]
    if missing:
        return False, f"ffmpeg is missing required encoder(s): {', '.join(missing)}"
    return True, "libx264 and aac encoders available"


def _check_whisper(settings: Settings) -> tuple[str, str]:
    model = settings.whisper_model
    known = model in _KNOWN_WHISPER_MODELS or "/" in model or "\\" in model
    try:
        import faster_whisper  # noqa: F401
    except Exception as exc:
        return "warn", (
            f"faster-whisper not importable ({str(exc)[:80]}); only youtube-transcript-api captions "
            "will work"
        )
    cache = (
        Path.home()
        / ".cache"
        / "huggingface"
        / "hub"
        / f"models--Systran--faster-whisper-{model}"
    )
    if not known:
        return "warn", f"unusual WHISPER_MODEL {model!r}; known names: small, base, medium, large-v3, ..."
    if cache.exists():
        return "ok", f"faster-whisper ready; model {model!r} is cached locally"
    return "ok", f"faster-whisper ready; model {model!r} will be downloaded on first transcription"


@app.command()
def doctor() -> None:
    """Check Python, FFmpeg, yt-dlp, YouTube API key, Ollama, and Whisper."""
    checks: List[tuple[str, str, str]] = []  # (level, label, detail)

    python_ok = sys.version_info >= (3, 11)
    checks.append(
        (
            "ok" if python_ok else "fail",
            "Python",
            f"{sys.version.split()[0]} (needs >= 3.11)",
        )
    )

    try:
        settings = Settings.from_env()
        checks.append(("ok", "Config", f"loaded (.env / environment), output={settings.output_dir}"))
    except ConfigError as exc:
        checks.append(("fail", "Config", str(exc)))
        settings = Settings()

    # Directories
    try:
        settings.ensure_dirs()
        checks.append(
            ("ok", "Directories", f"download={settings.download_dir}, output={settings.output_dir}")
        )
    except OSError as exc:
        checks.append(("fail", "Directories", f"cannot create directories: {exc}"))

    # FFmpeg / FFprobe
    ffmpeg_ok, ffmpeg_detail = _check_tool(settings.ffmpeg_bin, ["-version"])
    if ffmpeg_ok:
        enc_ok, enc_detail = _check_ffmpeg_encoders(settings)
        ffmpeg_ok = enc_ok
        ffmpeg_detail = f"{ffmpeg_detail}; {enc_detail}"
    checks.append(("ok" if ffmpeg_ok else "fail", "FFmpeg", ffmpeg_detail))

    ffprobe_ok, ffprobe_detail = _check_tool(settings.ffprobe_bin, ["-version"])
    checks.append(("ok" if ffprobe_ok else "fail", "FFprobe", ffprobe_detail))

    # yt-dlp
    ytdlp_ok, ytdlp_detail = _check_tool(settings.ytdlp_bin, ["--version"])
    checks.append(("ok" if ytdlp_ok else "fail", "yt-dlp", ytdlp_detail))

    # YouTube API key (presence only; no quota spent here)
    if settings.youtube_api_key:
        key = settings.youtube_api_key
        masked = f"{key[:4]}...{key[-4:]}" if len(key) > 10 else "set"
        checks.append(("ok", "YouTube API key", f"YOUTUBE_API_KEY is set ({masked})"))
    else:
        checks.append(
            (
                "fail",
                "YouTube API key",
                "YOUTUBE_API_KEY is not set — create a free key (YouTube Data API v3) and add it to .env",
            )
        )

    # Ollama
    if not utils.which("ollama"):
        utils.info("note: the 'ollama' binary is not on PATH; checking the HTTP server instead")
    ollama_ok, ollama_detail = scorer.ollama_status(settings)
    checks.append(("ok" if ollama_ok else "warn", "Ollama", ollama_detail))

    # Whisper
    whisper_level, whisper_detail = _check_whisper(settings)
    checks.append((whisper_level, "Whisper", whisper_detail))

    # Optional transcript API
    try:
        import youtube_transcript_api  # noqa: F401

        checks.append(("ok", "youtube-transcript-api", "installed (tried before Whisper)"))
    except Exception as exc:
        checks.append(
            ("warn", "youtube-transcript-api", f"not importable ({str(exc)[:80]}); Whisper fallback only")
        )

    table = Table(title=f"ViralClipBot doctor (v{__version__})")
    table.add_column("Status")
    table.add_column("Check")
    table.add_column("Details", overflow="fold")
    for level, label, detail in checks:
        marker = {"ok": "[green]OK[/green]", "warn": "[yellow]WARN[/yellow]", "fail": "[red]FAIL[/red]"}[level]
        table.add_row(marker, escape(label), escape(detail))
    console.print(table)

    failures = [c for c in checks if c[0] == "fail"]
    warnings = [c for c in checks if c[0] == "warn"]
    if failures:
        console.print(
            f"{len(failures)} required check(s) failed, {len(warnings)} warning(s). "
            "Fix the FAIL rows before running `discover` / `run`."
        )
        raise typer.Exit(code=1)
    console.print(f"All required checks passed ({len(warnings)} warning(s)).")


@app.command()
def version() -> None:
    """Print the ViralClipBot version."""
    typer.echo(f"viralclipbot {__version__}")


def main() -> NoReturn:
    app()
    raise SystemExit(0)


if __name__ == "__main__":
    main()
