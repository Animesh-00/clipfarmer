"""FFmpeg rendering: vertical clips, captions, optional titles, thumbnails.

Outputs per clip:
    clip_01.mp4   1080x1920, 30 fps, H.264 CRF 18, AAC 192k, loudness ~ -14 LUFS
    clip_01.srt   caption sidecar derived from the transcript
    clip_01.jpg   thumbnail frame
Captions from the SRT are burned in (via an ASS conversion for exact sizing in
the vertical safe zone). No music is added unless the caller passes a music
file *and* confirms rights to it.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import utils
from .config import Settings


class ClipperError(RuntimeError):
    """Raised when FFmpeg cannot render a clip."""


# ---------------------------------------------------------------------------
# Probing
# ---------------------------------------------------------------------------
def probe_duration(path: str | Path, settings: Settings) -> float:
    try:
        proc = utils.run_command(
            [
                settings.ffprobe_bin,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            timeout=60,
        )
    except utils.CommandError:
        return 0.0
    try:
        return max(0.0, float(proc.stdout.strip().splitlines()[0]))
    except (ValueError, IndexError):
        return 0.0


def has_audio_stream(path: str | Path, settings: Settings) -> bool:
    try:
        proc = utils.run_command(
            [
                settings.ffprobe_bin,
                "-v",
                "error",
                "-select_streams",
                "a",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "csv=p=0",
                str(path),
            ],
            timeout=60,
        )
    except utils.CommandError:
        return False
    return "audio" in (proc.stdout or "").lower()


# ---------------------------------------------------------------------------
# SRT generation (deliverable captions)
# ---------------------------------------------------------------------------
def _clean_caption_text(text: str) -> str:
    return " ".join(str(text or "").split()).strip()


def _cues_from_transcript(
    transcript: Mapping[str, Any],
    clip_start: float,
    clip_end: float,
    *,
    max_line_chars: int = 24,
    max_lines: int = 2,
) -> list[tuple[float, float, list[str]]]:
    """Turn transcript segments overlapping the clip into wrapped, timed cues."""
    cues: list[tuple[float, float, list[str]]] = []
    max_chars = max_line_chars * max_lines
    for seg in transcript.get("segments") or []:
        try:
            seg_start = float(seg.get("start", 0.0))
            seg_end = float(seg.get("end", seg_start))
        except (TypeError, ValueError):
            continue
        text = _clean_caption_text(seg.get("text", ""))
        if not text:
            continue
        lo = max(seg_start, clip_start)
        hi = min(seg_end, clip_end)
        if hi - lo <= 0.08:
            continue
        chunks = utils.wrap_text(text, max_chars) or [text]
        weights = [max(1, len(c)) for c in chunks]
        total_weight = sum(weights)
        cursor = lo
        for chunk, weight in zip(chunks, weights):
            span = (hi - lo) * weight / total_weight
            c_start = cursor - clip_start
            c_end = cursor + span - clip_start
            cursor += span
            if c_end - c_start < 0.08:
                continue
            lines = utils.wrap_text(chunk, max_line_chars)[:max_lines]
            if lines:
                cues.append((max(0.0, c_start), max(0.0, c_end), lines))
    return cues


def write_srt(
    transcript: Mapping[str, Any],
    clip_start: float,
    clip_end: float,
    path: str | Path,
    *,
    max_line_chars: int = 24,
    max_lines: int = 2,
) -> Path:
    """Write an SRT file for [clip_start, clip_end] with clip-relative times."""
    cues = _cues_from_transcript(
        transcript, clip_start, clip_end, max_line_chars=max_line_chars, max_lines=max_lines
    )
    blocks: list[str] = []
    for index, (start, end, lines) in enumerate(cues, start=1):
        blocks.append(
            f"{index}\n{utils.srt_timestamp(start)} --> {utils.srt_timestamp(end)}\n"
            + "\n".join(lines)
            + "\n"
        )
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(blocks), encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# ASS helpers (for exact burn-in sizing on 1080x1920)
# ---------------------------------------------------------------------------
def _ass_time(seconds: float) -> str:
    t = max(0.0, float(seconds))
    hours = int(t // 3600)
    minutes = int((t % 3600) // 60)
    secs = t % 60
    return f"{hours}:{minutes:02d}:{secs:05.2f}"


def _ass_escape(text: str) -> str:
    # Neutralise ASS override braces and collapse whitespace.
    return _clean_caption_text(text).replace("{", "(").replace("}", ")")


def _ass_header(width: int, height: int, styles: Sequence[str]) -> str:
    return (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {width}\n"
        f"PlayResY: {height}\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n"
        "YCbCr Matrix: TV.709\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        + "\n".join(styles)
        + "\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )


def write_caption_ass_from_srt(
    srt_path: str | Path,
    ass_path: str | Path,
    *,
    width: int,
    height: int,
    font_size: int | None = None,
    margin_v: int | None = None,
) -> Path:
    """Convert the SRT into an ASS file with explicit PlayRes for burning in."""
    font_size = int(font_size or round(height * 0.034))  # ~65px at 1920 tall
    margin_v = int(margin_v or round(height * 0.16))  # keeps captions in safe zone
    style = (
        f"Style: Cap,DejaVu Sans,{font_size},&H00FFFFFF,&H00FFFFFF,&H00000000,"
        f"&H80000000,-1,0,0,0,100,100,0,0,1,5,2,2,60,60,{margin_v},1"
    )
    raw = Path(srt_path).read_text(encoding="utf-8")
    events: list[str] = []
    time_re = re.compile(
        r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})"
    )
    for block in re.split(r"\n\s*\n", raw.strip()):
        lines = [line.rstrip() for line in block.splitlines() if line.strip()]
        if len(lines) < 3:
            continue
        match = time_re.search(lines[1])
        if not match:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(g) for g in match.groups())
        start = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000.0
        end = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000.0
        text = "\\N".join(_ass_escape(line) for line in lines[2:])
        if not text:
            continue
        events.append(
            f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Cap,,0,0,0,,{{\\fad(80,80)}}{text}"
        )
    out = Path(ass_path)
    out.write_text(_ass_header(width, height, [style]) + "\n".join(events) + "\n", encoding="utf-8")
    return out


def write_title_ass(
    ass_path: str | Path,
    *,
    width: int,
    height: int,
    duration: float,
    headline: str = "",
    on_screen_text: str = "",
) -> Path | None:
    """Optional headline (top, first ~2.8s) and on-screen text (center, first ~3s)."""
    headline = _ass_escape(headline)
    on_screen_text = _ass_escape(on_screen_text)
    if not headline and not on_screen_text:
        return None

    head_size = int(round(height * 0.040))  # ~77px
    os_size = int(round(height * 0.036))  # ~69px
    styles = [
        f"Style: Headline,DejaVu Sans,{head_size},&H0000E5FF,&H0000E5FF,&H00000000,"
        f"&H80000000,-1,0,0,0,100,100,0,0,1,9,3,8,70,70,{int(round(height * 0.105))},1",
        f"Style: OnScreen,DejaVu Sans,{os_size},&H00FFFFFF,&H00FFFFFF,&H00000000,"
        f"&H80000000,-1,0,0,0,100,100,0,0,1,7,2,5,70,70,0,1",
    ]
    events: list[str] = []
    show_for = max(0.5, min(2.8, duration))
    if headline:
        rows = utils.wrap_text(headline.upper(), 20)[:3]
        text = "\\N".join(rows)
        events.append(
            f"Dialogue: 1,{_ass_time(0)},{_ass_time(show_for)},Headline,,0,0,0,,"
            f"{{\\fscx78\\fscy78\\t(0,110,\\fscx106\\fscy106)\\t(110,190,\\fscx100\\fscy100)"
            f"\\fad(100,220)}}{text}"
        )
    if on_screen_text:
        rows = utils.wrap_text(on_screen_text.upper(), 20)[:2]
        text = "\\N".join(rows)
        os_for = max(0.5, min(3.0, duration))
        events.append(
            f"Dialogue: 0,{_ass_time(0)},{_ass_time(os_for)},OnScreen,,0,0,0,,"
            f"{{\\fad(100,250)}}{text}"
        )
    out = Path(ass_path)
    out.write_text(_ass_header(width, height, styles) + "\n".join(events) + "\n", encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# Clip rendering
# ---------------------------------------------------------------------------
def _filter_filename(path: Path, cwd: Path) -> str:
    """Relative filter argument when possible (avoids escaping absolute paths)."""
    try:
        return path.resolve().relative_to(cwd.resolve()).as_posix()
    except ValueError:
        return path.as_posix().replace(":", "\\:")


def render_clip(
    source: str | Path,
    out_dir: str | Path,
    clip: Mapping[str, Any],
    *,
    settings: Settings,
    index: int = 1,
    transcript: Mapping[str, Any] | None = None,
    burn_captions: bool = True,
    music_path: str | Path | None = None,
    music_rights_confirmed: bool = False,
    thumbnail_time: float = 1.0,
) -> dict[str, Any]:
    """Render one vertical clip with captions, loudness normalization and thumbnail.

    `clip` needs start/end and optionally hook, caption, on_screen_text, score.
    Returns a result dict with paths and metadata.
    """
    source_path = Path(source)
    if not source_path.exists():
        raise ClipperError(f"source video does not exist: {source_path}")
    ffmpeg = utils.which(settings.ffmpeg_bin)
    ffprobe = utils.which(settings.ffprobe_bin)
    if not ffmpeg or not ffprobe:
        raise ClipperError(
            f"FFmpeg tools not found ({settings.ffmpeg_bin}, {settings.ffprobe_bin}). "
            "Install FFmpeg and make sure it is on PATH."
        )

    try:
        start = float(clip.get("start"))
        end = float(clip.get("end"))
    except (TypeError, ValueError) as exc:
        raise ClipperError(f"clip has invalid start/end: {clip!r}") from exc
    if not (end > start):
        raise ClipperError(f"clip end ({end}) must be greater than start ({start})")

    source_duration = probe_duration(source_path, settings)
    if source_duration > 0 and end > source_duration:
        end = source_duration
    if end - start <= 0.2:
        raise ClipperError("clip is empty after clamping to the source duration")
    duration = end - start

    out_dir_path = utils.ensure_dir(out_dir)
    stem = f"clip_{int(index):02d}"
    video_path = out_dir_path / f"{stem}.mp4"
    srt_path = out_dir_path / f"{stem}.srt"
    thumb_path = out_dir_path / f"{stem}.jpg"
    cap_ass = out_dir_path / f".{stem}.captions.ass"
    title_ass = out_dir_path / f".{stem}.title.ass"

    W, H, FPS = int(settings.target_width), int(settings.target_height), int(settings.target_fps)

    # ---- captions from the transcript (written as SRT, burned via ASS) ----
    vfilters: list[str] = [
        f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos",
        f"crop={W}:{H}:(iw-ow)/2:(ih-oh)/2",
        f"fps={FPS}",
        "setsar=1",
    ]
    temp_files: list[Path] = []
    caption_ok = False
    srt_written = False
    if transcript and burn_captions:
        write_srt(transcript, start, end, srt_path)
        srt_written = srt_path.exists() and srt_path.stat().st_size > 0
        if srt_written:
            write_caption_ass_from_srt(srt_path, cap_ass, width=W, height=H)
            temp_files.append(cap_ass)
            vfilters.append(f"ass={_filter_filename(cap_ass, out_dir_path)}")
            caption_ok = True
        else:
            utils.warn(f"{stem}: no caption cues in this window; burning without captions")

    # ---- optional headline + on-screen text ----
    hook = " ".join(str(clip.get("hook") or "").split())
    on_screen = " ".join(str(clip.get("on_screen_text") or "").split())
    if hook or on_screen:
        written = write_title_ass(
            title_ass, width=W, height=H, duration=duration, headline=hook, on_screen_text=on_screen
        )
        if written is not None:
            temp_files.append(title_ass)
            vfilters.append(f"ass={_filter_filename(title_ass, out_dir_path)}")

    # ---- audio graph: normalise voice to about -14 LUFS (EBU R128) ----
    audio_streams = has_audio_stream(source_path, settings)
    music = Path(music_path) if music_path else None
    if music is not None and music_rights_confirmed and music.exists():
        use_music = True
    else:
        if music is not None and not music_rights_confirmed:
            utils.warn("background music ignored: rights not confirmed")
        use_music = False

    filter_parts = [f"[0:v]{','.join(vfilters)}[vout]"]
    cmd: list[str] = [
        ffmpeg,
        "-nostdin",
        "-y",
        "-ss",
        f"{start:.3f}",
        "-t",
        f"{duration:.3f}",
        "-i",
        str(source_path),
    ]
    maps: list[str] = ["-map", "[vout]"]
    if audio_streams:
        if use_music and music is not None:
            cmd += ["-stream_loop", "-1", "-i", str(music)]
            filter_parts.append(
                "[0:a]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,"
                "aformat=channel_layouts=stereo[voice]"
            )
            filter_parts.append(
                f"[1:a]volume=0.15,aresample=48000,aformat=channel_layouts=stereo,atrim=0:{duration:.3f},"
                "asetpts=PTS-STARTPTS[bg]"
            )
            filter_parts.append(
                "[voice][bg]amix=inputs=2:duration=first:dropout_transition=2,"
                "aformat=channel_layouts=stereo,alimiter=limit=0.95,afade=t=out:st="
                f"{max(0.0, duration - 0.3):.3f}:d=0.3[aout]"
            )
        else:
            filter_parts.append(
                "[0:a]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,"
                "aformat=channel_layouts=stereo,"
                f"afade=t=out:st={max(0.0, duration - 0.3):.3f}:d=0.3[aout]"
            )
        maps += ["-map", "[aout]"]
    else:
        maps += ["-an"]

    cmd += [
        "-t",
        f"{duration:.3f}",
        "-filter_complex",
        ";".join(filter_parts),
        *maps,
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "18",
        "-profile:v",
        "high",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(FPS),
    ]
    if audio_streams:
        cmd += ["-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    cmd += [
        "-movflags",
        "+faststart",
        "-metadata",
        f"title={hook[:120] or stem}",
        "-metadata",
        "comment=ViralClipBot — edit of permitted source content; not for re-upload without rights",
        str(video_path),
    ]

    utils.info(
        f"rendering {stem}: {start:.2f}s -> {end:.2f}s ({duration:.1f}s) "
        f"{W}x{H}@{FPS} H.264 CRF18"
    )
    try:
        utils.run_command(cmd, timeout=1800, cwd=out_dir_path)
    except utils.CommandError as exc:
        for tmp in temp_files:
            try:
                tmp.unlink()
            except OSError:
                pass
        raise ClipperError(f"FFmpeg failed while rendering {stem}: {exc}") from exc
    finally:
        for tmp in temp_files:
            try:
                tmp.unlink()
            except OSError:
                pass

    if not video_path.exists() or video_path.stat().st_size == 0:
        raise ClipperError(f"FFmpeg reported success but {video_path} is missing/empty")

    # ---- thumbnail frame ----
    thumb_ok = False
    at = utils.clamp(float(thumbnail_time), 0.0, max(0.0, duration - 0.1))
    thumb_cmd = [
        ffmpeg,
        "-nostdin",
        "-y",
        "-ss",
        f"{at:.3f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-q:v",
        "2",
        str(thumb_path),
    ]
    try:
        utils.run_command(thumb_cmd, timeout=120, cwd=out_dir_path)
        thumb_ok = thumb_path.exists() and thumb_path.stat().st_size > 0
    except utils.CommandError as exc:
        utils.warn(f"thumbnail generation failed for {stem}: {exc}")

    size_mb = video_path.stat().st_size / (1024 * 1024)
    utils.success(f"{stem} rendered ({size_mb:.1f} MB) -> {video_path}")

    result: dict[str, Any] = {
        "index": int(index),
        "start": round(start, 3),
        "end": round(end, 3),
        "duration": round(duration, 3),
        "score": float(clip.get("score", 0.0) or 0.0),
        "hook": hook,
        "caption": " ".join(str(clip.get("caption") or "").split()),
        "on_screen_text": on_screen,
        "reason": " ".join(str(clip.get("reason") or "").split()),
        "scorer": str(clip.get("scorer") or ""),
        "video": video_path.name,
        "srt": srt_path.name if srt_written else None,
        "thumbnail": thumb_path.name if thumb_ok else None,
        "captions_burned": caption_ok,
    }
    return result


# Alias for callers/tests that prefer the shorter name.
make_clip = render_clip
