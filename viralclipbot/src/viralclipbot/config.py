"""Configuration loading for ViralClipBot.

All settings come from environment variables (optionally backed by a `.env`
file). No paid services are configured or required.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping


class ConfigError(ValueError):
    """Raised when configuration values are invalid."""


def _read_dotenv(path: Path) -> dict[str, str]:
    """Minimal .env reader (KEY=VALUE, # comments, optional quotes)."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _build_env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    if env is not None:
        return env
    merged: dict[str, str] = {}
    env_file = os.environ.get("VIRALCLIPBOT_ENV_FILE", ".env")
    merged.update(_read_dotenv(Path(env_file)))
    merged.update(os.environ)
    return merged


def _get(env: Mapping[str, str], key: str, default: str = "") -> str:
    val = env.get(key)
    if val is None:
        return default
    return str(val).strip()


def _parse_bool(value: str | bool | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _parse_int(env: Mapping[str, str], key: str, default: int, minimum: int | None = None) -> int:
    raw = _get(env, key)
    if raw == "":
        return default
    try:
        value = int(float(raw))
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{key} must be >= {minimum}, got {value}")
    return value


def _parse_float(env: Mapping[str, str], key: str, default: float, minimum: float | None = None) -> float:
    raw = _get(env, key)
    if raw == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be a number, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{key} must be >= {minimum}, got {value}")
    return value


LICENSE_FILTERS = ("any", "creativeCommon", "youtube")
_LICENSE_ALIASES = {
    "": "",
    "auto": "",
    "any": "any",
    "youtube": "youtube",
    "standard": "youtube",
    "creativecommon": "creativeCommon",
    "creative_common": "creativeCommon",
    "creative-common": "creativeCommon",
    "creative commons": "creativeCommon",
    "cc": "creativeCommon",
}


def normalize_license_filter(value: object) -> str:
    """Normalise a YouTube search license filter ('' means auto).

    Accepted values: any, creativeCommon, youtube (plus friendly aliases like
    'cc'). Raises ConfigError for anything else.
    """
    raw = str(value or "").strip()
    if raw in LICENSE_FILTERS:
        return raw
    alias = _LICENSE_ALIASES.get(raw.lower())
    if alias is None:
        raise ConfigError(
            f"unsupported license filter {raw!r}; use creativeCommon, any, or youtube"
        )
    return alias


DURATION_FILTERS = ("any", "short", "medium", "long")
_DURATION_ALIASES = {
    "": "",
    "auto": "",
    "any": "any",
    "short": "short",
    "shorts": "short",
    "medium": "medium",
    "long": "long",
    "longform": "long",
    "long-form": "long",
    "long_form": "long",
}


def normalize_duration_filter(value: object) -> str:
    """Normalise a YouTube search duration filter ('' means auto).

    Accepted values: any, short (<4 min), medium (4-20 min), long (>20 min).
    Raises ConfigError for anything else.
    """
    raw = str(value or "").strip()
    if raw in DURATION_FILTERS:
        return raw
    alias = _DURATION_ALIASES.get(raw.lower())
    if alias is None:
        raise ConfigError(
            f"unsupported duration filter {raw!r}; use short, medium, long, or any"
        )
    return alias


def _parse_list(raw: str) -> frozenset[str]:
    items = []
    for chunk in raw.replace("\n", ",").split(","):
        chunk = chunk.strip()
        if chunk:
            items.append(chunk)
    return frozenset(items)


@dataclass(frozen=True)
class Settings:
    """Resolved application settings."""

    youtube_api_key: str = ""
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.1:8b"
    ollama_timeout_sec: int = 180
    whisper_model: str = "small"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    use_transcript_api: bool = True
    download_dir: Path = field(default_factory=lambda: Path("./downloads"))
    output_dir: Path = field(default_factory=lambda: Path("./output"))
    cache_dir: Path = field(default_factory=lambda: Path("./.cache/viralclipbot"))
    cache_ttl_hours: float = 24.0
    clip_min_sec: float = 15.0
    clip_max_sec: float = 60.0
    max_clips_per_video: int = 3
    target_width: int = 1080
    target_height: int = 1920
    target_fps: int = 30
    include_shorts: bool = False
    max_source_duration_sec: int = 1200
    allowed_channel_ids: frozenset[str] = frozenset()
    allow_creative_commons: bool = True
    search_license: str = ""
    search_duration: str = ""
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"
    ytdlp_bin: str = "yt-dlp"

    # ---- derived helpers -------------------------------------------------
    @property
    def has_api_key(self) -> bool:
        return bool(self.youtube_api_key)

    def ensure_dirs(self) -> None:
        for path in (self.download_dir, self.output_dir, self.cache_dir):
            Path(path).mkdir(parents=True, exist_ok=True)

    def video_download_dir(self, video_id: str) -> Path:
        return Path(self.download_dir) / video_id

    def video_output_dir(self, video_id: str) -> Path:
        return Path(self.output_dir) / video_id

    # ---- loading ---------------------------------------------------------
    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        env_file: str = ".env",
    ) -> "Settings":
        """Build settings from a mapping (defaults to `.env` + process env)."""
        if env is None:
            merged: dict[str, str] = {}
            merged.update(_read_dotenv(Path(env_file)))
            merged.update(os.environ)
            source: Mapping[str, str] = merged
        else:
            source = env

        settings = cls(
            youtube_api_key=_get(source, "YOUTUBE_API_KEY"),
            ollama_url=_get(source, "OLLAMA_URL", "http://localhost:11434").rstrip("/")
            or "http://localhost:11434",
            ollama_model=_get(source, "OLLAMA_MODEL", "llama3.1:8b") or "llama3.1:8b",
            ollama_timeout_sec=_parse_int(source, "OLLAMA_TIMEOUT_SEC", 180, minimum=1),
            whisper_model=_get(source, "WHISPER_MODEL", "small") or "small",
            whisper_device=_get(source, "WHISPER_DEVICE", "cpu") or "cpu",
            whisper_compute_type=_get(source, "WHISPER_COMPUTE_TYPE", "int8") or "int8",
            use_transcript_api=_parse_bool(source.get("USE_TRANSCRIPT_API"), True),
            download_dir=Path(_get(source, "DOWNLOAD_DIR", "./downloads") or "./downloads"),
            output_dir=Path(_get(source, "OUTPUT_DIR", "./output") or "./output"),
            cache_dir=Path(_get(source, "CACHE_DIR", "./.cache/viralclipbot") or "./.cache/viralclipbot"),
            cache_ttl_hours=_parse_float(source, "CACHE_TTL_HOURS", 24.0, minimum=0.0),
            clip_min_sec=_parse_float(source, "CLIP_MIN_SEC", 15.0, minimum=1.0),
            clip_max_sec=_parse_float(source, "CLIP_MAX_SEC", 60.0, minimum=1.0),
            max_clips_per_video=_parse_int(source, "MAX_CLIPS_PER_VIDEO", 3, minimum=1),
            target_width=_parse_int(source, "TARGET_WIDTH", 1080, minimum=64),
            target_height=_parse_int(source, "TARGET_HEIGHT", 1920, minimum=64),
            target_fps=_parse_int(source, "TARGET_FPS", 30, minimum=1),
            include_shorts=_parse_bool(source.get("INCLUDE_SHORTS"), False),
            max_source_duration_sec=_parse_int(source, "MAX_SOURCE_DURATION_SEC", 1200, minimum=60),
            allowed_channel_ids=_parse_list(_get(source, "ALLOWED_CHANNEL_IDS")),
            allow_creative_commons=_parse_bool(source.get("ALLOW_CREATIVE_COMMONS"), True),
            search_license=normalize_license_filter(_get(source, "SEARCH_LICENSE")),
            search_duration=normalize_duration_filter(_get(source, "SEARCH_DURATION")),
            ffmpeg_bin=_get(source, "FFMPEG_BIN", "ffmpeg") or "ffmpeg",
            ffprobe_bin=_get(source, "FFPROBE_BIN", "ffprobe") or "ffprobe",
            ytdlp_bin=_get(source, "YTDLP_BIN", "yt-dlp") or "yt-dlp",
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        errors: list[str] = []
        if self.clip_min_sec >= self.clip_max_sec:
            errors.append(
                f"CLIP_MIN_SEC ({self.clip_min_sec}) must be smaller than CLIP_MAX_SEC ({self.clip_max_sec})"
            )
        if self.max_source_duration_sec < self.clip_max_sec:
            errors.append("MAX_SOURCE_DURATION_SEC must be >= CLIP_MAX_SEC")
        if self.search_license not in ("", *LICENSE_FILTERS):
            errors.append("SEARCH_LICENSE must be one of: creativeCommon, any, youtube")
        if self.search_duration not in ("", *DURATION_FILTERS):
            errors.append("SEARCH_DURATION must be one of: short, medium, long, any")
        if self.target_width % 2 or self.target_height % 2:
            errors.append("TARGET_WIDTH and TARGET_HEIGHT must be even numbers for H.264/yuv420p")
        if self.target_width >= self.target_height:
            errors.append("TARGET_WIDTH must be smaller than TARGET_HEIGHT for vertical video")
        if errors:
            raise ConfigError("; ".join(errors))


def parse_channel_ids(values: Iterable[str] | str | None) -> frozenset[str]:
    """Normalise a channel allowlist from CLI flags or comma-separated strings."""
    if values is None:
        return frozenset()
    if isinstance(values, str):
        values = [values]
    out: set[str] = set()
    for value in values:
        for part in str(value).replace("\n", ",").split(","):
            part = part.strip()
            if part:
                out.add(part)
    return frozenset(out)
