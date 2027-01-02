"""Free-licensed video sources that work on datacenter IPs (GitHub Actions).

YouTube refuses downloads from GitHub-hosted runners with a bot check. This
module adds two open sources with direct downloads and explicit license
metadata, so the pipeline can still produce clips without bypassing anything:

* **Archive.org** — search API + metadata API + direct download URLs.
* **Wikimedia Commons** — MediaWiki API + direct upload.wikimedia.org URLs.

Only licenses that allow reuse and modification are accepted: public domain,
CC0, CC BY, CC BY-SA. NonCommercial and NoDerivatives licenses are rejected.
The rights gate (`rights.check_rights`) allows these candidates only while
`ALLOW_CREATIVE_COMMONS` is enabled, the same switch used for YouTube CC.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import downloader, utils
from .config import Settings

FREE_SOURCES = ("archive.org", "commons.wikimedia.org")
FREE_LICENSE_FAMILIES = ("publicdomain", "cc0", "cc-by", "cc-by-sa")

USER_AGENT = "viralclipbot/0.1 (free-video source; https://github.com/Animesh-00/clipfarmer)"
MAX_FILE_BYTES = 300 * 1024 * 1024
_VIDEO_FORMATS = {"mpeg4", "h.264", "h.264 ia", "h.264 hd", "webm", "ogg video", "matroska"}
_VIDEO_EXTS = (".mp4", ".m4v", ".webm", ".ogv", ".mkv")


class FreeVideoError(RuntimeError):
    """Raised when a free-licensed video cannot be found or downloaded."""


@dataclass
class FreeCandidate:
    video_id: str
    title: str
    source: str
    download_url: str
    license_family: str
    license_url: str = ""
    page_url: str = ""
    channel_id: str = ""
    channel_title: str = ""
    duration_sec: float = 0.0
    file_size: int = 0
    view_count: int = 0
    description: str = ""
    views_per_hour: float = 0.0
    viral_score: float = 0.0
    published_at: str = ""
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.update(
            {
                "source": self.source,
                "source_url": self.page_url,
                "license": self.license_family,
                "privacy_status": "public",
                "upload_status": "processed",
                "live_broadcast_content": "none",
                "age_restricted": False,
                "embeddable": True,
                "available": True,
            }
        )
        return data


# ---------------------------------------------------------------------------
# License + duration helpers (pure functions, unit-tested)
# ---------------------------------------------------------------------------
def classify_license(text: str) -> str | None:
    """Map a license URL / short name to an allowed family, or None."""
    t = html.unescape(str(text or "")).strip().lower()
    if not t:
        return None
    compact = t.replace("_", "-").replace(" ", "-")
    # Reject NonCommercial / NoDerivatives outright: not safe for reuse.
    if re.search(r"(?:^|[^a-z])(?:by-)?(?:nc|nd)(?:[^a-z]|$)", compact):
        return None
    if "by-nc" in compact or "by-nd" in compact or "-nc-" in compact or "-nd-" in compact:
        return None
    if "cc0" in compact or "zero/1.0" in compact:
        return "cc0"
    if "publicdomain" in compact or "public-domain" in compact or "pdm" in compact:
        return "publicdomain"
    if "by-sa" in compact:
        return "cc-by-sa"
    if re.search(r"/licenses/by/\d", t) or re.search(r"(?:^|[^a-z])cc[- ]?by(?:[^a-z]|$)", compact):
        return "cc-by"
    return None


def parse_duration(value: Any) -> float:
    """Parse seconds ('554.99') or 'H:MM:SS' / 'MM:SS' strings into seconds."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        return float(text)
    except ValueError:
        pass
    parts = text.split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return 0.0
    seconds = 0.0
    for num in nums:
        seconds = seconds * 60 + num
    return seconds


def _clean_text(value: Any) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    return " ".join(html.unescape(text).split()).strip()


