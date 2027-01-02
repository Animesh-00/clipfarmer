"""Manifest generation for each processed video.

Writes `output/<video_id>/manifest.json` describing the source metadata, the
rights decision, the transcript used, and every rendered clip (video, SRT,
thumbnail, timing, hook, scorer). Nothing is ever uploaded or published.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from . import __version__, utils
from .config import Settings

SCHEMA_VERSION = 1


def manifest_path(output_dir: str | Path, video_id: str) -> Path:
    return Path(output_dir) / utils.safe_slug(video_id) / "manifest.json"


def _iso_now(generated_at: datetime | None = None) -> str:
    moment = generated_at or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def new_manifest(
    video_id: str,
    *,
    candidate: Mapping[str, Any] | None = None,
    settings: Settings | None = None,
    rights_decision: Any | None = None,
    transcript: Mapping[str, Any] | None = None,
    platform: str = "shorts",
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    """Create an empty manifest document for one video."""
    cand = dict(candidate or {})
    rights_block: dict[str, Any] = {}
    if rights_decision is not None:
        rights_block = {
            "allowed": bool(getattr(rights_decision, "allowed", False)),
            "basis": str(getattr(rights_decision, "basis", "")),
            "reason": str(getattr(rights_decision, "reason", "")),
        }

    transcript_block: dict[str, Any] | None = None
    if transcript:
        transcript_block = {
            "source": transcript.get("source"),
            "language": transcript.get("language"),
            "duration": transcript.get("duration"),
            "segments": len(transcript.get("segments") or []),
            "file": "transcript.json",
        }

    output_settings: dict[str, Any] = {}
    if settings is not None:
        output_settings = {
            "clip_min_sec": settings.clip_min_sec,
            "clip_max_sec": settings.clip_max_sec,
            "max_clips_per_video": settings.max_clips_per_video,
            "target_width": settings.target_width,
            "target_height": settings.target_height,
            "target_fps": settings.target_fps,
            "ollama_model": settings.ollama_model,
            "whisper_model": settings.whisper_model,
        }

    now = _iso_now(generated_at)
    source = {
        "video_id": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "title": cand.get("title", ""),
        "channel_id": cand.get("channel_id", ""),
        "channel_title": cand.get("channel_title", ""),
        "published_at": cand.get("published_at", ""),
        "duration_sec": cand.get("duration_sec", 0.0),
        "view_count": cand.get("view_count", 0),
        "license": cand.get("license", ""),
        "viral_score": cand.get("viral_score"),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "generator": f"viralclipbot {__version__}",
        "created_at": now,
        "updated_at": now,
        "status": "pending",
        "platform": platform,
        "video_id": video_id,
        "source": source,
        "rights": rights_block,
        "transcript": transcript_block,
        "settings": output_settings,
        "clips": [],
        "errors": [],
        "publish": {"auto_upload": False, "note": "ViralClipBot never uploads or publishes clips."},
    }


def add_clip(manifest: dict[str, Any], clip_result: Mapping[str, Any]) -> dict[str, Any]:
    """Append a rendered clip entry to the manifest."""
    entry = {
        "index": clip_result.get("index"),
        "file": clip_result.get("video"),
        "srt": clip_result.get("srt"),
        "thumbnail": clip_result.get("thumbnail"),
        "start": clip_result.get("start"),
        "end": clip_result.get("end"),
        "duration": clip_result.get("duration"),
        "score": clip_result.get("score"),
        "hook": clip_result.get("hook"),
        "caption": clip_result.get("caption"),
        "on_screen_text": clip_result.get("on_screen_text"),
        "reason": clip_result.get("reason"),
        "scorer": clip_result.get("scorer"),
        "captions_burned": clip_result.get("captions_burned", False),
    }
    manifest.setdefault("clips", []).append(entry)
    manifest["updated_at"] = _iso_now()
    return entry


def add_error(manifest: dict[str, Any], message: str) -> None:
    manifest.setdefault("errors", []).append(message)
    manifest["updated_at"] = _iso_now()


def save_manifest(output_dir: str | Path, video_id: str, manifest: Mapping[str, Any]) -> Path:
    manifest = dict(manifest)
    manifest["updated_at"] = _iso_now()
    path = manifest_path(output_dir, video_id)
    utils.write_json(path, manifest)
    return path


def save_manifest_file(path: str | Path, manifest: Mapping[str, Any]) -> Path:
    manifest = dict(manifest)
    manifest["updated_at"] = _iso_now()
    return utils.write_json(path, manifest)


def load_manifest(path: str | Path) -> dict[str, Any]:
    data = utils.read_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"manifest is not a JSON object: {path}")
    return data
