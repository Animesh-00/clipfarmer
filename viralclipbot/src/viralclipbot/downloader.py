"""Permitted downloads only.

Uses a plain yt-dlp invocation for videos that passed the rights gate. It does
NOT pass cookies, does NOT try to bypass login walls, age gates, paid content,
or rate limits, and does NOT download anything the rights gate rejects.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from . import rights, utils
from .config import Settings


class DownloadError(RuntimeError):
    """Raised when a permitted download could not be completed."""


class BotCheckError(DownloadError):
    """YouTube refused the download with a sign-in / bot check.

    This is an IP-level refusal (common on GitHub-hosted runners and other
    datacenter networks). ViralClipBot never retries it with cookies, tokens,
    or other workarounds.
    """


_BOT_CHECK_TEXT = (
    "not a bot",
    "sign in to confirm",
    "bot check",
)


def _is_bot_check_text(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _BOT_CHECK_TEXT)


def video_download_dir(video_id: str, settings: Settings) -> Path:
    return Path(settings.download_dir) / utils.safe_slug(video_id)


def find_downloaded_source(video_id: str, settings: Settings) -> Path | None:
    """Return an existing downloaded source file for `video_id`, if any."""
    work_dir = video_download_dir(video_id, settings)
    if not work_dir.exists():
        return None
    preferred = work_dir / "source.mp4"
    if preferred.exists() and preferred.stat().st_size > 0:
        return preferred
    for candidate in sorted(work_dir.glob("source.*")):
        if candidate.suffix in {".part", ".ytdl", ".json", ".srt", ".ass"}:
            continue
        if candidate.stat().st_size > 0:
            return candidate
    return None


def download_video(
    video: Mapping[str, Any],
    settings: Settings,
    *,
    user_confirmed: bool = False,
    timeout: float = 1800.0,
) -> Path:
    """Download the source video for a *permitted* candidate.

    Raises rights.RightsError (and logs the reason) when the download is not
    allowed. Raises DownloadError on tooling / network failures.
    """
    decision = rights.check_rights(video, settings, user_confirmed=user_confirmed)
    if not decision.allowed:
        utils.warn(decision.reason)
        raise rights.RightsError(decision)

    video_id = str(video.get("video_id") or "").strip()
    if not video_id:
        raise DownloadError("candidate is missing video_id")
    utils.info(f"rights check passed for {video_id}: {decision.reason}")

    existing = find_downloaded_source(video_id, settings)
    if existing is not None:
        size_mb = existing.stat().st_size / (1024 * 1024)
        utils.info(f"using existing download for {video_id} ({existing.name}, {size_mb:.1f} MB)")
        return existing

    ytdlp = utils.which(settings.ytdlp_bin)
    if not ytdlp:
        raise DownloadError(
            f"'{settings.ytdlp_bin}' was not found. Install it with "
            "`pip install -U yt-dlp` (or use the bundled requirements.txt)."
        )

    work_dir = utils.ensure_dir(video_download_dir(video_id, settings))
    out_template = str(work_dir / "source.%(ext)s")
    url = f"https://www.youtube.com/watch?v={video_id}"
    cmd = [
        ytdlp,
        "--no-playlist",
        "--no-progress",
        "--no-warnings",
        "--newline",
        "--retries",
        "3",
        "--socket-timeout",
        "30",
        "-f",
        "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b",
        "--merge-output-format",
        "mp4",
        "-o",
        out_template,
        url,
    ]
    utils.info(f"downloading {url} with yt-dlp (permitted content only)")
    try:
        utils.run_command(cmd, timeout=timeout)
    except utils.CommandError as exc:
        if _is_bot_check_text(str(exc)):
            raise BotCheckError(
                f"yt-dlp was refused by YouTube's bot check for {video_id} "
                "('Sign in to confirm you're not a bot'). This is an IP-level block, "
                "common on GitHub-hosted runners and other datacenter networks. "
                "ViralClipBot will not bypass it (no cookies, tokens, or workarounds). "
                "Run ViralClipBot on your own computer or a self-hosted GitHub runner."
            ) from exc
        hint = (
            "If YouTube asked for a sign-in or bot check, do not bypass it — use a video "
            "whose download is openly available. YouTube often blocks downloads from "
            "GitHub-hosted runners; running ViralClipBot on your own computer or a "
            "self-hosted runner avoids that."
        )
        raise DownloadError(f"yt-dlp failed for {video_id}: {exc}. {hint}") from exc

    source = find_downloaded_source(video_id, settings)
    if source is None:
        raise DownloadError(
            f"yt-dlp finished but no source file was found in {work_dir}. "
            "The video may be unavailable for download."
        )
    size_mb = source.stat().st_size / (1024 * 1024)
    utils.success(f"downloaded {video_id} -> {source} ({size_mb:.1f} MB)")
    return source