# ---------------------------------------------------------------------------
# Archive.org
# ---------------------------------------------------------------------------
def _http_json(url: str, timeout: float = 30.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise FreeVideoError(f"request failed for {url}: {exc}") from exc


def _archive_doc_license(doc: Mapping[str, Any]) -> str | None:
    return classify_license(str(doc.get("licenseurl") or ""))


def archive_search_url(query: str, rows: int) -> str:
    q = (
        f"({query}) AND mediatype:(movies) AND "
        "(licenseurl:*creativecommons* OR licenseurl:*publicdomain*)"
    )
    params = [
        ("q", q),
        ("fl[]", "identifier"),
        ("fl[]", "title"),
        ("fl[]", "licenseurl"),
        ("fl[]", "downloads"),
        ("fl[]", "creator"),
        ("rows", str(rows)),
        ("page", "1"),
        ("output", "json"),
        ("sort[]", "downloads desc"),
    ]
    return "https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(params)


def select_archive_file(
    files: Iterable[Mapping[str, Any]],
    *,
    min_duration: float,
    max_duration: float,
    max_bytes: int = MAX_FILE_BYTES,
) -> dict[str, Any] | None:
    """Choose the smallest suitable video file within the duration/size limits."""
    best: tuple[int, int, dict[str, Any]] | None = None
    for f in files:
        name = str(f.get("name") or "")
        lower = name.lower()
        fmt = str(f.get("format") or "").strip().lower()
        if not lower.endswith(_VIDEO_EXTS):
            continue
        if fmt and fmt not in _VIDEO_FORMATS:
            continue
        try:
            size = int(float(f.get("size") or 0))
        except (TypeError, ValueError):
            size = 0
        if size < 1_000_000 or size > max_bytes:
            continue
        duration = parse_duration(f.get("length"))
        if duration and not (min_duration <= duration <= max_duration):
            continue
        if duration <= 0:
            # Unknown length: trust the file only when a length field is absent.
            if f.get("length") not in (None, ""):
                continue
        ext_rank = 0 if lower.endswith(".mp4") else 1
        key = (ext_rank, size)
        if best is None or key < (best[0], best[1]):
            best = (ext_rank, size, {"name": name, "size": size, "duration": duration})
    return best[2] if best else None


def archive_candidate(
    doc: Mapping[str, Any],
    metadata: Mapping[str, Any],
    *,
    min_duration: float,
    max_duration: float,
    max_bytes: int = MAX_FILE_BYTES,
) -> FreeCandidate | None:
    identifier = str(doc.get("identifier") or metadata.get("identifier") or "").strip()
    if not identifier:
        return None
    meta = metadata.get("metadata") if isinstance(metadata.get("metadata"), Mapping) else {}
    license_text = str(meta.get("licenseurl") or doc.get("licenseurl") or "").strip()
    family = classify_license(license_text)
    if family is None:
        return None
    media_type = str(meta.get("mediatype") or "").strip().lower()
    if media_type and media_type != "movies":
        return None
    files = metadata.get("files") if isinstance(metadata.get("files"), list) else []
    chosen = select_archive_file(
        files, min_duration=min_duration, max_duration=max_duration, max_bytes=max_bytes
    )
    if chosen is None:
        return None
    filename = chosen["name"]
    title = _clean_text(meta.get("title") or doc.get("title") or identifier) or identifier
    creator = _clean_text(meta.get("creator") or doc.get("creator") or "")
    try:
        downloads = int(float(doc.get("downloads") or 0))
    except (TypeError, ValueError):
        downloads = 0
    return FreeCandidate(
        video_id=identifier,
        title=title,
        source="archive.org",
        download_url=f"https://archive.org/download/{urllib.parse.quote(identifier)}/"
        f"{urllib.parse.quote(filename)}",
        license_family=family,
        license_url=license_text,
        page_url=f"https://archive.org/details/{urllib.parse.quote(identifier)}",
        channel_id=identifier,
        channel_title=creator,
        duration_sec=float(chosen.get("duration") or 0.0),
        file_size=int(chosen.get("size") or 0),
        view_count=downloads,
        description=_clean_text(meta.get("description") or "")[:500],
    )


def search_archive(
    query: str,
    *,
    max_results: int = 10,
    min_duration: float = 60.0,
    max_duration: float = 1200.0,
    max_bytes: int = MAX_FILE_BYTES,
    timeout: float = 30.0,
) -> tuple[list[FreeCandidate], list[dict[str, str]]]:
    rows = max(10, min(50, max_results * 3))
    data = _http_json(archive_search_url(query, rows), timeout=timeout)
    docs = ((data.get("response") or {}).get("docs") or []) if isinstance(data, Mapping) else []
    candidates: list[FreeCandidate] = []
    skipped: list[dict[str, str]] = []
    for doc in docs:
        if len(candidates) >= max_results:
            break
        identifier = str(doc.get("identifier") or "").strip()
        if not identifier:
            continue
        if _archive_doc_license(doc) is None:
            skipped.append({"id": identifier, "reason": "license not allowed"})
            continue
        try:
            meta = _http_json(
                "https://archive.org/metadata/" + urllib.parse.quote(identifier), timeout=timeout
            )
        except FreeVideoError as exc:
            skipped.append({"id": identifier, "reason": str(exc)[:120]})
            continue
        cand = archive_candidate(
            doc, meta, min_duration=min_duration, max_duration=max_duration, max_bytes=max_bytes
        )
        if cand is None:
            skipped.append({"id": identifier, "reason": "no suitable video file / license / duration"})
            continue
        candidates.append(cand)
    return candidates, skipped


# ---------------------------------------------------------------------------
# Wikimedia Commons
# ---------------------------------------------------------------------------
def commons_search_url(query: str, limit: int) -> str:
    params = {
        "action": "query",
        "format": "json",
        "generator": "search",
        "gsrsearch": f"filetype:video {query}",
        "gsrnamespace": "6",
        "gsrlimit": str(limit),
        "prop": "imageinfo",
        "iiprop": "url|size|mime|extmetadata",
        "iiextmetadatafilter": "LicenseShortName|LicenseUrl|Artist",
    }
    return "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params)


def commons_candidate(
    page: Mapping[str, Any],
    *,
    min_duration: float,
    max_duration: float,
    max_bytes: int = MAX_FILE_BYTES,
) -> FreeCandidate | None:
    title_raw = str(page.get("title") or "").strip()
    infos = page.get("imageinfo") or []
    if not title_raw or not infos:
        return None
    info = infos[0]
    mime = str(info.get("mime") or "").lower()
    if mime not in {"video/webm", "video/ogg", "video/mp4"}:
        return None
    try:
        size = int(float(info.get("size") or 0))
    except (TypeError, ValueError):
        size = 0
    if size < 1_000_000 or size > max_bytes:
        return None
    duration = parse_duration(info.get("duration"))
    if duration <= 0 or not (min_duration <= duration <= max_duration):
        return None
    extmeta = info.get("extmetadata") or {}
    short = _clean_text((extmeta.get("LicenseShortName") or {}).get("value"))
    lic_url = _clean_text((extmeta.get("LicenseUrl") or {}).get("value"))
    family = classify_license(lic_url) or classify_license(short)
    if family is None:
        return None
    url = str(info.get("url") or "").strip()
    if not url.startswith("https://"):
        return None
    title = title_raw.removeprefix("File:")
    for ext in (".webm", ".ogv", ".ogg", ".mp4"):
        if title.lower().endswith(ext):
            title = title[: -len(ext)]
            break
    artist = _clean_text((extmeta.get("Artist") or {}).get("value"))
    video_id = "wm_" + hashlib.sha1(title_raw.encode("utf-8")).hexdigest()[:12]
    return FreeCandidate(
        video_id=video_id,
        title=_clean_text(title) or video_id,
        source="commons.wikimedia.org",
        download_url=url,
        license_family=family,
        license_url=lic_url or short,
        page_url=str(info.get("descriptionurl") or ""),
        channel_id=video_id,
        channel_title=artist,
        duration_sec=duration,
        file_size=size,
    )


def search_commons(
    query: str,
    *,
    max_results: int = 10,
    min_duration: float = 60.0,
    max_duration: float = 1200.0,
    max_bytes: int = MAX_FILE_BYTES,
    timeout: float = 30.0,
) -> tuple[list[FreeCandidate], list[dict[str, str]]]:
    limit = max(10, min(50, max_results * 3))
    data = _http_json(commons_search_url(query, limit), timeout=timeout)
    pages = ((data.get("query") or {}).get("pages") or {}) if isinstance(data, Mapping) else {}
    candidates: list[FreeCandidate] = []
    skipped: list[dict[str, str]] = []
    for page in pages.values():
        if len(candidates) >= max_results:
            break
        cand = commons_candidate(
            page, min_duration=min_duration, max_duration=max_duration, max_bytes=max_bytes
        )
        if cand is None:
            skipped.append(
                {"id": str(page.get("title") or "?"), "reason": "license / format / size / duration filter"}
            )
            continue
        candidates.append(cand)
    return candidates, skipped


# ---------------------------------------------------------------------------
# Combined search + download
# ---------------------------------------------------------------------------
_STOPWORDS = {
    "how", "to", "the", "a", "an", "of", "for", "and", "or", "in", "on", "at", "with",
    "your", "you", "my", "is", "are", "be", "best", "top", "from", "that", "this",
}


def query_variants(query: str, limit: int = 5) -> list[str]:
    """Original query plus progressively broader keyword versions."""
    text = " ".join(str(query or "").split())
    if not text:
        return []
    variants = [text]
    words = [
        w for w in re.findall(r"[A-Za-z0-9']+", text) if w.lower() not in _STOPWORDS
    ]
    if len(words) >= 2:
        variants.append(" ".join(words))
        variants.append(" ".join(words[:2]))
        variants.append(" ".join(words[-2:]))
    if words:
        variants.append(max(words, key=len))
    seen: set[str] = set()
    out: list[str] = []
    for v in variants:
        key = v.lower()
        if v and key not in seen:
            seen.add(key)
            out.append(v)
        if len(out) >= limit:
            break
    return out


def search_free_videos(
    query: str,
    *,
    max_results: int = 10,
    min_duration: float = 60.0,
    max_duration: float = 1200.0,
    max_bytes: int = MAX_FILE_BYTES,
    timeout: float = 30.0,
) -> tuple[list[FreeCandidate], list[dict[str, str]]]:
    """Search Archive.org + Wikimedia Commons, broadening the query if needed."""
    candidates: list[FreeCandidate] = []
    skipped: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for variant in query_variants(query):
        if len(candidates) >= max_results:
            break
        for searcher in (search_archive, search_commons):
            if len(candidates) >= max_results:
                break
            try:
                found, miss = searcher(
                    variant,
                    max_results=max_results - len(candidates),
                    min_duration=min_duration,
                    max_duration=max_duration,
                    max_bytes=max_bytes,
                    timeout=timeout,
                )
            except FreeVideoError as exc:
                utils.warn(f"free-video search failed ({searcher.__name__}): {exc}")
                continue
            for cand in found:
                key = f"{cand.source}:{cand.video_id}"
                if key in seen_ids:
                    continue
                seen_ids.add(key)
                candidates.append(cand)
                if len(candidates) >= max_results:
                    break
            skipped.extend(miss)
    for rank, cand in enumerate(candidates, start=1):
        cand.viral_score = float(max(0, len(candidates) - rank + 1))
    return candidates, skipped


def _extension_for(url: str, default: str = ".mp4") -> str:
    suffix = Path(urllib.parse.urlparse(url).path).suffix.lower()
    if suffix in _VIDEO_EXTS:
        return suffix
    return default


def download_free_video(
    candidate: Mapping[str, Any],
    settings: Settings,
    *,
    timeout: float = 1800.0,
    max_bytes: int = MAX_FILE_BYTES,
) -> Path:
    """Stream a free-licensed video to downloads/<video_id>/source.<ext>."""
    video_id = str(candidate.get("video_id") or "").strip()
    url = str(candidate.get("download_url") or "").strip()
    if not video_id or not url:
        raise FreeVideoError("candidate is missing video_id or download_url")

    existing = downloader.find_downloaded_source(video_id, settings)
    if existing is not None:
        size_mb = existing.stat().st_size / (1024 * 1024)
        utils.info(f"using existing download for {video_id} ({existing.name}, {size_mb:.1f} MB)")
        return existing

    work_dir = utils.ensure_dir(downloader.video_download_dir(video_id, settings))
    target = work_dir / f"source{_extension_for(url)}"
    part = target.with_suffix(target.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    utils.info(f"downloading {url} (free-licensed content)")
    written = 0
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(part, "wb") as fh:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise FreeVideoError(
                        f"download for {video_id} exceeded {max_bytes // (1024 * 1024)} MB limit"
                    )
                fh.write(chunk)
        part.replace(target)
    except FreeVideoError:
        part.unlink(missing_ok=True)
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        part.unlink(missing_ok=True)
        raise FreeVideoError(f"download failed for {video_id}: {exc}") from exc

    if written == 0 or not target.exists():
        target.unlink(missing_ok=True)
        raise FreeVideoError(f"download for {video_id} produced an empty file")
    utils.success(f"downloaded {video_id} -> {target} ({written / (1024 * 1024):.1f} MB)")
    return target
