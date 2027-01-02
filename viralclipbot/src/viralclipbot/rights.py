"""Hard rights gate: never download a video unless the user may use it.

Rules (checked in this order):
1. Hard blocks that nobody can override with a flag:
   - unavailable / private / members-only videos
   - age-restricted videos
   - live or upcoming streams
   - failed / rejected / deleted uploads
2. Allowed if any of:
   - video license is Creative Commons and settings.allow_creative_commons is True
   - video is a free-licensed (public domain, CC0, CC BY, CC BY-SA) candidate from
     Archive.org or Wikimedia Commons and settings.allow_creative_commons is True
   - channel_id is in settings.allowed_channel_ids (your channel / allowlist)
   - the user explicitly confirmed rights (`--i-have-rights`)
3. Everything else is skipped with the log line "Skipped: no download permission".

ViralClipBot never uploads or publishes clips.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

SKIP_NO_PERMISSION = "Skipped: no download permission"

# Free-licensed open sources (used when YouTube blocks the runner's IP).
# Only licenses that allow reuse AND modification are accepted.
FREE_SOURCES = {"archive.org", "commons.wikimedia.org"}
FREE_LICENSE_FAMILIES = {"publicdomain", "cc0", "cc-by", "cc-by-sa"}

_BLOCKED_PRIVACY = {"private", "membersonly", "members_only", "subscriberonly", "subscriber_only"}
_BLOCKED_UPLOAD_STATUS = {"failed", "rejected", "deleted"}
_BLOCKED_LIVE = {"live", "upcoming"}
_PLACEHOLDER_TITLES = {"private video", "deleted video"}


class RightsError(RuntimeError):
    """Raised by assert_download_allowed when a download must not happen."""

    def __init__(self, decision: "RightsDecision"):
        self.decision = decision
        super().__init__(decision.reason)


@dataclass(frozen=True)
class RightsDecision:
    allowed: bool
    reason: str
    basis: str  # creative_commons | free_license | allowlisted_channel | user_confirmed | blocked_unavailable | no_permission

    def __bool__(self) -> bool:  # convenience: `if decision:`
        return self.allowed


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return bool(value)


def _hard_block_reason(video: Mapping[str, Any]) -> str | None:
    """Return a human-readable reason if the video must never be downloaded."""
    if video.get("available") is False or video.get("is_unavailable") is True:
        return "video is unavailable"

    title = str(video.get("title") or "").strip().lower()
    if title in _PLACEHOLDER_TITLES:
        return "video is unavailable"

    privacy = str(video.get("privacy_status") or video.get("privacyStatus") or "").strip().lower()
    if privacy in _BLOCKED_PRIVACY:
        return "video is private or members-only"

    upload_status = str(video.get("upload_status") or video.get("uploadStatus") or "").strip().lower()
    if upload_status in _BLOCKED_UPLOAD_STATUS:
        return "video upload is not available"

    live = str(
        video.get("live_broadcast_content") or video.get("liveBroadcastContent") or "none"
    ).strip().lower()
    if live in _BLOCKED_LIVE:
        return "video is a live or upcoming stream"

    if _truthy(video.get("age_restricted")) or _truthy(video.get("ageRestricted")):
        return "video is age-restricted"

    rating = video.get("content_rating") or video.get("contentRating") or {}
    if isinstance(rating, Mapping):
        yt_rating = str(rating.get("ytRating") or "").strip()
        if yt_rating.lower() == "ytagerestricted":
            return "video is age-restricted"

    return None


def check_rights(
    video: Mapping[str, Any],
    settings: Any,
    *,
    user_confirmed: bool = False,
) -> RightsDecision:
    """Decide whether `video` may be downloaded.

    `video` is a candidate dict with at least `channel_id` and `license`; optional
    keys: privacy_status, upload_status, live_broadcast_content, age_restricted,
    content_rating, available.
    """
    blocked = _hard_block_reason(video)
    if blocked:
        return RightsDecision(
            allowed=False,
            reason=f"Skipped: {blocked} (never downloaded)",
            basis="blocked_unavailable",
        )

    license_name = str(video.get("license") or "").strip().lower()
    allow_cc = bool(getattr(settings, "allow_creative_commons", True))
    if allow_cc and license_name in {"creativecommon", "creative_commons", "creative commons", "cc"}:
        return RightsDecision(
            allowed=True,
            reason="Allowed: Creative Commons license",
            basis="creative_commons",
        )

    source = str(video.get("source") or "").strip().lower()
    family = str(video.get("license_family") or "").strip().lower()
    if allow_cc and source in FREE_SOURCES and family in FREE_LICENSE_FAMILIES:
        return RightsDecision(
            allowed=True,
            reason=f"Allowed: {family} license on {source}",
            basis="free_license",
        )

    allowed_channels = {
        str(c).strip()
        for c in (getattr(settings, "allowed_channel_ids", ()) or ())
        if str(c).strip()
    }
    channel_id = str(video.get("channel_id") or video.get("channelId") or "").strip()
    if channel_id and channel_id in allowed_channels:
        return RightsDecision(
            allowed=True,
            reason="Allowed: channel is in ALLOWED_CHANNEL_IDS (your channel / allowlist)",
            basis="allowlisted_channel",
        )

    if user_confirmed:
        return RightsDecision(
            allowed=True,
            reason="Allowed: user confirmed they have rights (--i-have-rights)",
            basis="user_confirmed",
        )

    return RightsDecision(
        allowed=False,
        reason=SKIP_NO_PERMISSION,
        basis="no_permission",
    )


def assert_download_allowed(
    video: Mapping[str, Any],
    settings: Any,
    *,
    user_confirmed: bool = False,
) -> RightsDecision:
    """Raise RightsError unless the video is permitted for download."""
    decision = check_rights(video, settings, user_confirmed=user_confirmed)
    if not decision.allowed:
        raise RightsError(decision)
    return decision
