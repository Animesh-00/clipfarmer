"""Candidate discovery and viral-score ranking.

Combines YouTube Data API metadata with a transparent heuristic:

    viral_score (0-100) =
        0.40 * velocity      (views per hour since publish, log-scaled)
      + 0.20 * engagement    (like/view and comment/view ratios)
      + 0.25 * title_hooks   (question, number, curiosity gap, emotion, ...)
      + 0.15 * duration_fit  (how well the length suits short-form clipping)
"""
from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import utils
from .config import (
    LICENSE_FILTERS,
    Settings,
    normalize_duration_filter,
    normalize_license_filter,
)

# ---------------------------------------------------------------------------
# Viral score weights
# ---------------------------------------------------------------------------
WEIGHT_VELOCITY = 0.40
WEIGHT_ENGAGEMENT = 0.20
WEIGHT_TITLE = 0.25
WEIGHT_DURATION = 0.15

# views/hour that maps to a velocity score of 1.0 (log scale)
_VELOCITY_REFERENCE_VPH = 50_000.0
# engagement saturation points (like rate / comment rate)
_LIKE_RATE_SATURATION = 0.08
_COMMENT_RATE_SATURATION = 0.01

# ---------------------------------------------------------------------------
# Title hook heuristics
# ---------------------------------------------------------------------------
_HOOK_SIGNALS: dict[str, tuple[float, tuple[str, ...]]] = {
    "question": (
        0.15,
        (
            r"\?",
            r"^\s*(who|what|why|how|when|where|which|is|are|was|were|do|does|did|"
            r"can|could|would|should|have|has|will)\b",
        ),
    ),
    "number": (
        0.15,
        (
            r"\b\d+\b",
            r"\b(one|two|three|five|seven|ten|hundred|thousand|million|billion)\b",
        ),
    ),
    "curiosity_gap": (
        0.25,
        (
            r"\bsecret(s)?\b",
            r"\bthe truth\b",
            r"\bnobody\b",
            r"\bno one\b",
            r"\byou won'?t believe\b",
            r"\bwon'?t believe\b",
            r"\b(didn'?t|did you) know\b",
            r"\bwhat happens\b",
            r"\bnobody tells you\b",
            r"\bthey don'?t want\b",
            r"\bhidden\b",
            r"\brevealed\b",
            r"\bactually\b",
        ),
    ),
    "emotion": (
        0.20,
        (
            r"\b(shocking|unbelievable|insane|crazy|heartbreaking|terrifying|scary|"
            r"incredible|epic|hilarious|wild|brutal|emotional|amazing|unreal|"
            r"mind[- ]blowing)\b",
        ),
    ),
    "controversy": (
        0.15,
        (
            r"\b(vs\.?|versus|debate|controvers(y|ial)|exposed|scam|fake|banned|"
            r"illegal|caught|drama|beef|destroyed|roast|lied|lie|wrong)\b",
        ),
    ),
    "how_to": (
        0.20,
        (
            r"^\s*how to\b",
            r"^\s*how i\b",
            r"\btutorial\b",
            r"\bstep[- ]by[- ]step\b",
            r"\bguide\b",
            r"\bhack(s)?\b",
            r"\btips\b",
            r"\btricks\b",
        ),
    ),
}
_HOOK_REGEXES: dict[str, tuple[float, tuple[re.Pattern[str], ...]]] = {
    name: (weight, tuple(re.compile(pattern, re.IGNORECASE) for pattern in patterns))
    for name, (weight, patterns) in _HOOK_SIGNALS.items()
}

_QUESTION_START_RE = re.compile(
    r"^\s*(who|what|why|how|when|where|which|is|are|was|were|do|does|did)\b", re.IGNORECASE
)


