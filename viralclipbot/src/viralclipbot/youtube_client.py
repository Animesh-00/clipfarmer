"""Thin, quota-aware wrapper around the official YouTube Data API v3.

Only two endpoints are used (both free within the default 10,000 units/day):
  - search.list  (100 units per call)
  - videos.list  (1 unit per call, up to 50 ids at once)

Responses are cached on disk for CACHE_TTL_HOURS. Transient server errors are
retried with exponential backoff; quota and rate-limit errors are raised
immediately and never worked around.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, Iterable

from . import utils
from .config import Settings, normalize_duration_filter, normalize_license_filter


class YouTubeError(RuntimeError):
    """Generic YouTube Data API failure."""


class MissingApiKeyError(YouTubeError):
    """YOUTUBE_API_KEY is not configured."""


class QuotaExceededError(YouTubeError):
    """Daily API quota is exhausted. Wait for the quota to reset."""


_TRANSIENT_STATUSES = {429, 500, 502, 503, 504}
_MAX_IDS_PER_VIDEOS_CALL = 50
_MAX_SEARCH_PAGE = 50


class YouTubeClient:
    """API v3 client with disk cache and respectful retry behaviour."""

    def __init__(
        self,
        api_key: str,
        cache_dir: str | Path,
        *,
        cache_ttl_hours: float = 24.0,
        max_retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.cache_dir = Path(cache_dir)
        self.cache_ttl_sec = max(0.0, float(cache_ttl_hours)) * 3600.0
        self.max_retries = max(1, int(max_retries))
        self._sleep = sleep
        self._service: Any = None

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> "YouTubeClient":
        return cls(
            settings.youtube_api_key,
            settings.cache_dir,
            cache_ttl_hours=settings.cache_ttl_hours,
            sleep=sleep,
        )

    # ------------------------------------------------------------------
    # Service
    # ------------------------------------------------------------------
    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service
        if not self.api_key:
            raise MissingApiKeyError(
                "YOUTUBE_API_KEY is not set. Create a free API key in Google Cloud "
                "(enable 'YouTube Data API v3') and put it in your .env file."
            )
        try:
            from googleapiclient.discovery import build  # lazy import
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise YouTubeError(
                "google-api-python-client is not installed. Run: pip install -r requirements.txt"
            ) from exc
        self._service = build(
            "youtube",
            "v3",
            developerKey=self.api_key,
            cache_discovery=False,
        )
        return self._service

    # ------------------------------------------------------------------
    # Cache
    # ------------------------------------------------------------------
    def _cache_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def _cache_get(self, key: str) -> Any | None:
        if self.cache_ttl_sec <= 0:
            return None
        path = self._cache_path(key)
        try:
            if not path.exists():
                return None
            age = time.time() - path.stat().st_mtime
            if age > self.cache_ttl_sec:
                return None
            return utils.read_json(path)
        except Exception:
            return None

    def _cache_set(self, key: str, value: Any) -> None:
        if self.cache_ttl_sec <= 0:
            return
        try:
            utils.write_json(self._cache_path(key), value)
        except Exception as exc:  # pragma: no cover - cache must never break the run
            utils.warn(f"could not write API cache: {exc}")

    # ------------------------------------------------------------------
    # Low-level request with retry + error classification
    # ------------------------------------------------------------------
    @staticmethod
    def _http_status(exc: BaseException) -> int | None:
        resp = getattr(exc, "resp", None)
        status = getattr(resp, "status", None)
        if status is None:
            status = getattr(exc, "status_code", None)
        try:
            return int(status)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _error_body(exc: BaseException) -> str:
        content = getattr(exc, "content", None)
        if isinstance(content, bytes):
            try:
                return content.decode("utf-8", errors="replace")
            except Exception:
                return ""
        if isinstance(content, str):
            return content
        return str(exc)

    def _request(self, resource: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Execute one API call with retry on transient errors only.

        Works with googleapiclient's HttpError as well as any exception exposing
        an HTTP status (`resp.status` or `status_code`) and body (`content`).
        """
        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                service = self._get_service()
                request = getattr(getattr(service, resource)(), method)(**params)
                return request.execute()
            except Exception as exc:
                status = self._http_status(exc)
                body = self._error_body(exc)
                lowered = body.lower()

                if "quotaexceeded" in lowered or "dailylimitexceeded" in lowered:
                    raise QuotaExceededError(
                        "YouTube Data API quota exceeded for today (HTTP "
                        f"{status}). The free daily quota resets at midnight Pacific Time. "
                        "Cached results are still usable; try again later."
                    ) from exc
                if "ratelimitexceeded" in lowered or "userratelimitexceeded" in lowered:
                    raise YouTubeError(
                        f"YouTube Data API rate limit hit (HTTP {status}). Not retrying; wait a bit."
                    ) from exc
                if status in _TRANSIENT_STATUSES:
                    if attempt < self.max_retries - 1:
                        delay = min(30.0, 1.5 * (2 ** attempt))
                        utils.warn(
                            f"YouTube API transient error (HTTP {status}); retrying in "
                            f"{delay:.1f}s ({attempt + 1}/{self.max_retries})"
                        )
                        self._sleep(delay)
                        last_error = YouTubeError(f"YouTube API error ({status}): {body[:300]}")
                        continue
                    raise YouTubeError(f"YouTube API error ({status}): {body[:300]}") from exc
                if status is not None:
                    raise YouTubeError(f"YouTube API error ({status}): {body[:300]}") from exc

                # Non-HTTP failures (config, transport, JSON...). Config errors
                # and explicit YouTubeErrors are not retried.
                if isinstance(exc, (MissingApiKeyError, QuotaExceededError, YouTubeError)):
                    raise
                if attempt < self.max_retries - 1:
                    delay = min(30.0, 1.5 * (2 ** attempt))
                    utils.warn(
                        f"YouTube API request failed ({exc}); retrying in {delay:.1f}s "
                        f"({attempt + 1}/{self.max_retries})"
                    )
                    self._sleep(delay)
                    last_error = exc
                    continue
                raise YouTubeError(f"YouTube API request failed: {exc}") from exc
        raise YouTubeError(f"YouTube API request failed: {last_error}")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def search_video_ids(
        self,
        query: str,
        max_results: int = 20,
        *,
        published_after: str | None = None,
        order: str = "viewCount",
        video_license: str | None = None,
        video_duration: str | None = None,
    ) -> list[str]:
        """Search YouTube and return up to `max_results` video ids.

        `published_after` is an RFC3339 timestamp (already computed from offsets).
        `video_license` uses the official search.list `videoLicense` filter:
        "creativeCommon", "youtube", or "any"/None for an unfiltered search.
        `video_duration` uses the official search.list `videoDuration` filter:
        "short" (<4 min), "medium" (4-20 min), "long" (>20 min), or "any"/None.
        """
        if not query or not query.strip():
            raise ValueError("query must not be empty")
        if order not in {"viewCount", "relevance", "date", "rating"}:
            raise ValueError(f"unsupported order: {order}")
        video_license = normalize_license_filter(video_license)
        video_duration = normalize_duration_filter(video_duration)
        max_results = max(1, int(max_results))
        key = utils.sha256_key(
            "search",
            query.strip().lower(),
            max_results,
            published_after or "",
            order,
            video_license,
            video_duration,
        )
        cached = self._cache_get(key)
        if isinstance(cached, list):
            utils.info(f"search cache hit for {query!r} ({len(cached)} ids)")
            return [str(x) for x in cached][:max_results]

        ids: list[str] = []
        seen: set[str] = set()
        page_token: str | None = None
        while len(ids) < max_results:
            params: dict[str, Any] = {
                "part": "id",
                "q": query,
                "type": "video",
                "order": order,
                "maxResults": min(_MAX_SEARCH_PAGE, max_results - len(ids)),
            }
            if published_after:
                params["publishedAfter"] = published_after
            if video_license not in ("", "any"):
                params["videoLicense"] = video_license
            if video_duration not in ("", "any"):
                params["videoDuration"] = video_duration
            if page_token:
                params["pageToken"] = page_token
            response = self._request("search", "list", params)
            for item in response.get("items", []) or []:
                video_id = ((item.get("id") or {}).get("videoId") or "").strip()
                if video_id and video_id not in seen:
                    seen.add(video_id)
                    ids.append(video_id)
                    if len(ids) >= max_results:
                        break
            page_token = response.get("nextPageToken")
            if not page_token:
                break

        self._cache_set(key, ids)
        return ids

    def get_videos(self, video_ids: Iterable[str]) -> list[dict[str, Any]]:
        """Fetch full metadata for video ids (chunks of 50, cached per chunk)."""
        unique_ids: list[str] = []
        seen: set[str] = set()
        for vid in video_ids:
            vid = str(vid).strip()
            if vid and vid not in seen:
                seen.add(vid)
                unique_ids.append(vid)
        if not unique_ids:
            return []

        items: list[dict[str, Any]] = []
        for start in range(0, len(unique_ids), _MAX_IDS_PER_VIDEOS_CALL):
            chunk = unique_ids[start : start + _MAX_IDS_PER_VIDEOS_CALL]
            key = utils.sha256_key("videos", ",".join(sorted(chunk)))
            cached = self._cache_get(key)
            if isinstance(cached, list):
                items.extend(cached)
                continue
            response = self._request(
                "videos",
                "list",
                {
                    "part": "snippet,contentDetails,statistics,status",
                    "id": ",".join(chunk),
                    "maxResults": _MAX_IDS_PER_VIDEOS_CALL,
                },
            )
            chunk_items = list(response.get("items", []) or [])
            self._cache_set(key, chunk_items)
            items.extend(chunk_items)
        return items


# Convenience alias for callers that prefer the shorter name.
Client = YouTubeClient
