"""Transcription: youtube-transcript-api first, local faster-whisper fallback.

Transcripts are stored as JSON with segment and word timestamps. Everything
runs locally / for free; no paid transcription APIs are used.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping

from . import utils
from .config import Settings


class TranscriptionError(RuntimeError):
    """Raised when no transcript could be produced."""


def _clean_text(text: Any) -> str:
    return " ".join(str(text or "").split()).strip()


def _synthesize_words(start: float, end: float, text: str) -> list[dict[str, Any]]:
    """youtube-transcript-api has no word timings; distribute time by word length."""
    words = text.split()
    if not words:
        return []
    duration = max(0.0, end - start)
    total_chars = sum(len(w) for w in words) or 1
    cursor = start
    out: list[dict[str, Any]] = []
    for word in words:
        share = duration * len(word) / total_chars
        w_end = min(end, cursor + share)
        out.append({"word": word, "start": round(cursor, 3), "end": round(w_end, 3)})
        cursor = w_end
    return out


def build_transcript(
    video_id: str,
    segments: Iterable[Mapping[str, Any]],
    *,
    source: str,
    language: str | None = None,
    duration: float | None = None,
) -> dict[str, Any]:
    """Normalise segments into the canonical transcript dict."""
    clean_segments: list[dict[str, Any]] = []
    all_words: list[dict[str, Any]] = []
    for seg in segments:
        try:
            start = float(seg.get("start", 0.0))
            end = float(seg.get("end", start))
        except (TypeError, ValueError):
            continue
        text = _clean_text(seg.get("text"))
        if end <= start:
            end = start + 0.05
        if not text:
            continue
        words = list(seg.get("words") or [])
        if not words:
            words = _synthesize_words(start, end, text)
        clean_segments.append(
            {
                "start": round(start, 3),
                "end": round(end, 3),
                "text": text,
                "words": words,
            }
        )
        all_words.extend(words)

    clean_segments.sort(key=lambda s: (s["start"], s["end"]))
    inferred_duration = max((s["end"] for s in clean_segments), default=0.0)
    return {
        "video_id": video_id,
        "source": source,
        "language": language,
        "duration": round(float(duration if duration is not None else inferred_duration), 3),
        "segments": clean_segments,
        "words": all_words,
        "text": " ".join(s["text"] for s in clean_segments).strip(),
    }


def segment_at(transcript: Mapping[str, Any], t: float) -> dict[str, Any] | None:
    """Return the segment covering time `t` (for -ss input seeking)."""
    segments = transcript.get("segments") or []
    for seg in segments:
        try:
            if float(seg["start"]) <= t <= float(seg["end"]):
                return dict(seg)
        except (KeyError, TypeError, ValueError):
            continue
    return None


# ---------------------------------------------------------------------------
# youtube-transcript-api (optional, no download needed)
# ---------------------------------------------------------------------------
def _snippet_fields(snippet: Any) -> tuple[float, float, str]:
    if isinstance(snippet, Mapping):
        start = float(snippet.get("start", 0.0) or 0.0)
        duration = float(snippet.get("duration", 0.0) or 0.0)
        text = snippet.get("text", "")
    else:
        start = float(getattr(snippet, "start", 0.0) or 0.0)
        duration = float(getattr(snippet, "duration", 0.0) or 0.0)
        text = getattr(snippet, "text", "")
    return start, start + max(0.0, duration), _clean_text(text)


def fetch_youtube_transcript(
    video_id: str,
    languages: Iterable[str] = ("en",),
) -> dict[str, Any] | None:
    """Fetch a transcript via youtube-transcript-api. Returns None on failure."""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi  # lazy import
    except ImportError:
        utils.info("youtube-transcript-api not installed; skipping transcript API")
        return None

    languages = list(languages) or ["en"]
    raw: list[Any] | None = None
    try:
        if hasattr(YouTubeTranscriptApi, "fetch"):
            fetched = YouTubeTranscriptApi().fetch(video_id, languages=languages)
            raw = list(fetched)
        else:  # older releases
            raw = list(YouTubeTranscriptApi.get_transcript(video_id, languages=languages))
    except Exception as exc:
        utils.info(f"youtube-transcript-api unavailable for {video_id}: {str(exc)[:160]}")
        return None

    if not raw:
        return None
    segments: list[dict[str, Any]] = []
    language = languages[0]
    for snippet in raw:
        try:
            start, end, text = _snippet_fields(snippet)
            lang = None
            if isinstance(snippet, Mapping):
                lang = snippet.get("language_code") or snippet.get("language")
            else:
                lang = getattr(snippet, "language_code", None) or getattr(snippet, "language", None)
            if lang:
                language = str(lang)
            if text:
                segments.append({"start": start, "end": end, "text": text})
        except Exception:
            continue
    if not segments:
        return None
    transcript = build_transcript(video_id, segments, source="youtube-transcript-api", language=language)
    utils.success(
        f"got transcript from youtube-transcript-api ({len(transcript['segments'])} segments)"
    )
    return transcript


# ---------------------------------------------------------------------------
# faster-whisper (local, free)
# ---------------------------------------------------------------------------
def transcribe_faster_whisper(
    media_path: str | Path,
    settings: Settings,
    *,
    video_id: str | None = None,
    language: str | None = None,
) -> dict[str, Any]:
    """Transcribe a local media file with faster-whisper on CPU/GPU."""
    media = Path(media_path)
    if not media.exists():
        raise TranscriptionError(f"media file does not exist: {media}")
    try:
        from faster_whisper import WhisperModel  # lazy import
    except ImportError as exc:
        raise TranscriptionError(
            "faster-whisper is not installed. Run: pip install -r requirements.txt"
        ) from exc

    utils.info(
        f"loading faster-whisper model {settings.whisper_model!r} "
        f"(device={settings.whisper_device}, compute={settings.whisper_compute_type})"
    )
    try:
        model = WhisperModel(
            settings.whisper_model,
            device=settings.whisper_device,
            compute_type=settings.whisper_compute_type,
        )
        segments_iter, info = model.transcribe(
            str(media),
            language=language,
            word_timestamps=True,
            vad_filter=True,
            beam_size=5,
        )
    except Exception as exc:
        raise TranscriptionError(f"faster-whisper failed to start: {exc}") from exc

    utils.info("transcribing locally with Whisper (this can take a while)...")
    segments: list[dict[str, Any]] = []
    try:
        for seg in segments_iter:
            words = []
            for word in getattr(seg, "words", None) or []:
                try:
                    words.append(
                        {
                            "word": str(word.word),
                            "start": round(float(word.start), 3),
                            "end": round(float(word.end), 3),
                        }
                    )
                except (TypeError, ValueError):
                    continue
            text = _clean_text(getattr(seg, "text", ""))
            if not text:
                continue
            segments.append(
                {
                    "start": round(float(seg.start), 3),
                    "end": round(float(seg.end), 3),
                    "text": text,
                    "words": words,
                }
            )
    except Exception as exc:
        raise TranscriptionError(f"faster-whisper transcription failed: {exc}") from exc

    if not segments:
        raise TranscriptionError("faster-whisper produced no speech segments")

    duration = float(getattr(info, "duration", 0.0) or 0.0) or None
    transcript = build_transcript(
        video_id or media.stem,
        segments,
        source="faster-whisper",
        language=str(getattr(info, "language", "") or language or "") or None,
        duration=duration,
    )
    utils.success(
        f"transcribed {len(transcript['segments'])} segments with faster-whisper "
        f"(model={settings.whisper_model})"
    )
    return transcript


# ---------------------------------------------------------------------------
# High-level entry point
# ---------------------------------------------------------------------------
def transcript_path_for(work_dir: str | Path, video_id: str) -> Path:
    return Path(work_dir) / f"{utils.safe_slug(video_id)}.transcript.json"


def get_transcript(
    video_id: str,
    settings: Settings,
    *,
    media_path: str | Path | None = None,
    work_dir: str | Path | None = None,
    video_duration: float | None = None,
    use_transcript_api: bool | None = None,
    force_whisper: bool = False,
    language: str | None = None,
) -> dict[str, Any]:
    """Return a transcript dict, using cache -> transcript API -> local Whisper.

    If `work_dir` is given the transcript is cached there as
    `<video_id>.transcript.json` and reused on later runs.
    """
    cache_path: Path | None = None
    if work_dir is not None:
        cache_path = transcript_path_for(work_dir, video_id)
        if cache_path.exists():
            try:
                cached = utils.read_json(cache_path)
                if isinstance(cached, dict) and cached.get("segments"):
                    utils.info(f"using cached transcript {cache_path}")
                    return cached
            except Exception as exc:
                utils.warn(f"could not read cached transcript ({exc}); regenerating")

    want_api = settings.use_transcript_api if use_transcript_api is None else use_transcript_api
    transcript: dict[str, Any] | None = None

    if want_api and not force_whisper:
        transcript = fetch_youtube_transcript(video_id, languages=[language] if language else ["en"])

    if transcript is None:
        if media_path is not None and Path(media_path).exists():
            transcript = transcribe_faster_whisper(
                media_path, settings, video_id=video_id, language=language
            )
        else:
            raise TranscriptionError(
                f"no transcript available for {video_id}: youtube-transcript-api had none "
                "and no downloaded media was provided for local Whisper."
            )

    if video_duration and transcript.get("duration", 0) <= 0:
        transcript["duration"] = round(float(video_duration), 3)

    if cache_path is not None:
        utils.write_json(cache_path, transcript)
        utils.info(f"saved transcript -> {cache_path}")
    return transcript