def title_hook_score(title: str) -> tuple[float, dict[str, bool]]:
    """Score a title's clickability from 0..1 and return which signals fired."""
    text = str(title or "").strip()
    signals: dict[str, bool] = {name: False for name in _HOOK_REGEXES}
    if not text:
        return 0.0, signals

    score = 0.0
    for name, (weight, regexes) in _HOOK_REGEXES.items():
        if any(regex.search(text) for regex in regexes):
            signals[name] = True
            score += weight

    # Small bonuses: exclamation marks and words written IN ALL CAPS.
    if "!" in text:
        score += 0.05
    all_caps_words = [w for w in re.findall(r"[A-Za-z]{3,}", text) if w.isupper()]
    if all_caps_words and not _QUESTION_START_RE.match(text):
        score += 0.05

    return round(min(1.0, score), 4), signals


def duration_fit_score(duration_sec: float) -> float:
    """How suitable a source duration is for cutting short-form clips (0..1)."""
    d = float(duration_sec or 0.0)
    if d <= 0:
        return 0.0
    if d <= 60:  # already a Short — not useful as a long-form source
        return 0.10
    if d < 120:
        return 0.65
    if d <= 900:  # 2–15 minutes: ideal
        return 1.0
    if d <= 1200:
        return 0.75
    if d <= 1800:
        return 0.40
    return 0.15


def velocity_score(views_per_hour: float) -> float:
    """Log-scaled views-per-hour score in 0..1."""
    vph = max(0.0, float(views_per_hour or 0.0))
    return round(min(1.0, math.log1p(vph) / math.log1p(_VELOCITY_REFERENCE_VPH)), 4)


def engagement_score(view_count: int, like_count: int, comment_count: int) -> float:
    """Engagement in 0..1 from like/view (70%) and comment/view (30%) rates."""
    views = float(view_count or 0)
    if views <= 0:
        return 0.0
    like_rate = max(0.0, float(like_count or 0)) / views
    comment_rate = max(0.0, float(comment_count or 0)) / views
    like_part = min(1.0, like_rate / _LIKE_RATE_SATURATION)
    comment_part = min(1.0, comment_rate / _COMMENT_RATE_SATURATION)
    return round(0.7 * like_part + 0.3 * comment_part, 4)


# ---------------------------------------------------------------------------
# Candidate model
# ---------------------------------------------------------------------------
@dataclass
class Candidate:
    video_id: str
    title: str = ""
    channel_id: str = ""
    channel_title: str = ""
    published_at: str = ""
    duration_sec: float = 0.0
    view_count: int = 0
    like_count: int = 0
    comment_count: int = 0
    license: str = "youtube"
    privacy_status: str = "public"
    upload_status: str = "processed"
    live_broadcast_content: str = "none"
    age_restricted: bool = False
    embeddable: bool = True
    description: str = ""
    tags: list[str] = field(default_factory=list)
    category_id: str = ""
    thumbnail_url: str = ""

    # computed scores
    age_hours: float = 0.0
    views_per_hour: float = 0.0
    velocity_score: float = 0.0
    engagement_score: float = 0.0
    title_score: float = 0.0
    title_signals: dict[str, bool] = field(default_factory=dict)
    duration_score: float = 0.0
    viral_score: float = 0.0

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["url"] = self.url
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Candidate":
        known = {f.name for f in fields(cls)}
        clean = {k: v for k, v in dict(data).items() if k in known}
        if "title_signals" in clean and not isinstance(clean["title_signals"], dict):
            clean["title_signals"] = {}
        return cls(**clean)


