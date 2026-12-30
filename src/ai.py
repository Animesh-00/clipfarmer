import json, os, re, requests
from .config import CFG, GROQ, ORKEY

OR_URL     = "https://openrouter.ai/api/v1/chat/completions"
GROQ_URL   = "https://api.groq.com/openai/v1/chat/completions"
GROQ_AUDIO = "https://api.groq.com/openai/v1/audio/transcriptions"

def _json_from(text):
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        text = re.sub(r"^json\s*", "", text)
    s = min([i for i in (text.find("["), text.find("{")) if i != -1], default=0)
    e = max(text.rfind("]"), text.rfind("}"))
    return json.loads(text[s:e + 1])

def _chat(url, headers, model, system, user, timeout=180):
    r = requests.post(url, headers=headers, timeout=timeout, json={
        "model": model, "temperature": 0.35, "max_tokens": 2048,
        "messages": [{"role": "system", "content": system},
                     {"role": "user",   "content": user}],
    })
    if not r.ok:
        raise RuntimeError(f"{r.status_code}: {r.text[:300]}")
    return r.json()["choices"][0]["message"]["content"]

def llm(system, user):
    errors = []
    groq_models = [CFG["llm"]["groq_model"]] + CFG["llm"].get("groq_fallback_models", [])
    for model in groq_models:
        if not model:
            continue
        try:
            print(f"[ai] Groq primary: {model}", flush=True)
            return _chat(GROQ_URL, {"Authorization": f"Bearer {GROQ}"},
                         model, system, user)
        except Exception as e:
            print(f"[ai] Groq failed ({model}): {e}", flush=True)
            errors.append(f"groq/{model}: {e}")

    for model in CFG["llm"]["openrouter_models"]:
        try:
            print(f"[ai] OpenRouter backup: {model}", flush=True)
            return _chat(OR_URL, {
                "Authorization": f"Bearer {ORKEY}",
                "HTTP-Referer": "https://github.com/",
                "X-Title": "ClipFarmer",
            }, model, system, user)
        except Exception as e:
            print(f"[ai] OpenRouter failed ({model}): {e}", flush=True)
            errors.append(f"openrouter/{model}: {e}")

    raise RuntimeError("All LLM providers failed: " + " | ".join(errors))

def transcribe(chunks):
    print(f"[ai] transcribing {len(chunks)} audio chunk(s) with {CFG['llm']['groq_whisper_model']}...", flush=True)
    all_segs = []
    for idx, ch in enumerate(chunks, 1):
        path = ch["path"]
        offset = ch.get("start", 0.0)
        size_mb = os.path.getsize(path) / (1024 * 1024)
        print(f"[ai] chunk {idx}/{len(chunks)} ({size_mb:.2f} MB, offset {offset:.0f}s)...", flush=True)
        with open(path, "rb") as f:
            r = requests.post(
                GROQ_AUDIO,
                headers={"Authorization": f"Bearer {GROQ}"},
                files={"file": ("audio.mp3", f, "audio/mpeg")},
                data={
                    "model": CFG["llm"]["groq_whisper_model"],
                    "response_format": "verbose_json",
                    "timestamp_granularities[]": "segment",
                },
                timeout=600,
            )
        if not r.ok:
            raise RuntimeError(f"whisper {r.status_code}: {r.text[:300]}")
        data = r.json()
        for s in data.get("segments", []):
            all_segs.append({
                "start": s["start"] + offset,
                "end": s["end"] + offset,
                "text": s["text"].strip(),
            })
        print(f"[ai] chunk {idx}/{len(chunks)} done ({len(data.get('segments', []))} segments)", flush=True)

    all_segs.sort(key=lambda x: x["start"])
    print(f"[ai] transcript complete: {len(all_segs)} segments", flush=True)
    return all_segs

SYSTEM = (
    "You are an elite short-form video editor. You ONLY pick moments that make 100% sense "
    "as a standalone clip, with a strong hook in the first 3 seconds, a clear mini-story or payoff, "
    "and zero dependence on earlier context. If a moment needs background info, reject it. "
    "Score each candidate 1-10 for standalone quality and virality. Only return clips scored >= 7. "
    "Return ONLY valid JSON, no markdown, no extra text."
)

def pick_highlights(segments, source_title, min_s, max_s, n):
    print(f"[ai] asking LLM to pick up to {n} clips...", flush=True)

    # Keep transcript within token budget
    max_segs = 500
    if len(segments) > max_segs:
        print(f"[ai] transcript has {len(segments)} segments, trimming to {max_segs}", flush=True)
        segments = segments[:max_segs]

    transcript = "\n".join(
        f"[{s['start']:.1f}-{s['end']:.1f}] {s['text']}" for s in segments
    )
    user = f"""Source video title: {source_title}

Transcript:
{transcript}

Pick at most {n} clips. Each clip MUST be self-contained (a viewer who never saw the source video must still understand and enjoy it).
Duration must be between {min_s} and {max_s} seconds, aligned to transcript segment boundaries.

Return a JSON array of objects with these exact keys:
{{
  "start": <float seconds>,
  "end": <float seconds>,
  "score": <int 1-10>,
  "hook": "<punchy 3-6 word hook, title case, no ALL CAPS>",
  "title": "<YouTube Shorts title <= 85 chars>",
  "summary": "<one sentence describing the moment>"
}}

Rules:
- Drop anything scored below 7.
- Reject intros, outros, sponsor reads, mid-conversation fragments, and jokes that need setup.
- Prefer clips with a clear beginning, middle, and punchline/payoff.
- If nothing qualifies, return [].
"""
    raw = llm(SYSTEM, user)
    clips = _json_from(raw)

    # Filter low scores and invalid ranges
    good = []
    for cl in clips:
        try:
            score = int(cl.get("score", 0))
            start = float(cl["start"])
            end = float(cl["end"])
            if score < 7:
                continue
            if end - start < min_s or end - start > max_s:
                continue
            cl["start"], cl["end"] = start, end
            good.append(cl)
        except Exception:
            continue

    print(f"[ai] LLM returned {len(clips)} candidates, {len(good)} passed quality filter", flush=True)
    return good[:n]
