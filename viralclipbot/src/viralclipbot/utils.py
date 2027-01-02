"""Shared helpers: logging, HTTP, JSON, durations, subprocess, formatting."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence, TypeVar

T = TypeVar("T")

# ---------------------------------------------------------------------------
# Logging (rich when available, plain otherwise)
# ---------------------------------------------------------------------------
try:  # pragma: no cover - depends on environment
    from rich.console import Console

    _console: Any = Console(stderr=False, highlight=False)
    _err_console: Any = Console(stderr=True, highlight=False)
except Exception:  # pragma: no cover
    _console = None
    _err_console = None


def _emit(message: str, *, err: bool = False) -> None:
    console = _err_console if err else _console
    if console is not None:
        console.print(str(message), markup=False, highlight=False)
    else:
        print(str(message), file=sys.stderr if err else sys.stdout, flush=True)


def info(message: str) -> None:
    _emit(f"[info] {message}")


def success(message: str) -> None:
    _emit(f"[ok] {message}")


def warn(message: str) -> None:
    _emit(f"[warn] {message}", err=True)


def error(message: str) -> None:
    _emit(f"[error] {message}", err=True)


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_iso8601_datetime(value: str) -> datetime:
    """Parse an ISO-8601 timestamp (YouTube style, e.g. 2024-05-01T12:30:00Z)."""
    if not value:
        raise ValueError("empty datetime string")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


_DURATION_OFFSET_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdw])$", re.IGNORECASE)
_OFFSET_UNITS = {
    "s": "seconds",
    "m": "minutes",
    "h": "hours",
    "d": "days",
    "w": "weeks",
}


def parse_duration_offset(value: str) -> timedelta:
    """Parse offsets like '30d', '12h', '90m', '45s', '2w' or plain seconds."""
    if isinstance(value, (int, float)):
        return timedelta(seconds=float(value))
    text = str(value).strip().lower()
    if not text:
        raise ValueError("empty duration")
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return timedelta(seconds=float(text))
    match = _DURATION_OFFSET_RE.match(text)
    if not match:
        raise ValueError(
            f"invalid duration {value!r}; use a number followed by s/m/h/d/w (e.g. 30d)"
        )
    amount = float(match.group(1))
    unit = _OFFSET_UNITS[match.group(2).lower()]
    return timedelta(**{unit: amount})


_ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$",
    re.IGNORECASE,
)


def parse_iso8601_duration(value: str) -> float:
    """Convert ISO-8601 durations like 'PT1H2M3S' to seconds."""
    if value is None:
        return 0.0
    text = str(value).strip()
    if not text:
        return 0.0
    match = _ISO_DURATION_RE.match(text)
    if not match or text in {"P", "PT"}:
        raise ValueError(f"invalid ISO-8601 duration: {value!r}")
    parts = {k: float(v) for k, v in match.groupdict(default="0").items()}
    return (
        parts["days"] * 86400
        + parts["hours"] * 3600
        + parts["minutes"] * 60
        + parts["seconds"]
    )


def srt_timestamp(seconds: float) -> str:
    """Format seconds as SRT timestamp HH:MM:SS,mmm."""
    ms_total = int(round(max(0.0, float(seconds)) * 1000))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------
def ensure_dir(path: str | os.PathLike[str]) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def write_json(path: str | os.PathLike[str], data: Any, indent: int = 2) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=indent) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


def read_json(path: str | os.PathLike[str]) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def sha256_key(*parts: Any) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(str(part).encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()[:32]


# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------
def which(binary: str) -> str | None:
    """Return the resolved path for a binary, or None."""
    if not binary:
        return None
    if os.path.sep in binary:
        return binary if os.path.isfile(binary) and os.access(binary, os.X_OK) else None
    return shutil.which(binary)


class CommandError(RuntimeError):
    def __init__(self, cmd: Sequence[str], returncode: int, stderr: str = ""):
        self.cmd = list(cmd)
        self.returncode = returncode
        self.stderr = stderr or ""
        tail = self.stderr.strip().splitlines()[-3:]
        detail = " | ".join(line.strip() for line in tail)
        super().__init__(
            f"command failed ({returncode}): {' '.join(self.cmd[:4])}"
            + (f" :: {detail[:400]}" if detail else "")
        )


def run_command(
    cmd: Sequence[str],
    *,
    timeout: float | None = None,
    cwd: str | os.PathLike[str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(cwd) if cwd else None,
        )
    except FileNotFoundError as exc:
        raise CommandError(cmd, 127, f"executable not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CommandError(cmd, 124, f"timed out after {timeout}s") from exc
    if check and proc.returncode != 0:
        raise CommandError(cmd, proc.returncode, proc.stderr or proc.stdout)
    return proc


# ---------------------------------------------------------------------------
# HTTP helpers (standard library only)
# ---------------------------------------------------------------------------
class HttpRequestError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body: str = ""):
        self.status = status
        self.body = body or ""
        super().__init__(message)


def post_json(url: str, payload: dict[str, Any], timeout: float = 60.0) -> Any:
    """POST JSON and decode a JSON response using urllib (no external deps)."""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "viralclipbot/0.1 (local CLI)",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (local config)
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:1000]
        except Exception:
            pass
        raise HttpRequestError(
            f"HTTP {exc.code} from {url}: {body[:300] or exc.reason}", status=exc.code, body=body
        ) from exc
    except urllib.error.URLError as exc:
        raise HttpRequestError(f"could not reach {url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise HttpRequestError(f"request to {url} timed out after {timeout}s") from exc
    if not body.strip():
        return None
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise HttpRequestError(f"invalid JSON from {url}: {body[:200]}") from exc


def get_json(url: str, timeout: float = 15.0) -> Any:
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/json", "User-Agent": "viralclipbot/0.1 (local CLI)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise HttpRequestError(f"HTTP {exc.code} from {url}", status=exc.code) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise HttpRequestError(f"could not reach {url}: {exc}") from exc
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise HttpRequestError(f"invalid JSON from {url}: {body[:200]}") from exc


# ---------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------
def retry_call(
    func: Callable[[], T],
    *,
    attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    retry_on: tuple[type[BaseException], ...] = (Exception,),
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Call func with exponential backoff on retry_on exceptions."""
    last_exc: BaseException | None = None
    for attempt in range(max(1, attempts)):
        try:
            return func()
        except retry_on as exc:  # type: ignore[misc]
            last_exc = exc
            if attempt >= attempts - 1:
                break
            delay = min(max_delay, base_delay * (2 ** attempt))
            sleep(delay)
    assert last_exc is not None
    raise last_exc


def wrap_text(text: str, width: int) -> list[str]:
    """Greedy word wrap used for captions and on-screen text."""
    words = str(text or "").split()
    lines: list[str] = []
    current = ""
    for word in words:
        if not current:
            current = word
        elif len(current) + 1 + len(word) <= width:
            current += " " + word
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def safe_slug(value: str, fallback: str = "video") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "")).strip("._-")
    return cleaned[:80] or fallback