def _to_int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def candidate_from_api_item(item: Mapping[str, Any]) -> Candidate:
    """Convert a YouTube `videos.list` item into a Candidate (without scoring)."""
    snippet = item.get("snippet") or {}
    content = item.get("contentDetails") or {}
    statistics = item.get("statistics") or {}
    status = item.get("status") or {}

    duration_raw = content.get("duration") or ""
    try:
        duration_sec = utils.parse_iso8601_duration(duration_raw) if duration_raw else 0.0
    except ValueError:
        duration_sec = 0.0

    content_rating = content.get("contentRating") or {}
    age_restricted = str(content_rating.get("ytRating") or "").lower() == "ytagerestricted"

    thumbnails = snippet.get("thumbnails") or {}
    thumbnail_url = ""
    for size in ("high", "medium", "default"):
        entry = thumbnails.get(size) or {}
        if entry.get("url"):
            thumbnail_url = str(entry["url"])
            break

    title = str(snippet.get("title") or "").strip()
    description = str(snippet.get("description") or "")
    if len(description) > 800:
        description = description[:800]

    return Candidate(
        video_id=str(item.get("id") or "").strip(),
        title=title,
        channel_id=str(snippet.get("channelId") or "").strip(),
        channel_title=str(snippet.get("channelTitle") or "").strip(),
        published_at=str(snippet.get("publishedAt") or "").strip(),
        duration_sec=float(duration_sec),
        view_count=_to_int(statistics.get("viewCount")),
        like_count=_to_int(statistics.get("likeCount")),
        comment_count=_to_int(statistics.get("commentCount")),
        license=str(status.get("license") or "youtube").strip() or "youtube",
        privacy_status=str(status.get("privacyStatus") or "public").strip().lower() or "public",
        upload_status=str(status.get("uploadStatus") or "processed").strip().lower() or "processed",
        live_broadcast_content=str(snippet.get("liveBroadcastContent") or "none").strip().lower(),
        age_restricted=age_restricted,
        embeddable=bool(status.get("embeddable", True)),
        description=description,
        tags=[str(t) for t in (snippet.get("tags") or []) if str(t).strip()],
        category_id=str(snippet.get("categoryId") or ""),
        thumbnail_url=thumbnail_url,
    )


def score_candidate(candidate: Candidate, now: datetime | None = None) -> Candidate:
    """Compute and attach all scores (mutates and returns the candidate)."""
    now = now or utils.utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    age_hours = 24.0  # neutral fallback when publishedAt is missing/invalid
    if candidate.published_at:
        try:
            published = utils.parse_iso8601_datetime(candidate.published_at)
            age_hours = max(1.0, (now - published).total_seconds() / 3600.0)
        except ValueError:
            age_hours = 24.0

    views_per_hour = max(0, candidate.view_count) / age_hours
    title_score, signals = title_hook_score(candidate.title)
    duration_score = duration_fit_score(candidate.duration_sec)
    engagement = engagement_score(
        candidate.view_count, candidate.like_count, candidate.comment_count
    )
    velocity = velocity_score(views_per_hour)

    viral = 100.0 * (
        WEIGHT_VELOCITY * velocity
        + WEIGHT_ENGAGEMENT * engagement
        + WEIGHT_TITLE * title_score
        + WEIGHT_DURATION * duration_score
    )

    candidate.age_hours = round(age_hours, 4)
    candidate.views_per_hour = round(views_per_hour, 4)
    candidate.velocity_score = velocity
    candidate.engagement_score = engagement
    candidate.title_score = title_score
    candidate.title_signals = signals
    candidate.duration_score = duration_score
    candidate.viral_score = round(viral, 2)
    return candidate


def rejection_reason(
    candidate: Candidate,
    *,
    min_duration: float = 60.0,
    max_duration: float = 1200.0,
    include_shorts: bool = False,
) -> str | None:
    """Return why a candidate is filtered out, or None if it is acceptable."""
    if not candidate.video_id:
        return "missing video id"
    if candidate.live_broadcast_content in {"live", "upcoming"}:
        return f"live or upcoming stream ({candidate.live_broadcast_content})"
    if candidate.privacy_status and candidate.privacy_status != "public":
        return f"not public (privacyStatus={candidate.privacy_status})"
    if candidate.upload_status in {"failed", "rejected", "deleted"}:
        return f"upload status is {candidate.upload_status}"
    if candidate.age_restricted:
        return "age-restricted video"
    if candidate.duration_sec <= 0:
        return "unknown duration"

    duration = candidate.duration_sec
    if duration <= 60.0:
        if include_shorts:
            return None if duration >= 5.0 else "too short (<5s)"
        return "Shorts (<=60s) filtered out; set INCLUDE_SHORTS=true to include"
    if duration < min_duration:
        return f"too short ({duration:.0f}s < {min_duration:.0f}s)"
    if duration > max_duration:
        return f"too long ({duration:.0f}s > {max_duration:.0f}s)"
    return None


