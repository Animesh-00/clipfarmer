"""Tests for discovery, viral scoring, and the YouTube API client (mocked)."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from viralclipbot import discovery
from viralclipbot.config import Settings
from viralclipbot.youtube_client import (
    MissingApiKeyError,
    QuotaExceededError,
    YouTubeClient,
    YouTubeError,
)

NOW = datetime(2027, 1, 2, 0, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------
def api_item(
    video_id,
    *,
    title="Why nobody tells you this secret",
    duration="PT5M",
    views=24000,
    likes=1200,
    comments=240,
    published="2027-01-01T00:00:00Z",
    license_name="youtube",
    privacy="public",
    upload="processed",
    live="none",
    age_restricted=False,
    channel_id="UC_channel",
    channel_title="Test Channel",
):
    content = {"duration": duration}
    if age_restricted:
        content["contentRating"] = {"ytRating": "ytAgeRestricted"}
    return {
        "id": video_id,
        "snippet": {
            "title": title,
            "channelId": channel_id,
            "channelTitle": channel_title,
            "publishedAt": published,
            "description": "A description",
            "thumbnails": {
                "default": {"url": "https://i.ytimg.com/vi/x/default.jpg"},
                "high": {"url": "https://i.ytimg.com/vi/x/hqdefault.jpg"},
            },
            "liveBroadcastContent": live,
            "tags": ["money", "tips"],
            "categoryId": "22",
        },
        "contentDetails": content,
        "statistics": {
            "viewCount": str(views),
            "likeCount": str(likes),
            "commentCount": str(comments),
        },
        "status": {
            "license": license_name,
            "privacyStatus": privacy,
            "uploadStatus": upload,
            "embeddable": True,
        },
    }


class FakeClient:
    """Stands in for YouTubeClient with canned API items."""

    def __init__(self, items, ids=None):
        self.items = items
        self.ids = ids if ids is not None else [item["id"] for item in items]
        self.search_calls = []
        self.videos_calls = []

    def search_video_ids(
        self,
        query,
        max_results=20,
        published_after=None,
        order="viewCount",
        video_license=None,
        video_duration=None,
    ):
        self.search_calls.append(
            {
                "query": query,
                "max_results": max_results,
                "published_after": published_after,
                "order": order,
                "video_license": video_license,
                "video_duration": video_duration,
            }
        )
        return list(self.ids[:max_results])

    def get_videos(self, video_ids):
        wanted = set(video_ids)
        self.videos_calls.append(list(video_ids))
        return [item for item in self.items if item["id"] in wanted]


# ---------------------------------------------------------------------------
# Metadata parsing
# ---------------------------------------------------------------------------
def test_candidate_from_api_item_maps_fields():
    cand = discovery.candidate_from_api_item(api_item("vid1", duration="PT1H2M3S"))
    assert cand.video_id == "vid1"
    assert cand.title == "Why nobody tells you this secret"
    assert cand.channel_id == "UC_channel"
    assert cand.channel_title == "Test Channel"
    assert cand.duration_sec == 3723.0
    assert cand.view_count == 24000
    assert cand.like_count == 1200
    assert cand.comment_count == 240
    assert cand.license == "youtube"
    assert cand.privacy_status == "public"
    assert cand.upload_status == "processed"
    assert cand.live_broadcast_content == "none"
    assert cand.age_restricted is False
    assert cand.thumbnail_url.endswith("hqdefault.jpg")
    assert cand.tags == ["money", "tips"]
    assert cand.url == "https://www.youtube.com/watch?v=vid1"


def test_candidate_from_api_item_detects_age_restriction_and_cc():
    item = api_item("vid2", age_restricted=True, license_name="creativeCommon")
    cand = discovery.candidate_from_api_item(item)
    assert cand.age_restricted is True
    assert cand.license == "creativeCommon"


def test_candidate_from_api_item_handles_missing_statistics():
    item = api_item("vid3")
    item["statistics"] = {}
    cand = discovery.candidate_from_api_item(item)
    assert cand.view_count == 0
    assert cand.like_count == 0
    assert cand.comment_count == 0


def test_candidate_roundtrip_dict():
    cand = discovery.score_candidate(discovery.candidate_from_api_item(api_item("vid1")), now=NOW)
    restored = discovery.Candidate.from_dict(cand.to_dict())
    assert restored == cand
    assert discovery.Candidate.from_dict({"video_id": "x", "url": "ignored", "extra": 1}).video_id == "x"


# ---------------------------------------------------------------------------
# Heuristics
# ---------------------------------------------------------------------------
def test_title_hook_score_detects_curiosity_and_question():
    score, signals = discovery.title_hook_score("Why nobody tells you this secret")
    assert signals["question"] is True
    assert signals["curiosity_gap"] is True
    assert signals["how_to"] is False
    assert score == pytest.approx(0.40)


def test_title_hook_score_detects_how_to_and_numbers():
    score, signals = discovery.title_hook_score("How to save money in 30 days")
    assert signals["how_to"] is True
    assert signals["number"] is True
    assert signals["question"] is True  # "How ..." also opens like a question
    assert score == pytest.approx(0.50)


def test_title_hook_score_plain_title_scores_zero():
    score, signals = discovery.title_hook_score("my random tuesday vlog")
    assert score == 0.0
    assert not any(signals.values())


def test_title_hook_score_caps_at_one():
    title = "How to win 10 vs 5 in 2027: Why SHOCKING secret truth exposed! you won't believe"
    score, signals = discovery.title_hook_score(title)
    assert score == 1.0
    assert all(signals.values())


def test_title_hook_score_empty():
    score, signals = discovery.title_hook_score("")
    assert score == 0.0
    assert not any(signals.values())


def test_duration_fit_score_ranges():
    assert discovery.duration_fit_score(0) == 0.0
    assert discovery.duration_fit_score(45) == pytest.approx(0.10)  # Short
    assert discovery.duration_fit_score(90) == pytest.approx(0.65)
    assert discovery.duration_fit_score(300) == pytest.approx(1.0)
    assert discovery.duration_fit_score(1000) == pytest.approx(0.75)
    assert discovery.duration_fit_score(1500) == pytest.approx(0.40)
    assert discovery.duration_fit_score(3600) == pytest.approx(0.15)


def test_velocity_and_engagement_are_bounded():
    assert discovery.velocity_score(0) == 0.0
    assert discovery.velocity_score(1000) == pytest.approx(0.6376, abs=1e-3)
    assert discovery.velocity_score(10_000_000) == 1.0
    assert discovery.engagement_score(0, 10, 5) == 0.0
    assert discovery.engagement_score(1000, 0, 0) == 0.0
    assert discovery.engagement_score(1000, 80, 10) == pytest.approx(1.0)
    assert discovery.engagement_score(1000, 40, 5) == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# Viral score
# ---------------------------------------------------------------------------
def test_score_candidate_math():
    cand = discovery.candidate_from_api_item(api_item("vid1", views=24000, likes=1200, comments=240))
    discovery.score_candidate(cand, now=NOW)
    assert cand.age_hours == 24.0
    assert cand.views_per_hour == pytest.approx(1000.0)
    assert cand.velocity_score == discovery.velocity_score(1000.0)
    assert cand.engagement_score == discovery.engagement_score(24000, 1200, 240)
    assert cand.title_score == discovery.title_hook_score(cand.title)[0]
    assert cand.duration_score == discovery.duration_fit_score(300.0)
    expected = 100.0 * (
        0.40 * cand.velocity_score
        + 0.20 * cand.engagement_score
        + 0.25 * cand.title_score
        + 0.15 * cand.duration_score
    )
    assert cand.viral_score == pytest.approx(round(expected, 2))
    assert 0.0 < cand.viral_score <= 100.0


def test_score_candidate_higher_views_rank_higher():
    low = discovery.score_candidate(
        discovery.candidate_from_api_item(api_item("low", views=1000)), now=NOW
    )
    high = discovery.score_candidate(
        discovery.candidate_from_api_item(api_item("high", views=500000)), now=NOW
    )
    assert high.viral_score > low.viral_score


def test_score_candidate_handles_bad_published_at():
    cand = discovery.candidate_from_api_item(api_item("bad", published="not-a-date"))
    discovery.score_candidate(cand, now=NOW)
    assert cand.age_hours == 24.0
    assert cand.views_per_hour == pytest.approx(cand.view_count / 24.0)


# ---------------------------------------------------------------------------
# Filtering and ranking
# ---------------------------------------------------------------------------
def test_rejection_reason_filters():
    def cand(**kwargs):
        return discovery.candidate_from_api_item(api_item("x", **kwargs))

    assert "Shorts" in discovery.rejection_reason(cand(duration="PT45S"), include_shorts=False)
    assert discovery.rejection_reason(cand(duration="PT45S"), include_shorts=True) is None
    assert "too short" in discovery.rejection_reason(cand(duration="PT3S"), include_shorts=True)
    assert "too short" in discovery.rejection_reason(cand(duration="PT90S"), min_duration=120)
    assert "too long" in discovery.rejection_reason(cand(duration="PT25M"), max_duration=1200)
    assert "live" in discovery.rejection_reason(cand(live="live"))
    assert "live" in discovery.rejection_reason(cand(live="upcoming"))
    assert "not public" in discovery.rejection_reason(cand(privacy="private"))
    assert "upload status" in discovery.rejection_reason(cand(upload="failed"))
    assert "age-restricted" in discovery.rejection_reason(cand(age_restricted=True))
    assert discovery.rejection_reason(cand(duration="PT5M", privacy="unlisted")) is not None
    assert discovery.rejection_reason(cand(duration="PT5M")) is None


def test_rank_api_items_filters_and_sorts():
    items = [
        api_item("good_low", views=12000),
        api_item("shorts", duration="PT40S"),
        api_item("live", live="live"),
        api_item("private", privacy="private"),
        api_item("too_long", duration="PT40M"),
        api_item("age", age_restricted=True),
        api_item("good_high", views=480000, title="SHOCKING secret exposed!"),
    ]
    candidates, skipped = discovery.rank_api_items(
        items, min_duration=60, max_duration=1200, now=NOW
    )
    ids = [c.video_id for c in candidates]
    assert ids == ["good_high", "good_low"]
    assert candidates[0].viral_score > candidates[1].viral_score
    skipped_ids = {entry["video_id"] for entry in skipped}
    assert skipped_ids == {"shorts", "live", "private", "too_long", "age"}
    for entry in skipped:
        assert entry["reason"]


def test_rank_api_items_includes_shorts_when_enabled():
    items = [api_item("shorts", duration="PT40S"), api_item("normal", duration="PT5M")]
    candidates, skipped = discovery.rank_api_items(items, include_shorts=True, now=NOW)
    assert {c.video_id for c in candidates} == {"shorts", "normal"}


# ---------------------------------------------------------------------------
# discover_videos
# ---------------------------------------------------------------------------
def test_discover_videos_end_to_end_with_fake_client():
    items = [
        api_item("good_new", views=240000, title="Why nobody tells you this secret"),
        api_item("good_old", views=10000, published="2026-12-01T00:00:00Z"),
        api_item("short1", duration="PT30S"),
        api_item("live1", live="live"),
        api_item("long1", duration="PT30M"),
    ]
    client = FakeClient(items)
    settings = Settings(max_source_duration_sec=1200)
    candidates, skipped = discovery.discover_videos(
        "money tips",
        client,
        settings,
        max_videos=3,
        published_after="30d",
        min_duration=60,
        max_duration=1200,
        order="viewCount",
        now=NOW,
    )
    assert [c.video_id for c in candidates] == ["good_new", "good_old"]
    assert len(client.search_calls) == 1
    call = client.search_calls[0]
    assert call["query"] == "money tips"
    assert call["max_results"] == 6  # 2x pool, capped at 50
    assert call["order"] == "viewCount"
    expected_after = (NOW - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert call["published_after"] == expected_after
    assert client.videos_calls == [["good_new", "good_old", "short1", "live1", "long1"]]
    skipped_ids = {s["video_id"] for s in skipped}
    assert skipped_ids == {"short1", "live1", "long1"}


def test_discover_videos_published_after_none_and_empty_results():
    client = FakeClient([])
    candidates, skipped = discovery.discover_videos(
        "nothing", client, Settings(), max_videos=5, published_after=None, now=NOW
    )
    assert candidates == [] and skipped == []
    assert client.search_calls[0]["published_after"] is None
    assert client.videos_calls == []


def test_discover_videos_rejects_bad_published_after():
    client = FakeClient([])
    with pytest.raises(ValueError):
        discovery.discover_videos("q", client, Settings(), published_after="last tuesday", now=NOW)
    with pytest.raises(ValueError):
        discovery.discover_videos("q", client, Settings(), order="bogus", now=NOW)


def test_discover_videos_accepts_absolute_timestamp():
    client = FakeClient([])
    discovery.discover_videos(
        "q", client, Settings(), published_after="2026-12-01T00:00:00Z", now=NOW
    )
    assert client.search_calls[0]["published_after"] == "2026-12-01T00:00:00Z"


def test_discover_videos_defaults_to_creative_commons_license_filter():
    client = FakeClient([])
    discovery.discover_videos("money", client, Settings(), max_videos=5, now=NOW)
    assert client.search_calls[0]["video_license"] == "creativeCommon"


def test_discover_videos_license_filter_with_allowlist_and_override():
    client = FakeClient([])
    discovery.discover_videos(
        "money",
        client,
        Settings(allowed_channel_ids=frozenset({"UC_own"})),
        max_videos=5,
        now=NOW,
    )
    assert client.search_calls[0]["video_license"] == "any"

    client = FakeClient([])
    discovery.discover_videos(
        "money", client, Settings(), max_videos=5, license_filter="any", now=NOW
    )
    assert client.search_calls[0]["video_license"] == "any"


def test_resolve_license_filter_precedence():
    assert discovery.resolve_license_filter(Settings()) == "creativeCommon"
    assert discovery.resolve_license_filter(Settings(), explicit="any") == "any"
    assert discovery.resolve_license_filter(Settings(search_license="youtube")) == "youtube"
    assert (
        discovery.resolve_license_filter(Settings(search_license="youtube"), explicit="cc")
        == "creativeCommon"
    )
    assert discovery.resolve_license_filter(Settings(allowed_channel_ids=frozenset({"UC_x"}))) == "any"
    assert discovery.resolve_license_filter(Settings(allow_creative_commons=False)) == "any"
    assert discovery.resolve_license_filter(Settings(), user_confirmed=True) == "any"
    with pytest.raises(ValueError):
        discovery.resolve_license_filter(Settings(), explicit="bogus")


def test_discover_videos_defaults_to_medium_duration_filter():
    client = FakeClient([])
    discovery.discover_videos("money", client, Settings(), max_videos=5, now=NOW)
    assert client.search_calls[0]["video_duration"] == "medium"


def test_discover_videos_duration_filter_override_and_settings():
    client = FakeClient([])
    discovery.discover_videos(
        "money", client, Settings(), max_videos=5, duration_filter="long", now=NOW
    )
    assert client.search_calls[0]["video_duration"] == "long"

    client = FakeClient([])
    discovery.discover_videos(
        "money", client, Settings(search_duration="any"), max_videos=5, now=NOW
    )
    assert client.search_calls[0]["video_duration"] == "any"

    client = FakeClient([])
    discovery.discover_videos(
        "money", client, Settings(), max_videos=5, include_shorts=True, now=NOW
    )
    assert client.search_calls[0]["video_duration"] == "any"


def test_resolve_duration_filter_auto_and_precedence():
    assert discovery.resolve_duration_filter(Settings()) == "medium"
    assert discovery.resolve_duration_filter(Settings(), explicit="long") == "long"
    assert discovery.resolve_duration_filter(Settings(), explicit="any") == "any"
    assert discovery.resolve_duration_filter(Settings(search_duration="short")) == "short"
    assert (
        discovery.resolve_duration_filter(Settings(search_duration="short"), explicit="long")
        == "long"
    )
    assert discovery.resolve_duration_filter(Settings(), include_shorts=True) == "any"
    assert discovery.resolve_duration_filter(Settings(), min_duration=60, max_duration=200) == "short"
    assert discovery.resolve_duration_filter(Settings(), min_duration=1300, max_duration=3600) == "long"
    assert discovery.resolve_duration_filter(Settings(), min_duration=60, max_duration=3600) == "any"
    with pytest.raises(ValueError):
        discovery.resolve_duration_filter(Settings(), explicit="bogus")


# ---------------------------------------------------------------------------
# Payload save/load
# ---------------------------------------------------------------------------
def test_payload_roundtrip(tmp_path):
    items = [
        api_item("good_new", views=240000),
        api_item("good_old", views=10000, published="2026-12-01T00:00:00Z"),
    ]
    client = FakeClient(items)
    candidates, skipped = discovery.discover_videos(
        "money", client, Settings(), max_videos=10, published_after="30d", now=NOW
    )
    payload = discovery.discovery_payload(
        "money", candidates, skipped, params={"max_videos": 10}, generated_at=NOW
    )
    path = discovery.save_candidates_file(tmp_path / "candidates.json", payload)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["query"] == "money"
    assert data["count"] == len(candidates)
    assert data["candidates"][0]["video_id"] == "good_new"
    assert "viral_score" in data["candidates"][0]
    assert "url" in data["candidates"][0]

    loaded, meta = discovery.load_candidates_file(path)
    assert [c.video_id for c in loaded] == [c.video_id for c in candidates]
    assert meta["query"] == "money"
    assert loaded[0].viral_score == candidates[0].viral_score


def test_load_candidates_accepts_bare_list(tmp_path):
    path = tmp_path / "bare.json"
    path.write_text(json.dumps([{"video_id": "a", "title": "A"}]), encoding="utf-8")
    loaded, meta = discovery.load_candidates_file(path)
    assert len(loaded) == 1 and loaded[0].video_id == "a"
    assert meta == {}


# ---------------------------------------------------------------------------
# YouTubeClient (mocked service)
# ---------------------------------------------------------------------------
class FakeRequest:
    def __init__(self, handler, params):
        self._handler = handler
        self._params = params

    def execute(self):
        return self._handler(**self._params)


class FakeResource:
    def __init__(self, handler):
        self._handler = handler

    def list(self, **params):
        return FakeRequest(self._handler, params)


class FakeService:
    def __init__(self, search_handler=None, videos_handler=None):
        self.search_handler = search_handler or (lambda **p: {"items": []})
        self.videos_handler = videos_handler or (lambda **p: {"items": []})
        self.search_resources = 0
        self.videos_resources = 0

    def search(self):
        self.search_resources += 1
        return FakeResource(self.search_handler)

    def videos(self):
        self.videos_resources += 1
        return FakeResource(self.videos_handler)


class FakeHttpError(Exception):
    def __init__(self, status, reason):
        self.resp = SimpleNamespace(status=status)
        self.content = json.dumps({"error": {"errors": [{"reason": reason}]}}).encode("utf-8")
        super().__init__(reason)


def make_client(tmp_path, service, **kwargs):
    sleeps = []
    client = YouTubeClient(
        "test-key", tmp_path, cache_ttl_hours=24.0, sleep=sleeps.append, **kwargs
    )
    client._service = service
    return client, sleeps


def test_client_requires_api_key_without_cache(tmp_path):
    client = YouTubeClient("", tmp_path)
    with pytest.raises(MissingApiKeyError):
        client.search_video_ids("money", max_results=5)


def test_client_search_paginates_and_caches(tmp_path):
    pages = [
        {"items": [{"id": {"videoId": "a"}}, {"id": {"videoId": "b"}}], "nextPageToken": "p2"},
        {"items": [{"id": {"videoId": "b"}}, {"id": {"videoId": "c"}}]},
    ]
    calls = {"n": 0}

    def handler(**params):
        page = pages[calls["n"] % len(pages)]
        calls["n"] += 1
        assert params["part"] == "id"
        assert params["type"] == "video"
        assert params["order"] in {"viewCount", "relevance"}
        return page

    service = FakeService(search_handler=handler)
    client, _ = make_client(tmp_path, service)

    ids = client.search_video_ids("money", max_results=5, order="viewCount")
    assert ids == ["a", "b", "c"]
    assert calls["n"] == 2
    assert service.search_resources == 2

    # Second call is served from the disk cache (no API call).
    ids_again = client.search_video_ids("money", max_results=5, order="viewCount")
    assert ids_again == ["a", "b", "c"]
    assert calls["n"] == 2

    # A different order is a different cache key.
    client.search_video_ids("money", max_results=5, order="relevance")
    assert calls["n"] == 4


def test_client_search_passes_published_after(tmp_path):
    seen = {}

    def handler(**params):
        seen.update(params)
        return {"items": [{"id": {"videoId": "a"}}]}

    client, _ = make_client(tmp_path, FakeService(search_handler=handler))
    client.search_video_ids(
        "money", max_results=10, published_after="2027-01-01T00:00:00Z", order="relevance"
    )
    assert seen["publishedAfter"] == "2027-01-01T00:00:00Z"
    assert seen["q"] == "money"
    assert seen["maxResults"] == 10


def test_client_search_license_filter_param_and_cache_key(tmp_path):
    seen = []

    def handler(**params):
        seen.append(dict(params))
        return {"items": [{"id": {"videoId": "cc1"}}]}

    client, _ = make_client(tmp_path, FakeService(search_handler=handler))
    assert client.search_video_ids("money", max_results=2, video_license="creativeCommon") == ["cc1"]
    assert seen[0]["videoLicense"] == "creativeCommon"

    # Same license -> disk cache hit, no new API call.
    assert client.search_video_ids("money", max_results=2, video_license="creativeCommon") == ["cc1"]
    assert len(seen) == 1

    # A different license is a different cache key and drops the API filter.
    client.search_video_ids("money", max_results=2, video_license="any")
    assert len(seen) == 2
    assert "videoLicense" not in seen[1]

    with pytest.raises(ValueError):
        client.search_video_ids("money", max_results=2, video_license="bogus")


def test_client_search_duration_filter_param_and_cache_key(tmp_path):
    seen = []

    def handler(**params):
        seen.append(dict(params))
        return {"items": [{"id": {"videoId": "m1"}}]}

    client, _ = make_client(tmp_path, FakeService(search_handler=handler))
    assert client.search_video_ids("money", max_results=2, video_duration="medium") == ["m1"]
    assert seen[0]["videoDuration"] == "medium"

    # Same duration -> disk cache hit, no new API call.
    assert client.search_video_ids("money", max_results=2, video_duration="medium") == ["m1"]
    assert len(seen) == 1

    # A different duration is a different cache key and sends its own filter.
    client.search_video_ids("money", max_results=2, video_duration="long")
    assert len(seen) == 2
    assert seen[1]["videoDuration"] == "long"

    # "any" drops the API filter.
    client.search_video_ids("money", max_results=2, video_duration="any")
    assert len(seen) == 3
    assert "videoDuration" not in seen[2]

    with pytest.raises(ValueError):
        client.search_video_ids("money", max_results=2, video_duration="bogus")


def test_client_get_videos_chunks_and_caches(tmp_path):
    requested = []

    def handler(**params):
        ids = params["id"].split(",")
        requested.append(ids)
        return {"items": [{"id": vid} for vid in ids]}

    client, _ = make_client(tmp_path, FakeService(videos_handler=handler))
    ids = [f"v{i}" for i in range(120)]
    items = client.get_videos(ids + ["v0", ""])  # duplicates/empties are dropped
    assert len(items) == 120
    assert [len(chunk) for chunk in requested] == [50, 50, 20]
    assert all(len(chunk) <= 50 for chunk in requested)

    # Cached on the second call.
    client.get_videos(ids)
    assert len(requested) == 3


def test_client_retries_transient_http_errors_with_backoff(tmp_path):
    attempts = {"n": 0}

    def handler(**params):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise FakeHttpError(503, "backendError")
        return {"items": [{"id": {"videoId": "ok"}}]}

    client, sleeps = make_client(tmp_path, FakeService(search_handler=handler))
    ids = client.search_video_ids("money", max_results=3)
    assert ids == ["ok"]
    assert attempts["n"] == 2
    assert sleeps == [1.5]


def test_client_quota_errors_are_not_retried(tmp_path):
    attempts = {"n": 0}

    def handler(**params):
        attempts["n"] += 1
        raise FakeHttpError(403, "quotaExceeded")

    client, sleeps = make_client(tmp_path, FakeService(search_handler=handler))
    with pytest.raises(QuotaExceededError) as excinfo:
        client.search_video_ids("money", max_results=3)
    assert attempts["n"] == 1
    assert sleeps == []
    assert "quota" in str(excinfo.value).lower()


def test_client_rate_limit_errors_are_not_retried(tmp_path):
    attempts = {"n": 0}

    def handler(**params):
        attempts["n"] += 1
        raise FakeHttpError(403, "rateLimitExceeded")

    client, sleeps = make_client(tmp_path, FakeService(search_handler=handler))
    with pytest.raises(YouTubeError):
        client.search_video_ids("money", max_results=3)
    assert attempts["n"] == 1
    assert sleeps == []


def test_client_gives_up_after_max_retries(tmp_path):
    attempts = {"n": 0}

    def handler(**params):
        attempts["n"] += 1
        raise FakeHttpError(500, "internalError")

    client, sleeps = make_client(tmp_path, FakeService(search_handler=handler), max_retries=3)
    with pytest.raises(YouTubeError):
        client.search_video_ids("money", max_results=3)
    assert attempts["n"] == 3
    assert sleeps == [1.5, 3.0]


def test_client_does_not_cache_errors(tmp_path):
    state = {"fail": True}

    def handler(**params):
        if state["fail"]:
            raise FakeHttpError(403, "quotaExceeded")
        return {"items": [{"id": {"videoId": "later"}}]}

    client, _ = make_client(tmp_path, FakeService(search_handler=handler))
    with pytest.raises(QuotaExceededError):
        client.search_video_ids("money", max_results=2)
    state["fail"] = False
    assert client.search_video_ids("money", max_results=2) == ["later"]


def test_client_rejects_bad_arguments(tmp_path):
    client, _ = make_client(tmp_path, FakeService())
    with pytest.raises(ValueError):
        client.search_video_ids("", max_results=5)
    with pytest.raises(ValueError):
        client.search_video_ids("money", max_results=5, order="bogus")
    assert client.get_videos([]) == []
