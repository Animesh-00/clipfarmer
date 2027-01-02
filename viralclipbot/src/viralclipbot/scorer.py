"""Clip-moment scoring using a local Ollama LLM, with a heuristic fallback.

The LLM is prompted to return strict JSON; every clip is validated before use
(start < end, allowed duration, inside the source, no overlaps unless asked).
Ollama is free and local — no OpenAI or paid API calls exist in this project.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

from . import utils
from .config import Settings


class OllamaError(RuntimeError):
    """Raised when the local Ollama server cannot be used."""


_SYSTEM_PROMPT = """You are a senior short-form video editor who cuts viral clips from long videos.
You pick self-contained, high-retention moments that make sense without context.
You only use what is actually said or shown in the transcript. You never invent
quotes, never make defamatory or misleading edits, and you never suggest adding
copyrighted music.

Return ONLY a JSON array (no prose, no markdown). Each element must be:
{"start": <seconds>, "end": <seconds>, "score": <0..1>, "hook": "<short hook line>",
 "reason": "<why this moment works>", "caption": "<post caption>",
 "on_screen_text": "<short ALL-CAPS title or empty string>"}
"""

_COMPACT_HOOK_WORDS = (
    "secret",
    "truth",
    "never",
    "always",
    "actually",
    "here's",
    "the problem",
    "the reason",
    "how to",
    "how i",
    "won't believe",
    "insane",
    "crazy",
    "shocking",
    "unbelievable",
    "biggest",
    "worst",
    "best",
    "mistake",
    "warning",
    "stop",
    "don't",
    "everyone",
    "nobody",
    "money",
    "million",
    "viral",
    "hack",
    "trick",
    "revealed",
    "exposed",
    "what happens",
    "changed my life",
    "proven",
    "free",
)
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Prompt building
# ---------------------------------------------------------------------------
def format_transcript_for_prompt(transcript: Mapping[str, Any], max_chars: int = 18000) -> str:
    """Compact timestamped transcript lines, truncated to keep prompts bounded."""
    segments = transcript.get("segments") or []
    lines: list[str] = []
    used = 0
    for seg in segments:
        try:
            start = float(seg.get("start", 0.0))
            end = float(seg.get("end", start))
        except (TypeError, ValueError):
            continue
        text = " ".join(str(seg.get("text") or "").split())
        if not text:
            continue
        line = f"[{start:.1f}-{end:.1f}] {text}"
        if used + len(line) > max_chars:
            lines.append("... (transcript truncated)")
            break
        lines.append(line)
        used += len(line) + 1
    if not lines:
        text = " ".join(str(transcript.get("text") or "").split())
        if text:
            lines.append(text[:max_chars])
    return "\n".join(lines)


def build_prompt(
    transcript: Mapping[str, Any],
    settings: Settings,
    clips_per_video: int,
    video_duration: float | None = None,
) -> tuple[str, str]:
    """Return (system_prompt, user_prompt) for the Ollama model."""
    duration = float(video_duration or transcript.get("duration") or 0.0)
    duration = max(duration, float(settings.clip_max_sec))
    transcript_text = format_transcript_for_prompt(transcript)
    user = (
        f"Video duration: {duration:.1f} seconds.\n"
        f"Select up to {int(clips_per_video)} clip moments for vertical short-form video.\n\n"
        "Hard rules:\n"
        f"- start < end, both in seconds, inside [0, {duration:.1f}].\n"
        f"- Each clip must last between {settings.clip_min_sec:.0f} and "
        f"{settings.clip_max_sec:.0f} seconds.\n"
        "- Clips must not overlap each other.\n"
        "- Prefer starting exactly when a strong sentence begins and ending when a thought completes.\n"
        "- The first 1-2 seconds must contain a strong hook (surprising claim, question, number, payoff tease).\n"
        "- score is your confidence (0..1) that this clip can retain viewers.\n"
        "- hook: at most 12 words, written to the viewer.\n"
        "- caption: at most 90 characters, plain text, no hashtags.\n"
        "- on_screen_text: at most 6 words, ALL CAPS, or an empty string.\n"
        "- Never fabricate content that is not in the transcript.\n"
        "- If there are no worthwhile moments, return [].\n\n"
        "TRANSCRIPT (start-end seconds, then spoken text):\n"
        f"{transcript_text}\n\n"
        "Return ONLY the JSON array."
    )
    return _SYSTEM_PROMPT, user


# ---------------------------------------------------------------------------
# Ollama
# ---------------------------------------------------------------------------
def call_ollama(prompt: str, settings: Settings, system: str | None = None) -> str:
    """Call the local Ollama chat endpoint and return the model text."""
    url = f"{settings.ollama_url.rstrip('/')}/api/chat"
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    payload = {
        "model": settings.ollama_model,
        "messages": messages,
        "stream": False,
        "format": "json",
        "options": {"temperature": 0.2, "num_ctx": 8192},
    }
    try:
        data = utils.post_json(url, payload, timeout=float(settings.ollama_timeout_sec))
    except utils.HttpRequestError as exc:
        raise OllamaError(f"could not reach Ollama at {url}: {exc}") from exc
    if not isinstance(data, Mapping):
        raise OllamaError(f"unexpected Ollama response: {str(data)[:200]}")
    message = data.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if not content:
        content = data.get("response")
    if not content:
        raise OllamaError(f"Ollama model {settings.ollama_model!r} returned an empty response")
    return str(content)


def ollama_status(settings: Settings) -> tuple[bool, str]:
    """Check whether the Ollama server is reachable and the model is installed."""
    url = f"{settings.ollama_url.rstrip('/')}/api/tags"
    try:
        data = utils.get_json(url, timeout=5.0)
    except utils.HttpRequestError as exc:
        return False, f"Ollama not reachable at {settings.ollama_url} ({exc})"
    names: list[str] = []
    if isinstance(data, Mapping):
        for model in data.get("models") or []:
            if isinstance(model, Mapping):
                name = str(model.get("name") or model.get("model") or "")
                if name:
                    names.append(name)
    wanted = settings.ollama_model
    found = any(n == wanted or n.startswith(wanted + ":") or n.split(":")[0] == wanted.split(":")[0] and ":" not in wanted for n in names)
    if found:
        return True, f"Ollama reachable at {settings.ollama_url}, model {wanted!r} installed"
    if names:
        return False, (
            f"Ollama reachable but model {wanted!r} is not installed "
            f"(installed: {', '.join(names[:5])}). Run: ollama pull {wanted}"
        )
    return False, f"Ollama reachable but has no models. Run: ollama pull {wanted}"


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def parse_llm_json(text: str) -> list[Mapping[str, Any]]:
    """Extract a JSON array of clip dicts from an LLM response."""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("empty LLM response")
    cleaned = _FENCE_RE.sub("", raw).strip()

    data: Any = None
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        for open_ch, close_ch in (("[", "]"), ("{", "}")):
            start = cleaned.find(open_ch)
            end = cleaned.rfind(close_ch)
            if start != -1 and end > start:
                try:
                    data = json.loads(cleaned[start : end + 1])
                    break
                except json.JSONDecodeError:
                    continue
    if data is None:
        raise ValueError("LLM response was not valid JSON")

    if isinstance(data, Mapping):
        for key in ("clips", "moments", "results", "items"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            if "start" in data and "end" in data:
                data = [data]
    if not isinstance(data, list):
        raise ValueError("LLM JSON was not a list of clips")
    return [item for item in data if isinstance(item, Mapping)]


def _to_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def _clean(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split()).strip()


def normalize_clip(
    raw: Mapping[str, Any],
    *,
    min_sec: float,
    max_sec: float,
    duration: float | None = None,
    scorer: str = "ollama",
) -> dict[str, Any] | None:
    """Validate one proposed clip; return a normalised dict or None if invalid."""
    start = _to_float(raw.get("start"))
    end = _to_float(raw.get("end"))
    if start is None or end is None:
        return None

    if duration is not None and duration > 0:
        tolerance = 0.5
        if start < -tolerance or end > duration + tolerance:
            return None
        start = utils.clamp(start, 0.0, duration)
        end = utils.clamp(end, 0.0, duration)
    else:
        if start < 0:
            start = 0.0

    if not (start < end):
        return None
    length = end - start
    if length < min_sec - 0.05 or length > max_sec + 0.05:
        return None

    score = _to_float(raw.get("score"))
    score = 0.0 if score is None else utils.clamp(score, 0.0, 1.0)
    hook = _clean(raw.get("hook"))
    caption = _clean(raw.get("caption"))
    reason = _clean(raw.get("reason"))
    on_screen = _clean(raw.get("on_screen_text"))
    if not hook:
        hook = caption or "Watch this"
    if not caption:
        caption = hook

    return {
        "start": round(start, 3),
        "end": round(end, 3),
        "score": round(score, 3),
        "hook": hook[:160].strip(),
        "reason": reason[:400].strip(),
        "caption": caption[:200].strip(),
        "on_screen_text": on_screen[:80].strip(),
        "scorer": scorer,
    }


def _overlaps(a: Mapping[str, Any], b: Mapping[str, Any], gap: float = 0.05) -> bool:
    return float(a["start"]) < float(b["end"]) - gap and float(b["start"]) < float(a["end"]) - gap


def select_clips(
    clips: Sequence[Mapping[str, Any]],
    max_clips: int,
    *,
    allow_overlaps: bool = False,
) -> list[dict[str, Any]]:
    """Pick the highest-scoring clips, skipping overlaps unless allowed."""
    ordered = sorted(
        (dict(c) for c in clips if c.get("start") is not None and c.get("end") is not None),
        key=lambda c: (-float(c.get("score", 0.0)), float(c["start"]), float(c["end"])),
    )
    chosen: list[dict[str, Any]] = []
    for clip in ordered:
        if not allow_overlaps and any(_overlaps(clip, picked) for picked in chosen):
            continue
        chosen.append(clip)
        if len(chosen) >= max(1, int(max_clips)):
            break
    chosen.sort(key=lambda c: (float(c["start"]), float(c["end"])))
    return chosen


# ---------------------------------------------------------------------------
# Heuristic fallback (no LLM required)
# ---------------------------------------------------------------------------
def _segment_text_score(text: str) -> float:
    lower = text.lower()
    hits = sum(1 for word in _COMPACT_HOOK_WORDS if word in lower)
    score = 0.2 + 0.14 * hits
    if "?" in text:
        score += 0.06
    if "!" in text:
        score += 0.06
    if any(ch.isdigit() for ch in text):
        score += 0.05
    if len(text.split()) < 4:
        score *= 0.5
    return utils.clamp(score, 0.0, 1.0)


def _short_hook(text: str, max_words: int = 12) -> str:
    words = text.split()
    return " ".join(words[:max_words]).strip()


def _onscreen_text(text: str) -> str:
    lower = text.lower()
    for word in _COMPACT_HOOK_WORDS:
        if word in lower:
            return word.upper()
    words = [re.sub(r"[^A-Za-z0-9']", "", w) for w in text.split()[:4]]
    return " ".join(w for w in words if w).upper()[:40]


def heuristic_moments(
    transcript: Mapping[str, Any],
    settings: Settings,
    clips_per_video: int,
    *,
    allow_overlaps: bool = False,
    duration: float | None = None,
) -> list[dict[str, Any]]:
    """Keyword-and-structure fallback scorer for when Ollama is unavailable."""
    raw_segments = transcript.get("segments") or []
    segments: list[dict[str, Any]] = []
    for seg in raw_segments:
        try:
            start = float(seg.get("start", 0.0))
            end = float(seg.get("end", start))
        except (TypeError, ValueError):
            continue
        text = _clean(seg.get("text"))
        if not text or end <= start:
            continue
        segments.append({"start": start, "end": end, "text": text})
    if not segments:
        return []
    segments.sort(key=lambda s: s["start"])

    min_sec = float(settings.clip_min_sec)
    max_sec = float(settings.clip_max_sec)
    target = utils.clamp(35.0, min_sec, max_sec)
    total_duration = float(duration or transcript.get("duration") or segments[-1]["end"] or 0.0)
    seg_scores = [_segment_text_score(s["text"]) for s in segments]

    proposals: list[dict[str, Any]] = []
    n = len(segments)
    for i in range(n):
        start = segments[i]["start"]
        end = segments[i]["end"]
        if end - start > max_sec:
            continue
        j = i
        while j + 1 < n and (segments[j + 1]["end"] - start) <= max_sec and (end - start) < target:
            j += 1
            end = segments[j]["end"]
        length = end - start
        if length < min_sec - 0.05 or length > max_sec + 0.05:
            continue
        if total_duration > 0 and end > total_duration + 0.5:
            continue
        window_scores = seg_scores[i : j + 1]
        mean_score = sum(window_scores) / len(window_scores)
        peak = max(window_scores)
        first = window_scores[0]
        score = utils.clamp(0.65 * mean_score + 0.20 * peak + 0.15 * first, 0.0, 1.0)

        first_text = segments[i]["text"]
        last_text = segments[j]["text"]
        window_text = " ".join(s["text"] for s in segments[i : j + 1])
        hook = _short_hook(first_text, 12)
        caption_words = window_text.split()[:18]
        caption = " ".join(caption_words)
        if len(caption) > 100:
            caption = caption[:97].rstrip() + "..."
        proposals.append(
            {
                "start": round(start, 3),
                "end": round(end, 3),
                "score": round(score, 3),
                "hook": hook[:160],
                "reason": "Heuristic fallback: strong opening line and keyword-rich window",
                "caption": caption,
                "on_screen_text": _onscreen_text(first_text or last_text),
                "scorer": "heuristic",
            }
        )

    if not proposals:
        return []
    return select_clips(proposals, clips_per_video, allow_overlaps=allow_overlaps)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def score_moments(
    transcript: Mapping[str, Any],
    settings: Settings,
    clips_per_video: int | None = None,
    *,
    allow_overlaps: bool = False,
    video_duration: float | None = None,
    use_llm: bool = True,
) -> list[dict[str, Any]]:
    """Return up to `clips_per_video` validated clip specs.

    Order of preference: Ollama LLM clips -> fill gaps with heuristic clips.
    If the LLM fails, errors are logged and the heuristic scorer is used alone.
    """
    limit = max(1, int(clips_per_video or settings.max_clips_per_video))
    duration = float(video_duration or transcript.get("duration") or 0.0) or None
    min_sec = float(settings.clip_min_sec)
    max_sec = float(settings.clip_max_sec)

    selected: list[dict[str, Any]] = []
    if use_llm:
        system, prompt = build_prompt(transcript, settings, limit, video_duration=duration)
        raw_items: list[Mapping[str, Any]] | None = None
        try:
            content = call_ollama(prompt, settings, system=system)
            raw_items = parse_llm_json(content)
        except OllamaError as exc:
            utils.warn(f"Ollama unavailable ({str(exc)[:180]}); using heuristic scorer")
        except Exception as exc:
            utils.warn(f"could not use Ollama output ({str(exc)[:180]}); using heuristic scorer")

        if raw_items is not None:
            llm_clips: list[dict[str, Any]] = []
            for item in raw_items:
                clip = normalize_clip(
                    item,
                    min_sec=min_sec,
                    max_sec=max_sec,
                    duration=duration,
                    scorer="ollama",
                )
                if clip is None:
                    utils.info(f"dropped invalid LLM clip: {str(dict(item))[:140]}")
                    continue
                llm_clips.append(clip)
            selected = select_clips(llm_clips, limit, allow_overlaps=allow_overlaps)
            if selected:
                utils.success(
                    f"Ollama ({settings.ollama_model}) proposed {len(raw_items)} moment(s); "
                    f"kept {len(selected)} valid clip(s)"
                )

    if len(selected) < limit:
        heuristic = heuristic_moments(
            transcript,
            settings,
            limit,
            allow_overlaps=allow_overlaps,
            duration=duration,
        )
        if not selected:
            selected = heuristic
        else:
            for clip in heuristic:
                if len(selected) >= limit:
                    break
                if not allow_overlaps and any(_overlaps(clip, chosen) for chosen in selected):
                    continue
                selected.append(clip)
            selected.sort(key=lambda c: (float(c["start"]), float(c["end"])))
        if heuristic:
            utils.info(f"heuristic scorer produced {len(heuristic)} candidate(s)")

    if not selected:
        utils.warn("no clip moments could be selected from this transcript")
    return selected[:limit]