def rank_api_items(
    items: Iterable[Mapping[str, Any]],
    *,
    min_duration: float = 60.0,
    max_duration: float = 1200.0,
    include_shorts: bool = False,
    now: datetime | None = None,
) -> tuple[list[Candidate], list[dict[str, str]]]:
    """Convert raw API items to scored, filtered, ranked candidates."""
    now = now or utils.utcnow()
    candidates: list[Candidate] = []
    skipped: list[dict[str, str]] = []

    for item in items:
        try:
            candidate = candidate_from_api_item(item)
        except Exception as exc:
            skipped.append(
                {
                    "video_id": str((item or {}).get("id") or ""),
                    "title": "",
                    "reason": f"could not parse metadata: {exc}",
                }
            )
            continue
        reason = rejection_reason(
            candidate,
            min_duration=min_duration,
            max_duration=max_duration,
            include_shorts=include_shorts,
        )
        if reason:
            skipped.append(
                {
                    "video_id": candidate.video_id,
                    "title": candidate.title,
                    "reason": reason,
                }
            )
            continue
        score_candidate(candidate, now=now)
        candidates.append(candidate)

    candidates.sort(key=lambda c: (-c.viral_score, -c.views_per_hour, c.video_id))
    return candidates, skipped


def _published_after_rfc3339(
    published_after: str | datetime | timedelta | None,
    now: datetime,
) -> str | None:
    if published_after in (None, ""):
        return None
    if isinstance(published_after, datetime):
        dt = published_after
    elif isinstance(published_after, timedelta):
        dt = now - published_after
    else:
        text = str(published_after).strip()
        try:
            dt = now - utils.parse_duration_offset(text)
        except ValueError:
            try:
                dt = utils.parse_iso8601_datetime(text)
            except ValueError as exc:
                raise ValueError(
                    f"invalid published-after value {published_after!r}; "
                    "use offsets like 7d/24h or an ISO timestamp"
                ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_license_filter(
    settings: Settings,
    *,
    explicit: str | None = None,
    user_confirmed: bool = False,
) -> str:
    """Pick the YouTube search license filter ("any" | "creativeCommon" | "youtube").

    Precedence:
      1. explicit value (CLI --license)
      2. SEARCH_LICENSE from settings
      3. auto: "any" when the user confirmed rights or has allowlisted
         channels; otherwise "creativeCommon" when ALLOW_CREATIVE_COMMONS is
         enabled (the default). Standard-license videos are blocked by the
         rights gate anyway, so searching only Creative Commons content is
         what actually yields permitted, clippable candidates.
    """
    value = normalize_license_filter(explicit) or normalize_license_filter(
        getattr(settings, "search_license", "")
    )
    if not value:
        if user_confirmed or getattr(settings, "allowed_channel_ids", frozenset()):
            value = "any"
        elif bool(getattr(settings, "allow_creative_commons", True)):
            value = "creativeCommon"
        else:
            value = "any"
    if value not in LICENSE_FILTERS:  # pragma: no cover - normalize guarantees this
        raise ValueError(f"unsupported license filter: {value!r}")
    return value


def resolve_duration_filter(
    settings: Settings,
    *,
    explicit: str | None = None,
    min_duration: float = 60.0,
    max_duration: float | None = None,
    include_shorts: bool = False,
) -> str:
    """Pick the YouTube search duration filter ("any" | "short" | "medium" | "long").

    Precedence:
      1. explicit value (CLI --video-duration)
      2. SEARCH_DURATION from settings
      3. auto: match the duration window so the search itself only returns
         videos that can pass the duration filter — "medium" (4-20 min) for
         the default 60s-1200s window, "short" when the window is under
         4 minutes, "long" when it starts above 20 minutes, and "any" when
         Shorts are explicitly included or the window spans buckets.
    """
    value = normalize_duration_filter(explicit) or normalize_duration_filter(
        getattr(settings, "search_duration", "")
    )
    if value:
        return value
    max_d = (
        float(max_duration)
        if max_duration is not None
        else float(getattr(settings, "max_source_duration_sec", 1200))
    )
    min_d = float(min_duration or 0.0)
    if include_shorts:
        return "any"
    if max_d <= 240:
        return "short"
    if min_d > 1200:
        return "long"
    if max_d <= 1200:
        return "medium"
    return "any"


def discover_videos(
    query: str,
    client: Any,
    settings: Settings | None = None,
    *,
    max_videos: int = 20,
    published_after: str | datetime | timedelta | None = "30d",
    min_duration: float = 60.0,
    max_duration: float | None = None,
    order: str = "viewCount",
    include_shorts: bool | None = None,
    license_filter: str | None = None,
    duration_filter: str | None = None,
    now: datetime | None = None,
) -> tuple[list[Candidate], list[dict[str, str]]]:
    """Search YouTube and return (ranked_candidates, skipped).

    `client` needs `search_video_ids(query, max_results, published_after=...,
    order=..., video_license=..., video_duration=...)` and `get_videos(ids)`.
    YouTubeClient implements this; tests can pass a fake.

    `license_filter` is passed to the API's `videoLicense` parameter. When
    None, `resolve_license_filter(settings)` decides (Creative Commons by
    default).

    `duration_filter` is passed to the API's `videoDuration` parameter. When
    None, `resolve_duration_filter(settings, ...)` decides from the duration
    window (long-form "medium" 4-20 min by default).

    A slightly larger search pool (up to 2x, capped at 50 per API call) is
    fetched so filtering still leaves up to `max_videos` candidates.
    """
    settings = settings or Settings()
    now = now or utils.utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if order not in {"viewCount", "relevance", "date", "rating"}:
        raise ValueError(f"unsupported order: {order}")
    max_videos = max(1, int(max_videos))
    if max_duration is None:
        max_duration = float(settings.max_source_duration_sec)
    if include_shorts is None:
        include_shorts = settings.include_shorts
    license_filter = resolve_license_filter(settings, explicit=license_filter)
    duration_filter = resolve_duration_filter(
        settings,
        explicit=duration_filter,
        min_duration=min_duration,
        max_duration=max_duration,
        include_shorts=bool(include_shorts),
    )

    published_after_rfc = _published_after_rfc3339(published_after, now)
    pool_size = min(50, max_videos * 2)

    video_ids = list(
        client.search_video_ids(
            query,
            max_results=pool_size,
            published_after=published_after_rfc,
            order=order,
            video_license=license_filter,
            video_duration=duration_filter,
        )
    )
    if not video_ids:
        utils.warn(f"no search results for query {query!r}")
        return [], []

    items = client.get_videos(video_ids)
    candidates, skipped = rank_api_items(
        items,
        min_duration=float(min_duration),
        max_duration=float(max_duration),
        include_shorts=bool(include_shorts),
        now=now,
    )
    for entry in skipped:
        label = entry.get("video_id") or "?"
        title = entry.get("title") or ""
        suffix = f" ({title[:60]})" if title else ""
        utils.info(f"Skipped {label}{suffix}: {entry['reason']}")

    return candidates[:max_videos], skipped


def discovery_payload(
    query: str,
    candidates: list[Candidate],
    skipped: list[dict[str, str]],
    *,
    params: Mapping[str, Any] | None = None,
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    """JSON document written to candidates.json."""
    generated_at = generated_at or utils.utcnow()
    return {
        "query": query,
        "generated_at": generated_at.astimezone(timezone.utc).isoformat(),
        "params": dict(params or {}),
        "count": len(candidates),
        "candidates": [c.to_dict() for c in candidates],
        "skipped": list(skipped),
    }


def save_candidates_file(path: str | Path, payload: Mapping[str, Any]) -> Path:
    return utils.write_json(path, dict(payload))


def load_candidates_file(path: str | Path) -> tuple[list[Candidate], dict[str, Any]]:
    """Load candidates.json (either the full payload or a bare candidate list)."""
    data = utils.read_json(path)
    if isinstance(data, list):
        return [Candidate.from_dict(item) for item in data], {}
    if isinstance(data, Mapping):
        raw = data.get("candidates") or []
        meta = {k: v for k, v in data.items() if k != "candidates"}
        return [Candidate.from_dict(item) for item in raw], meta
    raise ValueError(f"unrecognised candidates file format: {path}")
